"""恢复单元模型与闭包解析（W2）——纯函数回归，零 IO / 零 DB / 零文件 / 零子进程。

守护六组口径：
1. 单元模型（每仓库一单元 + global + admin）、域内天然闭合（G1）、unit_id 不透明且跨包
   不可关联（复用 W1 unit_id_for 单一真源）；
2. G3 镜像仓依赖边、G5 repo:default requires global 单向（反向不成立）；
3. G4 rclone 远端三态（global 在选中集跳过 / 探测器可达 / 无探测器不假阴）；
4. 导入 ⊆ 导出（越界 422）、空选择拒绝、勾选不被静默改写（recommended 只作建议）；
5. L2 判据「敏感键 ∧ 归属该单元 ∧ 值非空」、空凭据组不抬档；
6. 422 载荷形状（data.missing[] + counts）与 S3（无凭据值 / 条目 ID / key 名 / 包原文）。
"""

from __future__ import annotations

import base64

import pytest

from app.constants import DEFAULT_REPO_ID
from app.errors import SitePackInvalidError
from app.services.pack_v3 import unit_id_for
from app.utils.restore_units import (
    ADMIN_OWNER_ID,
    G4_REASON,
    GAP_EMPTY_SELECTION,
    GAP_GLOBAL_REQUIRED,
    GAP_MIRROR_REPO_ABSENT,
    GAP_MIRROR_REPO_MISSING,
    GAP_RCLONE_REMOTE_UNREACHABLE,
    GAP_TASK_REPO_UNKNOWN,
    GAP_UNIT_NOT_IN_PACK,
    GLOBAL_OWNER_ID,
    KIND_ADMIN,
    KIND_GLOBAL,
    KIND_REPO,
    REQ_G3,
    REQ_G5,
    assert_closure_closed,
    build_units,
    resolve_units,
)

SALT = b"0123456789abcdef"          # 16B：manifest.salt
OTHER_SALT = b"AAAAAAAAAAAAAAAA"
SECRET = "SuperSecretRepoPass-42"   # 源机凭据值：任何缺口 / data / 显示名都不得出现


def _pack(
    *,
    repos: list[dict] | None = None,
    tasks: list[dict] | None = None,
    config: list[dict] | None = None,
    passfiles: list[str] | None = None,
) -> dict:
    """最小载荷（只取闭包解析会读的四个键）。"""
    if repos is None:
        repos = [
            {"id": "default", "name": "默认仓库", "url": "/repo"},
            {"id": "r1", "name": "NAS 备份", "url": "/repo1"},
            {"id": "r2", "name": "异地 S3", "url": "rclone:gdrive:backup"},
        ]
    if tasks is None:
        tasks = [
            {"id": 1, "repo_id": "default", "mirror_repo_ids": "[]"},
            {"id": 2, "repo_id": "r1", "mirror_repo_ids": '["r2"]'},
        ]
    if config is None:
        config = [
            {"key": "timezone", "value": "Asia/Shanghai"},
            {"key": "log.level", "value": "INFO"},
            {"key": "notify.healthchecks_url", "value": SECRET},
            {"key": "cred.default.aws_secret_access_key", "value": SECRET},
            {"key": "cred.r1.aws_access_key_id", "value": ""},        # 空值：不计 L2
            {"key": "cred.r1.aws_secret_access_key", "value": None},  # 未配置：不计 L2
        ]
    if passfiles is None:
        passfiles = ["default", "r1", "r2"]
    return {
        "repos": repos,
        "tasks": tasks,
        "config": config,
        "passfiles": [{"repo_id": repo_id} for repo_id in passfiles],
        "rclone": {"included": False},
    }


def _ids(source, kind: str | None = None) -> tuple[str, ...]:
    """取 UnitSet 或 UnitPlan 里的单元标识（两者都有 units 属性）。"""
    return tuple(
        unit.unit_id for unit in source.units if kind is None or unit.kind == kind
    )


def _uid(repo_id: str, salt: bytes = SALT) -> str:
    return unit_id_for(salt, KIND_REPO, repo_id)


def _global_id(salt: bytes = SALT) -> str:
    return unit_id_for(salt, KIND_GLOBAL, GLOBAL_OWNER_ID)


def _admin_id(salt: bytes = SALT) -> str:
    return unit_id_for(salt, KIND_ADMIN, ADMIN_OWNER_ID)


def _codes(plan) -> set[str]:
    return {gap.code for gap in plan.gaps}


# ---------------------------------------------------------------- 1 单元模型 / unit_id


def test_build_units_has_one_per_repo_plus_global_plus_admin():
    units = build_units(_pack(), SALT)

    assert len(units.units) == 5
    assert {unit.kind for unit in units.units} == {KIND_REPO, KIND_GLOBAL, KIND_ADMIN}
    assert len([unit for unit in units.units if unit.kind == KIND_REPO]) == 3
    assert units.gaps == ()
    assert set(units.by_id) == set(units.unit_ids)


def test_unit_ids_reuse_pack_v3_single_source_and_are_opaque():
    units = build_units(_pack(), SALT)
    by_owner = {unit.owner_id: unit for unit in units.units}

    for repo_id in ("default", "r1", "r2"):
        assert by_owner[repo_id].unit_id == _uid(repo_id)
        assert len(by_owner[repo_id].unit_id) == 12
        assert repo_id not in by_owner[repo_id].unit_id  # 不透明，明文清单不出现 repo_id
    assert by_owner[GLOBAL_OWNER_ID].unit_id == _global_id()
    assert by_owner[ADMIN_OWNER_ID].unit_id == _admin_id()


def test_unit_ids_are_pack_scoped_not_linkable_across_packs():
    first = build_units(_pack(), SALT)
    second = build_units(_pack(), OTHER_SALT)

    assert first.unit_ids != second.unit_ids
    assert _uid("r1", SALT) != _uid("r1", OTHER_SALT)
    assert _uid("r1", SALT) == _uid("r1", SALT)  # 同包内稳定


def test_repo_display_name_comes_from_pack_not_owner_id():
    units = build_units(_pack(), SALT)
    by_owner = {unit.owner_id: unit for unit in units.units}

    assert by_owner["r1"].display_name == "NAS 备份"
    assert by_owner[GLOBAL_OWNER_ID].display_name
    assert by_owner[ADMIN_OWNER_ID].display_name


# ---------------------------------------------------------------- 2 G1：域内天然闭合


def test_g1_tasks_are_bucketed_into_their_repo_unit():
    units = build_units(_pack(), SALT)
    by_owner = {unit.owner_id: unit for unit in units.units}

    assert by_owner["default"].counts["tasks"] == 1
    assert by_owner["r1"].counts["tasks"] == 1
    assert by_owner["r2"].counts["tasks"] == 0
    # 选择面上不存在「只选任务不选仓库」：任务不在独立单元里
    assert all(unit.kind != "task" for unit in units.units)


def test_g1_task_referencing_unknown_repo_is_structural_gap():
    pack = _pack(tasks=[{"id": 9, "repo_id": "ghost", "mirror_repo_ids": "[]"}])

    units = build_units(pack, SALT)
    plan = resolve_units(pack, None, pack_salt=SALT)

    assert GAP_TASK_REPO_UNKNOWN in _codes(units)
    assert GAP_TASK_REPO_UNKNOWN in _codes(plan)
    assert not plan.ok  # 结构性缺口：全选也不可落地


def test_g1_mirror_ids_bad_json_is_tolerated():
    """坏 JSON 按「未配置」处理（与 job_runner 运行期口径一致），不阻断。"""
    pack = _pack(tasks=[{"id": 2, "repo_id": "r1", "mirror_repo_ids": "not-json"}])

    plan = resolve_units(pack, None, pack_salt=SALT)

    assert plan.ok


# ---------------------------------------------------------------- 3 G3：镜像仓依赖边


def test_g3_edge_is_recorded_on_the_repo_unit():
    units = build_units(_pack(), SALT)
    r1 = next(unit for unit in units.units if unit.owner_id == "r1")

    assert [req.reason for req in r1.requires] == [REQ_G3]
    assert r1.requires[0].unit_id == _uid("r2")
    assert r1.require_ids() == (_uid("r2"),)


def test_g3_unselected_mirror_repo_yields_gap_and_recommendation():
    plan = resolve_units(_pack(), [_uid("r1")], pack_salt=SALT)

    assert GAP_MIRROR_REPO_MISSING in _codes(plan)
    assert _uid("r2") in plan.recommended
    assert plan.selected == (_uid("r1"),)  # 不静默自动带入
    assert any(edge.reason == REQ_G3 and edge.to_id == _uid("r2") for edge in plan.edges)


def test_g3_selected_mirror_repo_closes():
    plan = resolve_units(_pack(), [_uid("r1"), _uid("r2")], pack_salt=SALT)

    assert GAP_MIRROR_REPO_MISSING not in _codes(plan)
    assert _uid("r2") not in plan.recommended
    assert plan.ok


# ---------------------------------------------------------------- 4 G5：default requires global（单向）


def test_g5_default_unit_requires_global():
    units = build_units(_pack(), SALT)
    default = next(unit for unit in units.units if unit.owner_id == DEFAULT_REPO_ID)

    assert any(req.reason == REQ_G5 and req.unit_id == _global_id() for req in default.requires)
    assert default.owner_id == DEFAULT_REPO_ID


def test_g5_selecting_default_without_global_reports_gap():
    plan = resolve_units(_pack(), [_uid("default")], pack_salt=SALT)

    assert GAP_GLOBAL_REQUIRED in _codes(plan)
    assert _global_id() in plan.recommended
    assert _global_id() not in plan.selected  # 不静默自动带入
    gap = next(gap for gap in plan.gaps if gap.code == GAP_GLOBAL_REQUIRED)
    assert "global" in gap.detail


def test_g5_reverse_direction_does_not_require_default():
    """反向不成立：只勾 global 不连带 repo:default（全局敏感键在目标机重新加密）。"""
    plan = resolve_units(_pack(), [_global_id()], pack_salt=SALT)

    assert GAP_GLOBAL_REQUIRED not in _codes(plan)
    assert plan.ok
    assert plan.selected == (_global_id(),)


def test_g5_default_plus_global_closes():
    plan = resolve_units(_pack(), [_uid("default"), _global_id()], pack_salt=SALT)

    assert GAP_GLOBAL_REQUIRED not in _codes(plan)
    assert plan.ok


# ---------------------------------------------------------------- 5 G4：rclone 远端三态


def test_g4_remote_parsed_for_rclone_url_only():
    units = build_units(_pack(), SALT)
    by_owner = {unit.owner_id: unit for unit in units.units}

    assert by_owner["r2"].remote == "gdrive"
    assert by_owner["default"].remote is None
    assert by_owner["r1"].remote is None


def test_g4_unreachable_remote_reports_gap_when_probe_says_no():
    plan = resolve_units(
        _pack(), [_uid("r2")], pack_salt=SALT,
        remote_reachable=lambda remote: remote != "gdrive",
    )

    assert GAP_RCLONE_REMOTE_UNREACHABLE in _codes(plan)
    assert _global_id() in plan.recommended
    assert any(edge.reason == G4_REASON for edge in plan.edges)


def test_g4_reachable_remote_needs_no_global():
    plan = resolve_units(_pack(), [_uid("r2")], pack_salt=SALT, remote_reachable=lambda _: True)

    assert GAP_RCLONE_REMOTE_UNREACHABLE not in _codes(plan)
    assert plan.ok


def test_g4_skipped_without_probe_no_false_negative():
    plan = resolve_units(_pack(), [_uid("r2")], pack_salt=SALT)

    assert plan.ok
    assert all(edge.reason != G4_REASON for edge in plan.edges)


def test_g4_skipped_when_global_selected_conf_travels_with_pack():
    calls: list[str] = []

    def _probe(remote: str) -> bool:
        calls.append(remote)
        return False

    plan = resolve_units(
        _pack(), [_uid("r2"), _global_id()], pack_salt=SALT, remote_reachable=_probe,
    )

    assert plan.ok
    assert calls == []  # conf 随包 = 远端定义随包，探测器不该被调用


# ---------------------------------------------------------------- 6 选择面 / 越界 / 不静默


def test_none_selection_is_select_all_and_closes():
    plan = resolve_units(_pack(), None, pack_salt=SALT)

    assert plan.ok
    assert set(plan.selected) == set(_ids(plan))
    assert plan.untouched == ()


def test_full_explicit_selection_equals_none():
    all_ids = _ids(build_units(_pack(), SALT))
    plan = resolve_units(_pack(), all_ids, pack_salt=SALT)

    assert plan.ok
    assert set(plan.selected) == set(all_ids)


def test_empty_selection_is_rejected():
    plan = resolve_units(_pack(), [], pack_salt=SALT)

    assert GAP_EMPTY_SELECTION in _codes(plan)
    assert not plan.ok
    assert plan.selected == ()


def test_unknown_unit_id_is_rejected_import_subset_export():
    plan = resolve_units(_pack(), ["unit-does-not-exist"], pack_salt=SALT)

    assert GAP_UNIT_NOT_IN_PACK in _codes(plan)
    assert plan.selected == ()


def test_selection_is_never_silently_expanded():
    """§10.9.4 末 + R-028-14：缺什么摊开，recommended 只供 UI 建议，selected 不变。"""
    plan = resolve_units(_pack(), [_uid("r1")], pack_salt=SALT)

    assert plan.selected == (_uid("r1"),)
    assert set(plan.recommended)  # 有建议
    assert all(uid not in plan.selected for uid in plan.recommended)


def test_untouched_is_positive_list_of_every_unselected_unit():
    plan = resolve_units(_pack(), [_uid("r1")], pack_salt=SALT)

    assert _uid("r1") not in plan.untouched
    assert _uid("default") in plan.untouched
    assert _global_id() in plan.untouched
    assert set(plan.untouched) | set(plan.selected) == set(_ids(plan))


# ---------------------------------------------------------------- 7 L2 判据 / 计数


def test_creds_count_only_non_empty_values_owned_by_that_repo():
    units = build_units(_pack(), SALT)
    by_owner = {unit.owner_id: unit for unit in units.units}

    assert by_owner["default"].counts["creds"] == 1        # 1 个有值 + 1 个 notify.healthchecks_url 在 global
    assert by_owner["r1"].counts["creds"] == 0             # 两个空值：不抬 L2（回归护栏）
    assert by_owner["r2"].counts["creds"] == 0


def test_global_owns_non_cred_sensitive_keys():
    units = build_units(_pack(), SALT)
    glob = next(unit for unit in units.units if unit.kind == KIND_GLOBAL)

    assert glob.counts["config_keys"] == 3  # timezone / log.level / notify.healthchecks_url
    assert glob.counts["creds"] == 1        # notify.healthchecks_url 有值


def test_counts_match_six_key_totals_shape():
    plan = resolve_units(_pack(), None, pack_salt=SALT)

    assert set(plan.counts()) == {
        "units", "repos", "tasks", "creds", "config_keys", "passfiles",
    }
    assert plan.counts()["units"] == 5
    assert plan.counts()["repos"] == 3
    assert plan.counts()["tasks"] == 2
    assert plan.counts()["passfiles"] == 3


def test_counts_only_cover_selected_units():
    plan = resolve_units(_pack(), [_uid("r1")], pack_salt=SALT)

    assert plan.counts()["units"] == 1
    assert plan.counts()["repos"] == 1
    assert plan.counts()["tasks"] == 1


def test_display_names_exclude_unit_ids():
    plan = resolve_units(_pack(), [_uid("r1")], pack_salt=SALT)

    names = plan.display_names()
    assert names == ("NAS 备份",)
    assert _uid("r1") not in "".join(names)


# ---------------------------------------------------------------- 8 422 门禁 / S3


def test_assert_closure_closed_raises_422_with_missing_payload():
    plan = resolve_units(_pack(), [_uid("default")], pack_salt=SALT)

    with pytest.raises(SitePackInvalidError) as excinfo:
        assert_closure_closed(plan)

    error = excinfo.value
    assert error.status == 422
    assert error.code == "SITE_PACK_INVALID"
    assert error.data is not None
    assert error.data["missing"][0]["code"] == GAP_GLOBAL_REQUIRED
    assert error.data["missing"][0]["hint"]
    assert error.data["counts"]["units"] == 1


def test_assert_closure_closed_is_noop_when_ok():
    plan = resolve_units(_pack(), None, pack_salt=SALT)

    assert_closure_closed(plan)  # 不抛即通过


def test_gaps_and_error_payload_leak_no_credentials_or_ids():
    plan = resolve_units(_pack(), [_uid("default")], pack_salt=SALT)
    payload = plan.missing_payload()
    blob = str(payload) + "".join(gap.detail + gap.hint for gap in plan.gaps)

    assert SECRET not in blob
    assert "cred." not in blob
    assert "default.aws" not in blob
    assert "task:1" not in blob
    assert "u_repo" not in blob
    assert "unit-does-not-exist" not in blob


def test_no_new_error_codes_in_w2():
    from app.constants import ERROR_STATUS

    assert len(ERROR_STATUS) == 34
    assert "SITE_PACK_LEGACY" in ERROR_STATUS
    assert "SITE_PLAN_STALE" in ERROR_STATUS


# ---------------------------------------------------------------- 9 幂等 / 可比对


def test_same_input_is_deterministic():
    a = resolve_units(_pack(), None, pack_salt=SALT)
    b = resolve_units(_pack(), None, pack_salt=SALT)

    assert a.selected == b.selected
    assert a.untouched == b.untouched
    assert a.edges == b.edges
    assert a.counts() == b.counts()


def test_pack_salt_accepts_base64_form():
    raw = build_units(_pack(), SALT)
    b64 = build_units(_pack(), base64.b64encode(SALT).decode("ascii"))

    assert raw.unit_ids == b64.unit_ids


# ---------------------------------------------------------------- 10 P1-10 可判定缺口对象


def test_g3_absent_mirror_repo_produces_decidable_advisory():
    """P1-10：镜像仓缺包不再静默丢边，产出**可判定**的缺口对象（非阻断）。

    旧实现用 ``if mirror_id in repos`` 直接跳过，导出侧只好另写一份判定；现在 W2
    是单一事实源，且该缺口不进 ``gaps``（不拦整站导出，owner 裁决 D8）。
    """
    pack = _pack(tasks=[
        {"id": 1, "repo_id": "default", "name": "默认任务", "mirror_repo_ids": "[]"},
        {"id": 2, "repo_id": "r1", "name": "镜像任务", "mirror_repo_ids": '["ghost"]'},
    ])
    unit_set = build_units(pack, SALT)

    assert [adv.code for adv in unit_set.advisories] == [GAP_MIRROR_REPO_ABSENT]
    adv = unit_set.advisories[0]
    assert adv.owner_id == "r1"                    # 内部归属，不进任何 UI 文案
    assert "ghost" not in adv.detail               # 不写 repo_id 句柄（R-028-02 / S3）
    assert "NAS 备份" in adv.detail and "镜像任务" in adv.detail
    assert unit_set.gaps == ()                     # 非阻断

    plan = resolve_units(pack, None, pack_salt=SALT)
    assert plan.ok                                 # 导出侧防御性复核不会被 422 拦
    assert plan.advisories == unit_set.advisories  # 单一事实源透传


def test_mirror_warnings_consume_w2_advisories():
    """P1-10：导出侧 warnings 直接消费 W2 缺口对象，不再另写一份 mirror 判定。"""
    from app.services.site_restore import _mirror_target_warnings

    pack = _pack(tasks=[
        {"id": 2, "repo_id": "r1", "name": "镜像任务", "mirror_repo_ids": '["ghost"]'},
    ])
    unit_set = build_units(pack, SALT)

    warnings = _mirror_target_warnings(unit_set, frozenset({"r1"}))
    assert len(warnings) == 1
    assert "镜像仓库" in warnings[0]
    assert "ghost" not in warnings[0]
    # 未选中的仓库不进本次 warnings（按选择集过滤）
    assert _mirror_target_warnings(unit_set, frozenset({"default"})) == []
