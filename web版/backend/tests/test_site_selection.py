"""B 级条目级选择的闭包解析（P0）——纯函数回归。

守护三件事：
1. **闭包规则 G1–G4** 每条都有正例（闭合 → 无 gap）与反例（断裂 → 对应 code）；
2. **派生而非勾选**：``passfiles`` 由被选仓库派生，不在选择面里（B 清单 Q6）；
3. **不假阴**：G4 在「conf 随包 / 未注入探测器」时必须跳过，不能凭「不知道」报阻碍。

这些用例不碰 DB / 文件 / 子进程——``resolve_units`` 的入参就是一份解密后的载荷。
"""

from __future__ import annotations

import pytest

from app.errors import SitePackInvalidError
from app.utils.site_selection import (
    GAP_CONFIG_SENSITIVE,
    GAP_CRED_GROUP_NOT_SELECTED,
    GAP_ENTRY_NOT_IN_PACK,
    GAP_PASSFILE_MISSING,
    GAP_RCLONE_REMOTE_UNREACHABLE,
    GAP_TASK_MIRROR_MISSING,
    GAP_TASK_REPO_MISSING,
    assert_closure_closed,
    resolve_units,
)


def _pack(
    *,
    repos: list[dict] | None = None,
    tasks: list[dict] | None = None,
    config: list[dict] | None = None,
    passfiles: list[str] | None = None,
    conf_included: bool = False,
) -> dict:
    """构造一份最小载荷（只含闭包解析会读的五个键）。"""
    if repos is None:
        repos = [
            {"id": "default", "url": "/repo"},
            {"id": "r1", "url": "/repo1"},
            {"id": "r2", "url": "rclone:gdrive:backup"},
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
            {"key": "dump.password", "value": "enc:v2:xx"},
            {"key": "cred.default.aws_secret_access_key", "value": "enc:v2:yy"},
            {"key": "cred.r1.aws_access_key_id", "value": "enc:v2:zz"},
        ]
    if passfiles is None:
        passfiles = ["default", "r1", "r2"]
    return {
        "repos": repos,
        "tasks": tasks,
        "config": config,
        "passfiles": [{"repo_id": repo_id} for repo_id in passfiles],
        "rclone": {"included": conf_included},
    }


def _codes(plan) -> set[str]:
    return {gap.code for gap in plan.gaps}


# ---------------------------------------------------------------- 全选 = A 级等价


def test_full_selection_covers_everything_with_no_gaps() -> None:
    plan = resolve_units(_pack())

    assert plan.ok
    assert plan.repo_ids == ("default", "r1", "r2")
    assert plan.task_ids == (1, 2)
    # config 只收非敏感键；敏感键不进 config_keys（走 cred_groups）
    assert plan.config_keys == ("log.level", "timezone")
    # 敏感键涉及两个密钥源：default（dump.password / cred.default.*）与 r1
    assert plan.cred_groups == ("default", "r1")
    # passfiles 由仓库派生（含 r2，虽然 r2 没有自己的敏感键）
    assert plan.passfile_owners == ("default", "r1", "r2")


def test_missing_key_means_select_all_for_that_segment() -> None:
    """段缺失 = 该段全选（与 A 级 ``sections=None`` 同语义，不静默收窄）。"""
    plan = resolve_units(_pack(), {"repos": ["r1"]})

    assert plan.repo_ids == ("r1",)
    assert plan.task_ids == (1, 2)          # 键缺失 → 全选
    assert plan.cred_groups == ("default", "r1")
    # 全选的任务 1 属于 default，而 default 未选 → 断链如实报出
    assert GAP_TASK_REPO_MISSING in _codes(plan)


def test_empty_selection_selects_nothing() -> None:
    plan = resolve_units(
        _pack(),
        {"repos": [], "tasks": [], "config": [], "cred_groups": []},
    )

    assert plan.ok
    assert plan.repo_ids == ()
    assert plan.task_ids == ()
    assert plan.config_keys == ()
    assert plan.cred_groups == ()
    assert plan.passfile_owners == ()


# ---------------------------------------------------------------- 派生：repos → passfiles


def test_passfiles_are_derived_from_selected_repos() -> None:
    plan = resolve_units(_pack(), {"repos": ["r1"], "tasks": [], "config": [], "cred_groups": ["r1"]})

    assert plan.ok
    assert plan.passfile_owners == ("r1",)
    assert "passfile:r1" in plan.auto_included
    assert "passfile:default" not in plan.auto_included


def test_repo_without_passfile_fails_closed() -> None:
    plan = resolve_units(
        _pack(passfiles=["default", "r2"]),
        {"repos": ["r1"], "tasks": [], "config": [], "cred_groups": []},
    )

    assert GAP_PASSFILE_MISSING in _codes(plan)
    assert plan.passfile_owners == ()


# ---------------------------------------------------------------- G1 / G3：任务的两条引用


def test_task_without_its_repo_reports_fk_gap() -> None:
    plan = resolve_units(
        _pack(),
        {"repos": ["r1"], "tasks": [1], "config": [], "cred_groups": []},
    )

    assert GAP_TASK_REPO_MISSING in _codes(plan)
    gap = next(gap for gap in plan.gaps if gap.code == GAP_TASK_REPO_MISSING)
    assert gap.entry == "task:1"
    assert "default" in gap.detail
    assert "default" in gap.hint


def test_task_with_unselected_mirror_repo_reports_gap() -> None:
    plan = resolve_units(
        _pack(),
        {"repos": ["r1"], "tasks": [2], "config": [], "cred_groups": []},
    )

    assert GAP_TASK_MIRROR_MISSING in _codes(plan)
    gap = next(gap for gap in plan.gaps if gap.code == GAP_TASK_MIRROR_MISSING)
    assert gap.entry == "task:2"
    assert "r2" in gap.detail


def test_task_with_all_its_refs_selected_has_no_gap() -> None:
    plan = resolve_units(
        _pack(),
        {"repos": ["r1", "r2"], "tasks": [2], "config": [], "cred_groups": []},
    )

    assert plan.ok
    assert plan.task_ids == (2,)


def test_mirror_ids_invalid_json_is_tolerated() -> None:
    """坏 JSON 按「未配置」处理（与 job_runner 运行期口径一致），不阻断导入。"""
    pack = _pack(tasks=[{"id": 2, "repo_id": "r1", "mirror_repo_ids": "not-json"}])
    plan = resolve_units(pack, {"repos": ["r1"], "tasks": [2], "config": [], "cred_groups": []})

    assert plan.ok


# ---------------------------------------------------------------- G2：凭据组 → 仓库


def test_cred_group_without_its_repo_reports_gap() -> None:
    plan = resolve_units(
        _pack(),
        {"repos": ["r1"], "tasks": [], "config": [], "cred_groups": ["r1", "default"]},
    )

    assert GAP_CRED_GROUP_NOT_SELECTED in _codes(plan)
    gap = next(gap for gap in plan.gaps if gap.code == GAP_CRED_GROUP_NOT_SELECTED)
    assert gap.entry == "cred_group:default"


def test_sensitive_config_key_must_go_through_cred_group() -> None:
    plan = resolve_units(
        _pack(),
        {"repos": ["r1"], "tasks": [], "config": ["cred.r1.aws_access_key_id"], "cred_groups": ["r1"]},
    )

    assert GAP_CONFIG_SENSITIVE in _codes(plan)
    gap = next(gap for gap in plan.gaps if gap.code == GAP_CONFIG_SENSITIVE)
    assert gap.hint.endswith("r1，由其整体带入") or "r1" in gap.hint
    assert plan.config_keys == ()


# ---------------------------------------------------------------- 导入 ⊆ 导出


@pytest.mark.parametrize(
    ("selection", "entry"),
    [
        ({"repos": ["nope"], "tasks": [], "config": [], "cred_groups": []}, "repo:nope"),
        ({"repos": [], "tasks": [99], "config": [], "cred_groups": []}, "task:99"),
        ({"repos": [], "tasks": [], "config": ["no.such.key"], "cred_groups": []}, "config:no.such.key"),
    ],
)
def test_entry_not_in_pack_is_rejected(selection: dict, entry: str) -> None:
    plan = resolve_units(_pack(), selection)

    assert GAP_ENTRY_NOT_IN_PACK in _codes(plan)
    assert entry in {gap.entry for gap in plan.gaps}


def test_task_id_that_is_not_an_integer_reports_gap() -> None:
    plan = resolve_units(
        _pack(),
        {"repos": [], "tasks": ["abc"], "config": [], "cred_groups": []},
    )

    assert GAP_ENTRY_NOT_IN_PACK in _codes(plan)
    assert plan.task_ids == ()


# ---------------------------------------------------------------- G4：rclone 远端


def test_rclone_remote_unreachable_when_conf_absent() -> None:
    plan = resolve_units(
        _pack(),
        {"repos": ["r2"], "tasks": [], "config": [], "cred_groups": []},
        remote_reachable=lambda remote: remote != "gdrive",
    )

    assert GAP_RCLONE_REMOTE_UNREACHABLE in _codes(plan)
    gap = next(gap for gap in plan.gaps if gap.code == GAP_RCLONE_REMOTE_UNREACHABLE)
    assert gap.entry == "repo:r2"
    assert "gdrive" in gap.detail


def test_rclone_remote_reachable_when_probe_says_yes() -> None:
    plan = resolve_units(
        _pack(),
        {"repos": ["r2"], "tasks": [], "config": [], "cred_groups": []},
        remote_reachable=lambda remote: True,
    )

    assert plan.ok


def test_rclone_remote_skipped_when_conf_included() -> None:
    """conf 随包 = remote 定义随包，不必探测（探测器不该被调用）。"""
    calls: list[str] = []

    def _probe(remote: str) -> bool:
        calls.append(remote)
        return False

    plan = resolve_units(
        _pack(conf_included=True),
        {"repos": ["r2"], "tasks": [], "config": [], "cred_groups": []},
        remote_reachable=_probe,
    )

    assert plan.ok
    assert calls == []


def test_rclone_remote_skipped_without_probe() -> None:
    """未注入探测器 → 跳过（不假阴：不知道就不报阻碍）。"""
    plan = resolve_units(
        _pack(),
        {"repos": ["r2"], "tasks": [], "config": [], "cred_groups": []},
    )

    assert plan.ok


# ---------------------------------------------------------------- 门禁与计数


def test_assert_closure_closed_raises_422_with_missing_payload() -> None:
    plan = resolve_units(
        _pack(),
        {"repos": ["r1"], "tasks": [1], "config": [], "cred_groups": []},
    )

    with pytest.raises(SitePackInvalidError) as excinfo:
        assert_closure_closed(plan)

    error = excinfo.value
    assert error.status == 422
    assert error.code == "SITE_PACK_INVALID"
    assert error.data is not None
    assert error.data["missing"][0]["code"] == GAP_TASK_REPO_MISSING
    assert error.data["missing"][0]["hint"]
    assert error.data["counts"]["repos"] == 1
    # 文案与 data 都不含凭据值
    assert "enc:v2:" not in error.message


def test_assert_closure_closed_is_noop_when_plan_is_ok() -> None:
    plan = resolve_units(_pack())

    assert_closure_closed(plan)  # 不抛即通过


def test_counts_track_plan_lengths() -> None:
    plan = resolve_units(_pack())

    assert plan.counts() == {
        "repos": 3,
        "tasks": 2,
        "config_keys": 2,
        "cred_groups": 2,
        "passfiles": 3,
    }
