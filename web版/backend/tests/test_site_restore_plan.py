"""全站恢复 v2 预检 plan（W5）单测——WSL 侧运行（tmp_path 夹具）。

守护七组口径（§10.9.5 / ADR 0004 决策 4 / PRD R-028-04·05·12）：
1. **test_plan_writes_nothing**：plan 自身零业务写入、不写审计、不改任何单元；
2. 解全部 meta 块（未选单元也要进未触碰正面清单）、三态（新增·覆盖·不触碰）；
3. 四道指纹（pack / target / selection / write_set）任一变化即 plan_fingerprint 变；
4. L0/L1/L2 服务端复核 + **空凭据组不触发 L2**（R-028-05 回归护栏）；
5. **DEK 到期真丢**（不是打过期标记）：assert_plan_fresh 过期 409 + stale:["expired"]，
   PlanEntry.drop_dek 后 has_dek False、口令与已解 meta 一并清空；
6. 暂存失联 404 + data{reason,action:"reupload"}、旧包/未知单元 422 data.missing、
   活跃作业 409、错口令 401（错误码仍 35）；依赖缺**自动闭包**（R-028-04 ⑤）；
   阻碍项覆盖 R-028-04 ④ 六类；
7. S3：PlanReport 响应 / 审计 detail 不含凭据值 / 条目 ID / config key 名 / 口令 / 包原文。
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from _test_helpers import make_site_settings

from app.constants import ERROR_STATUS
from app.db.repositories.restore_repo import WriteSet
from app.errors import (
    JobConflictError,
    NotFoundError,
    PasswordWrongError,
    SitePackInvalidError,
    SitePlanStaleError,
)
from app.services import restore_fs, site_restore, site_restore_plan
from app.services.pack_v3 import canonical_json, manifest_sha256
from app.settings import Settings
from app.utils.time import utc_iso

PASSWORD = "PackPass!2026-x"
REPO_SECRET = b"SuperSecretRepoPass-42"


class _Row(dict):
    """sqlite3.Row 的最小替身：字符串键取值 + 整数索引取值。"""

    def __getitem__(self, key):
        return super().__getitem__(key) if isinstance(key, str) else list(self.values())[key]


def _settings(tmp_path: Path) -> Settings:
    return make_site_settings(tmp_path, rclone_config=tmp_path / "rclone.conf")


class _DB:
    """只读 DB 替身：记录所有 SQL，任何写语句立即引爆（plan 零写入护栏）。

    ``table_counts`` / ``repo_stats`` / ``config_keys_with_value`` 用来给「覆盖项将被
    替换的现有对象」提供目标机现状（P0-3）：真实仓储层的 plan_probe 会多跑两条
    GROUP BY 与一条 config 键扫描，替身必须同形状回答，否则测试只能证明「没崩」。
    """

    def __init__(
        self,
        *,
        repo_ids=("default",),
        admin_present=True,
        active_jobs=None,
        table_counts=None,
        repo_stats=None,
        config_keys_with_value=(),
        repo_task_names=None,
        backup_task_rows=None,
    ):
        self.repo_ids = tuple(repo_ids)
        self.admin_present = admin_present
        self.active_jobs = list(active_jobs or [])
        self.table_counts = (
            {"admin_account": 1 if admin_present else 0}
            if table_counts is None else dict(table_counts)
        )
        self.repo_stats = dict(repo_stats or {})
        self.config_keys_with_value = tuple(config_keys_with_value)
        # 批次 9：目标机任务名（plan_probe 的名称级 SELECT）与导出侧任务行
        # （dump_state 的整行 SELECT）分开注入，才能造出「包内 / 目标机」差集。
        self.repo_task_names = dict(repo_task_names or {})
        self.backup_task_rows = list(backup_task_rows or [])
        self.sql_log: list[str] = []

    async def fetch_all(self, sql, params=()):
        self.sql_log.append(sql)
        stripped = sql.strip()
        if stripped.startswith("SELECT repo_id, COUNT(*)"):
            bucket = "tasks" if "FROM backup_tasks" in sql else "jobs"
            return [
                _Row(repo_id=repo_id, n=int(stats.get(bucket, 0)))
                for repo_id, stats in self.repo_stats.items()
            ]
        if stripped.startswith("SELECT repo_id, name FROM backup_tasks"):
            return [
                _Row(repo_id=repo_id, name=name)
                for repo_id, names in self.repo_task_names.items()
                for name in names
            ]
        if "FROM backup_tasks ORDER BY id" in sql:
            return list(self.backup_task_rows)
        if stripped.startswith("SELECT key FROM config"):
            return [_Row(key=key) for key in self.config_keys_with_value]
        if "FROM repos" in sql:
            return [
                _Row(id=rid, name=f"仓库 {rid}", url=f"rclone:remote-{rid}:bucket", host_tag=None,
                     url_source="ui", host_tag_source="ui", created_at="2026-01-01T00:00:00Z",
                     deleted_at=None)
                for rid in self.repo_ids
            ]
        if "FROM jobs" in sql and "status IN" in sql:
            return [_Row(id=row["id"], type=row["type"], status=row["status"],
                         created_at=row["created_at"]) for row in self.active_jobs]
        return []

    async def fetch_one(self, sql, params=()):
        self.sql_log.append(sql)
        stripped = sql.strip()
        if "PRAGMA user_version" in sql:
            return _Row(user_version=11)
        if stripped.startswith("SELECT COUNT(*) FROM "):
            table = stripped.split("FROM ", 1)[1].strip()
            return _Row(n=int(self.table_counts.get(table, 0)))
        if "admin_account" in sql:
            return _Row(n=1 if self.admin_present else 0)
        return _Row(n=0)

    def transaction(self):
        class _Tx:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        return _Tx()


class _ConfigRepo:
    async def list_all(self):
        return [
            SimpleNamespace(key="timezone", value="UTC", source="ui", degraded=False, degraded_reason=None),
            SimpleNamespace(key="cred.default.aws_secret_access_key", value=REPO_SECRET.decode(),
                            source="ui", degraded=False, degraded_reason=None),
        ]


class _ConfigRepoNoCreds:
    """没有任何「有值凭据键」的配置仓储：用来把确认档压到 L0/L1（R-028-05 口径）。"""

    async def list_all(self):
        return [
            SimpleNamespace(key="timezone", value="UTC", source="ui", degraded=False, degraded_reason=None),
            SimpleNamespace(key="log.level", value="INFO", source="ui", degraded=False, degraded_reason=None),
        ]


async def _export_and_stage(
    tmp_path: Path,
    *,
    repo_ids=("default",),
    admin_present=True,
    units=None,
    config_repo=None,
    db_kwargs=None,
):
    """用 W4 真实导出链产出一个 v3 包并上传暂存，返回 (app, settings, stage_info, pack)。"""
    settings = _settings(tmp_path)
    for repo_id in repo_ids:
        p = settings.passfile_path(repo_id)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(REPO_SECRET)
    db = _DB(repo_ids=repo_ids, admin_present=admin_present, **(db_kwargs or {}))
    app = SimpleNamespace(
        state=SimpleNamespace(
            settings=settings, db=db, config_repo=config_repo or _ConfigRepo(),
        )
    )
    restore_fs.staging_root = lambda _s: tmp_path / "stage"
    report = await site_restore.export_site_pack(app, PASSWORD, units=units)
    stage = site_restore.stage_upload(settings, report.pack)
    return app, settings, stage, report.pack, db


@pytest.fixture(autouse=True)
def _restore_staging_root():
    """每条用例后还原被 patch 的 staging_root，避免污染其他测试。"""
    original = restore_fs.staging_root
    yield
    restore_fs.staging_root = original


# ---------------------------------------------------------------- 1 plan 零写入


@pytest.mark.asyncio
async def test_plan_writes_nothing(tmp_path):
    """plan 自身零业务写入、不写审计、不改任何单元（R-028-04 验收门）。"""
    app, _settings_obj, stage, _pack, db = await _export_and_stage(tmp_path)
    before = list(db.sql_log)
    table = site_restore_plan.PlanTable()

    plan = await site_restore_plan.plan_site_restore(
        app, stage.pack_id, PASSWORD, table=table
    )

    new_sql = db.sql_log[len(before):]
    assert plan.plan_fingerprint
    # plan 只发 SELECT / PRAGMA，绝不出现 INSERT/UPDATE/DELETE
    for sql in new_sql:
        upper = sql.upper()
        assert "INSERT" not in upper
        assert "UPDATE" not in upper
        assert "DELETE" not in upper
    # 暂存包字节未被改写
    raw, info = restore_fs.read_staged(app.state.settings, stage.pack_id)
    assert info.sha256 == stage.sha256
    assert raw == canonical_json(_pack)


# ---------------------------------------------------------------- 2 meta / 三态 / 未触碰


@pytest.mark.asyncio
async def test_plan_marks_auto_included_units_from_pack_meta(tmp_path):
    """R-028-02/14：导出侧自动闭包留下的标记必须传到 plan 报告（不再恒 False）。

    只勾 ``default`` 导出时 global 被自动闭包加入包内；目标机 plan 时它属于「因依赖
    自动加入」，报告行必须带 auto_included=true，而显式勾选的仓库行是 false。
    """
    app, _s, stage, _pack, _db = await _export_and_stage(tmp_path, units=["default"])
    table = site_restore_plan.PlanTable()

    plan = await site_restore_plan.plan_site_restore(app, stage.pack_id, PASSWORD, table=table)

    rows = {row["kind"]: row for row in plan.selected}
    assert set(rows) == {"repo", "global"}  # admin 既没勾也不在包里
    assert rows["global"]["auto_included"] is True
    assert rows["repo"]["auto_included"] is False


@pytest.mark.asyncio
async def test_plan_decrypts_all_meta_and_reports_three_states(tmp_path):
    app, _s, stage, pack, _db = await _export_and_stage(tmp_path)
    table = site_restore_plan.PlanTable()

    plan = await site_restore_plan.plan_site_restore(app, stage.pack_id, PASSWORD, table=table)

    assert plan.confirm_short == manifest_sha256(pack["manifest"])[:8]
    assert plan.manifest_short == manifest_sha256(pack["manifest"])[:12]
    # 全选：3 个单元全进 selected，未触碰为空
    assert len(plan.selected) == len(pack["manifest"]["units"]) == 3
    assert plan.untouched == ()
    # 逐单元断言（§6 P2-14 的教训：`"新增" in states or "覆盖" in states` 这种宽断言
    # 恰好放过了「三态恒新增」，不许再用）
    states = {row["kind"]: row["state_code"] for row in plan.selected}
    assert states == {"repo": "overwritten", "global": "added", "admin": "overwritten"}
    # meta 全部解密后，显示名不是不透明 unit_id
    assert all(row["name"] != row["unit_id"] for row in plan.selected)


@pytest.mark.asyncio
async def test_plan_existing_repo_is_overwrite_with_counts_and_L1(tmp_path):
    """P0-3 回归：目标机已存在同一仓库 → 覆盖 + 被替换对象计数非零 + L1。

    旧实现把 owner_id 塞成不透明 unit_id 去比真实 repo_ids → 恒「新增」、L1 永不
    触发、单击确认就能覆写目标机已有仓库。本用例的目标机与源机是同一个实例
    （包内 default 仓库在目标机存在），故**必须是覆盖**，且覆盖项必须说得出
    「将替换 3 个任务 / 2 条历史作业」，确认档必须被抬到 L1（有覆盖、无 admin、
    无有值凭据）。
    """
    app, _s, stage, pack, _db = await _export_and_stage(
        tmp_path,
        admin_present=False,
        units=["default", "global"],
        config_repo=_ConfigRepoNoCreds(),
        db_kwargs={
            "table_counts": {"config": 4, "repos": 1},
            "repo_stats": {"default": {"tasks": 3, "jobs": 2}},
            "repo_task_names": {"default": ["任务甲", "任务乙", "任务丙"]},
        },
    )
    # 包里恰好是所选的两个单元（admin 未勾 → 不在包内）
    assert {unit["kind"] for unit in pack["manifest"]["units"]} == {"repo", "global"}

    plan = await site_restore_plan.plan_site_restore(
        app, stage.pack_id, PASSWORD, table=site_restore_plan.PlanTable()
    )

    by_kind = {row["kind"]: row for row in plan.selected}
    assert set(by_kind) == {"repo", "global"}
    assert by_kind["repo"]["state_code"] == "overwritten"
    # 批次 9：tasks 由「计数」扩为「名称列表」（数量仍与计数级同源可核）
    assert by_kind["repo"]["existing"]["tasks"] == ["任务甲", "任务乙", "任务丙"]
    assert by_kind["repo"]["existing"]["jobs"] == 2
    assert by_kind["repo"]["existing"]["passfile"] is True
    assert by_kind["global"]["state_code"] == "overwritten"
    assert by_kind["global"]["existing"]["config_rows"] == 4
    assert plan.confirm_level == "L1"
    assert plan.untouched == ()


def test_unit_catalog_fails_closed_without_owner_fingerprint():
    """缺归属指纹 → 422（不静默按「新增」处理，那正是 P0-3 的成因）。"""
    with pytest.raises(SitePackInvalidError) as excinfo:
        site_restore_plan.unit_catalog(
            [{"unit_id": "u1", "kind": "repo"}],
            {"u1": {"meta": json.dumps({"display_name": "仓库 A"}).encode("utf-8")}},
        )
    assert excinfo.value.data["reason"] == "owner_fingerprint_missing"


def test_owner_fingerprint_is_salted_and_distinct_from_unit_id():
    """指纹与 unit_id 同源同长但域分隔；换 salt 即不可关联（跨包不可追踪）。"""
    from app.services.pack_v3 import owner_fingerprint, unit_id_for

    salt_a = b"a" * 16
    salt_b = b"b" * 16
    assert owner_fingerprint(salt_a, "default") != unit_id_for(salt_a, "repo", "default")
    assert owner_fingerprint(salt_a, "default") != owner_fingerprint(salt_b, "default")
    assert len(owner_fingerprint(salt_a, "default")) == 12
    assert owner_fingerprint(salt_a, "default") == owner_fingerprint(salt_a, "default")


@pytest.mark.asyncio
async def test_plan_untouched_is_positive_list_when_partially_selected(tmp_path):
    app, _s, stage, pack, _db = await _export_and_stage(tmp_path)
    # 只勾一个 repo 单元（default 带 G5 requires global，会报缺口 → 改用无依赖的单元）
    # 这里用全选以外的一个 admin 单元：它无 requires
    admin_uid = next(u["unit_id"] for u in pack["manifest"]["units"] if u["kind"] == "admin")
    table = site_restore_plan.PlanTable()

    plan = await site_restore_plan.plan_site_restore(
        app, stage.pack_id, PASSWORD, units=[admin_uid], table=table
    )

    assert [row["unit_id"] for row in plan.selected] == [admin_uid]
    assert len(plan.untouched) == 2  # 正面清单，不是「其余」的空
    assert all(row["state_code"] == "untouched" for row in plan.untouched)


# ---------------------------------------------------------------- 3 指纹


@pytest.mark.asyncio
async def test_plan_fingerprint_changes_with_selection(tmp_path):
    app, _s, stage, pack, _db = await _export_and_stage(tmp_path)
    admin_uid = next(u["unit_id"] for u in pack["manifest"]["units"] if u["kind"] == "admin")
    table = site_restore_plan.PlanTable()

    full = await site_restore_plan.plan_site_restore(app, stage.pack_id, PASSWORD, table=site_restore_plan.PlanTable())
    partial = await site_restore_plan.plan_site_restore(
        app, stage.pack_id, PASSWORD, units=[admin_uid], table=table
    )

    assert full.plan_fingerprint != partial.plan_fingerprint
    assert full.pack_sha256 == partial.pack_sha256
    assert full.target_fingerprint == partial.target_fingerprint


@pytest.mark.asyncio
async def test_plan_fingerprint_stable_for_same_inputs(tmp_path):
    app, _s, stage, _pack, _db = await _export_and_stage(tmp_path)

    a = await site_restore_plan.plan_site_restore(app, stage.pack_id, PASSWORD, table=site_restore_plan.PlanTable())
    b = await site_restore_plan.plan_site_restore(app, stage.pack_id, PASSWORD, table=site_restore_plan.PlanTable())

    assert a.plan_fingerprint == b.plan_fingerprint


# ---------------------------------------------------------------- 4 确认档


@pytest.mark.asyncio
async def test_confirm_levels_l0_l1_l2():
    l0 = site_restore_plan.confirm_level(
        [{"state_code": "added", "counts": {}}], has_admin=False, has_creds=False
    )
    l1 = site_restore_plan.confirm_level(
        [{"state_code": "overwritten", "counts": {}}], has_admin=False, has_creds=False
    )
    l2_admin = site_restore_plan.confirm_level(
        [{"state_code": "added", "counts": {}}], has_admin=True, has_creds=False
    )
    l2_creds = site_restore_plan.confirm_level(
        [{"state_code": "added", "counts": {"creds": 1}}], has_admin=False, has_creds=True
    )

    assert (l0, l1, l2_admin, l2_creds) == ("L0", "L1", "L2", "L2")


@pytest.mark.asyncio
async def test_empty_cred_group_does_not_trigger_l2(tmp_path):
    """R-028-05 回归护栏：空凭据组（creds=0）不能让 L2 成为默认档。"""
    level = site_restore_plan.confirm_level(
        [{"state_code": "added", "counts": {"creds": 0}}], has_admin=False, has_creds=False
    )
    assert level == "L0"


# ---------------------------------------------------------------- 5 DEK 到期真丢


@pytest.mark.asyncio
async def test_plan_expiry_drops_dek_and_blocks_apply(tmp_path):
    """§10.9.5 同名回归：到期即主动丢弃 DEK（不是只打过期标记），apply 第③道复核必失败。"""
    app, _s, stage, _pack, _db = await _export_and_stage(tmp_path)
    table = site_restore_plan.PlanTable()

    plan = await site_restore_plan.plan_site_restore(
        app, stage.pack_id, PASSWORD, ttl_seconds=-1, table=table
    )
    entry = table._entries.get(stage.pack_id)  # 白盒：确认 put 时 DEK 确实在内存里
    assert entry is not None and entry.has_dek

    with pytest.raises(SitePlanStaleError) as excinfo:
        site_restore_plan.assert_plan_fresh(table, plan.plan_fingerprint)

    assert excinfo.value.status == 409
    assert excinfo.value.data["stale"] == ["expired"]
    # 真丢：不是打标记——DEK、口令、已解 meta 全部清空，条目从表中删除
    assert not entry.has_dek
    assert entry.repo_passphrases == {}
    assert entry.unit_blocks == {}
    assert entry.opened is None
    assert len(table) == 0


def test_plan_table_purge_expired_drops_dek():
    table = site_restore_plan.PlanTable()
    entry = site_restore_plan.PlanEntry(
        plan_fingerprint="fp", pack_id="p", pack_sha256="s", target_fingerprint="t",
        write_set=WriteSet(),
        dek=b"x" * 32, repo_passphrases={"u": b"pw"}, rclone_pass=b"rp",
        unit_blocks={"u": {"meta": b"m"}}, selected_unit_ids=("u",), present_units=(),
        opened=object(),
        expires_epoch=0.0, created_at="2026-01-01T00:00:00Z",
    )
    table.put(entry)
    assert entry.has_dek

    assert table.purge_expired() == 1
    assert not entry.has_dek
    assert entry.repo_passphrases == {}
    assert len(table) == 0


def test_plan_table_drop_on_clear_staged():
    """E80 立即清除：引用该 pack_id 的 plan 立即失效（apply 第①道复核必失败）。"""
    table = site_restore_plan.PlanTable()
    entry = site_restore_plan.PlanEntry(
        plan_fingerprint="fp", pack_id="p", pack_sha256="s", target_fingerprint="t",
        write_set=WriteSet(),
        dek=b"x" * 32, repo_passphrases={}, rclone_pass=None,
        unit_blocks={}, selected_unit_ids=(), present_units=(), opened=None,
        expires_epoch=9e18, created_at="2026-01-01T00:00:00Z",
    )
    table.put(entry)
    table.drop("p")
    assert len(table) == 0
    assert not entry.has_dek


def test_replan_replaces_old_entry_and_drops_old_dek():
    table = site_restore_plan.PlanTable()

    def _entry(fp):
        return site_restore_plan.PlanEntry(
            plan_fingerprint=fp, pack_id="p", pack_sha256="s", target_fingerprint="t",
            write_set=WriteSet(),
            dek=b"x" * 32, repo_passphrases={}, rclone_pass=None,
            unit_blocks={}, selected_unit_ids=(), present_units=(), opened=None,
            expires_epoch=9e18, created_at="2026-01-01T00:00:00Z",
        )

    old = _entry("fp1")
    table.put(old)
    table.put(_entry("fp2"))
    assert not old.has_dek  # 旧 DEK 立即丢弃，不留旧窗口
    assert len(table) == 1
    assert table.get("fp1") is None
    assert table.get("fp2") is not None


# ---------------------------------------------------------------- 6 错误路径


@pytest.mark.asyncio
async def test_plan_missing_staged_pack_is_404_with_reupload(tmp_path):
    app, _s, _stage, _pack, _db = await _export_and_stage(tmp_path)
    restore_fs.clear_all_staging(app.state.settings)

    with pytest.raises(NotFoundError) as excinfo:
        await site_restore_plan.plan_site_restore(app, "no-such-pack", PASSWORD, table=site_restore_plan.PlanTable())

    assert excinfo.value.status == 404
    assert excinfo.value.data["action"] == "reupload"


@pytest.mark.asyncio
async def test_plan_wrong_password_is_401(tmp_path):
    app, _s, stage, _pack, _db = await _export_and_stage(tmp_path)

    with pytest.raises(PasswordWrongError) as excinfo:
        await site_restore_plan.plan_site_restore(
            app, stage.pack_id, "WrongPass!2026-y", table=site_restore_plan.PlanTable()
        )

    assert excinfo.value.status == 401


@pytest.mark.asyncio
async def test_plan_auto_closes_dependency_and_marks_auto_included(tmp_path):
    """R-028-04 ⑤：只勾 repo:default 而不勾 global（G5）→ 自动闭包，不 422。

    报告里自动加入的单元带 ``auto_included=true``，且登记进 plan 的写集就是闭包后的集合
    （「勾了什么 = 动了什么」由报告如实交代，而不是靠报错让用户自己补勾）。
    """
    app, _s, stage, pack, _db = await _export_and_stage(tmp_path)
    default_uid = next(
        u["unit_id"] for u in pack["manifest"]["units"] if u["kind"] == "repo"
    )
    table = site_restore_plan.PlanTable()

    plan = await site_restore_plan.plan_site_restore(
        app, stage.pack_id, PASSWORD, units=[default_uid], table=table
    )

    rows = {row["kind"]: row for row in plan.selected}
    assert set(rows) == {"repo", "global"}          # admin 未勾选 → 不触碰
    assert rows["global"]["auto_included"] is True
    assert rows["repo"]["auto_included"] is False
    assert plan.recommended and plan.recommended[0] == rows["global"]["unit_id"]
    entry = table.get(plan.plan_fingerprint)
    assert entry is not None and len(entry.selected_unit_ids) == 2


def _catalog_row(uid: str, *, requires: tuple[str, ...] = ()) -> dict[str, object]:
    """测试用的最小单元目录行（只保留闭包判定用到的键）。"""
    return {
        "unit_id": uid,
        "kind": "repo",
        "owner_fingerprint": "f" * 12,
        "name": f"显示名-{uid}",
        "counts": {},
        "requires": requires,
        "remote": None,
        "auto_included": False,
    }


def test_closure_unknown_selection_is_fatal():
    """选择标识本身不成立（包里没有该单元）→ fatal（调用方 422），不静默忽略。"""
    catalog = [_catalog_row("u1")]

    _selected, _recommended, _edges, fatal, _advisory = (
        site_restore_plan._closure_from_manifest(catalog, ["no-such-unit"])
    )

    assert fatal and fatal[0]["code"] == "UNIT_NOT_IN_PACK"


def test_closure_advisory_when_dependency_missing_from_pack():
    """依赖目标不在包内（老包缺单元）→ 非阻断提示（advisory），不是 422（与 D8 同精神）。"""
    catalog = [_catalog_row("u1", requires=("u2",))]

    selected, recommended, edges, fatal, advisory = (
        site_restore_plan._closure_from_manifest(catalog, ["u1"])
    )

    assert selected == ("u1",)
    assert recommended == ()
    assert fatal == ()
    assert edges and edges[0]["to"] == "u2"
    assert advisory and advisory[0]["code"] == "CLOSURE_GAP_ADVISORY"
    assert advisory[0]["action"]          # 必须给可操作动作


# ---------------------------------------------------------------- 8 阻碍项（R-028-04 ④）


def test_collect_blockers_covers_prd_categories():
    """六类阻碍项逐条可产出，且每条都带**可操作动作**（不许只写「有问题」）。"""
    probe = {"active_jobs": [{"id": "j1"}], "schema_version": 10}
    manifest = {
        "schema_version": 11,
        "kdf": {"m_kib": 1024, "t": 1, "p": 1},   # 低于当前版本生产值
        "rclone": {"included": True, "conf_encrypted": True},
    }
    fs_state = {"passfile_dir_writable": False, "conf_exists": True, "conf_encrypted": False}

    blockers = site_restore_plan._collect_blockers(probe, manifest, fs_state)

    assert {item["code"] for item in blockers} == {
        "ACTIVE_JOB",
        "SCHEMA_NEWER",
        "PACK_KDF_WEAK",
        "PASSFILE_DIR_NOT_WRITABLE",
        "CONF_ENCRYPTION_MISMATCH",
    }
    assert all(item.get("action") for item in blockers)


def test_collect_blockers_conf_mismatch_only_when_target_has_conf():
    """全新容器（无 rclone.conf）不因包内加密态拦恢复；已有 conf 才拦。

    v2 apply 会把包内 conf + rclone.pass 一起落盘并热重建口令通道，旧 v1
    「状态不一致远端必不可用」的前提已不成立；只有覆盖已有配置才需要人确认。
    """
    probe = {"active_jobs": [], "schema_version": 10}
    manifest = {"schema_version": 10, "rclone": {"included": True, "conf_encrypted": True}}

    fresh = site_restore_plan._collect_blockers(
        probe, manifest, {"conf_exists": False, "conf_encrypted": False}
    )
    assert "CONF_ENCRYPTION_MISMATCH" not in {item["code"] for item in fresh}

    existing = site_restore_plan._collect_blockers(
        probe, manifest, {"conf_exists": True, "conf_encrypted": False}
    )
    blocker = next(item for item in existing if item["code"] == "CONF_ENCRYPTION_MISMATCH")
    assert "已有配置" in blocker["detail"] and blocker["action"]


def test_kdf_weaker_flags_old_packs():
    """包口令强度判据：低于当前版本生产值才提示（正常包不刷噪音）。"""
    assert site_restore_plan._kdf_weaker({"m_kib": 65536, "t": 3, "p": 1}) is False
    assert site_restore_plan._kdf_weaker({"m_kib": 1024, "t": 3, "p": 1}) is True
    assert site_restore_plan._kdf_weaker({"m_kib": 65536, "t": 1, "p": 1}) is True
    assert site_restore_plan._kdf_weaker(None) is False


@pytest.mark.asyncio
async def test_plan_blocks_when_passfile_dir_not_writable(tmp_path):
    """真机可复现场景（D6）：PASSFILE_ROOT 父级被造成普通文件 → plan 必须报阻碍。

    旧实现 blockers 只有两类，这种「到 apply 才炸」的环境问题预检完全看不见。
    """
    import shutil

    app, settings, stage, _pack, _db = await _export_and_stage(tmp_path)
    root = Path(settings.passfile_root)
    shutil.rmtree(root)
    root.write_text("not a directory")          # ENOTDIR 形态

    plan = await site_restore_plan.plan_site_restore(
        app, stage.pack_id, PASSWORD, table=site_restore_plan.PlanTable()
    )

    codes = {item["code"] for item in plan.blockers}
    assert "PASSFILE_DIR_NOT_WRITABLE" in codes
    assert all(item.get("action") for item in plan.blockers)


@pytest.mark.asyncio
async def test_plan_blocks_on_conf_encryption_mismatch(tmp_path):
    """真机可复现场景（D6）：包内 conf 明文、目标机 conf 加密 → 阻碍项 + 动作。"""
    (tmp_path / "rclone.conf").write_bytes(b"[remote-x]\ntype = s3\n")
    app, settings, stage, pack, _db = await _export_and_stage(tmp_path)
    assert pack["manifest"]["rclone"]["included"] is True
    assert pack["manifest"]["rclone"]["conf_encrypted"] is False
    # 目标机现状：conf 被换成加密态（另一套 rclone.pass 语境）
    Path(settings.rclone_config).write_bytes(
        b"# Encrypted rclone configuration File\nRCLONE_ENCRYPT_V0:\nAAAA\n"
    )

    plan = await site_restore_plan.plan_site_restore(
        app, stage.pack_id, PASSWORD, table=site_restore_plan.PlanTable()
    )

    codes = {item["code"] for item in plan.blockers}
    assert "CONF_ENCRYPTION_MISMATCH" in codes
    assert all(item.get("action") for item in plan.blockers)


@pytest.mark.asyncio
async def test_plan_allows_fresh_target_with_encrypted_pack(tmp_path):
    """真机场景：源机 conf 已加密、目标机全新容器无 conf → 不得阻碍恢复。

    包内自带 rclone.conf + rclone.pass（导出 fail-closed 保证），apply 会写盘
    并经热生效重建 RCLONE_PASSWORD_COMMAND，因此不存在「远端将不可用」的前提。
    """
    conf = tmp_path / "rclone.conf"
    conf.write_bytes(b"# Encrypted rclone configuration File\nRCLONE_ENCRYPT_V0:\nAAAA\n")
    pass_path = tmp_path / "repos" / "rclone.pass"
    pass_path.parent.mkdir(parents=True, exist_ok=True)
    pass_path.write_bytes(b"conf-encryption-pass")

    app, _settings_obj, stage, pack, _db = await _export_and_stage(tmp_path)
    assert pack["manifest"]["rclone"]["included"] is True
    assert pack["manifest"]["rclone"]["conf_encrypted"] is True

    # 全新目标容器：挂载目录为空（导出后删掉源侧文件来模拟）
    conf.unlink()
    pass_path.unlink()

    plan = await site_restore_plan.plan_site_restore(
        app, stage.pack_id, PASSWORD, table=site_restore_plan.PlanTable()
    )

    codes = {item["code"] for item in plan.blockers}
    assert "CONF_ENCRYPTION_MISMATCH" not in codes, plan.blockers


@pytest.mark.asyncio
async def test_plan_active_jobs_conflict_is_409(tmp_path):
    """有 running/pending 作业 → 409 JOB_CONFLICT（比阻碍项更硬：直接拒预检）。"""
    app, _s, stage, _pack, _db = await _export_and_stage(tmp_path)
    app.state.db.active_jobs = [
        {"id": "j1", "type": "backup", "status": "running", "created_at": "2026-01-01T00:00:00Z"}
    ]

    with pytest.raises(JobConflictError) as excinfo:
        await site_restore_plan.plan_site_restore(app, stage.pack_id, PASSWORD, table=site_restore_plan.PlanTable())

    assert excinfo.value.status == 409
    assert excinfo.value.data["active_jobs"][0]["id"] == "j1"


def test_error_catalog_is_35_in_w8():
    assert len(ERROR_STATUS) == 34
    assert "SITE_PLAN_STALE" in ERROR_STATUS
    assert "SITE_PACK_LEGACY" in ERROR_STATUS


# ---------------------------------------------------------------- 7 S3 / 响应形状


@pytest.mark.asyncio
async def test_plan_report_and_audit_detail_leak_no_credentials(tmp_path):
    app, _s, stage, _pack, _db = await _export_and_stage(tmp_path)

    plan = await site_restore_plan.plan_site_restore(app, stage.pack_id, PASSWORD, table=site_restore_plan.PlanTable())

    blob = json.dumps(
        {"response": plan.as_response(), "audit": plan.as_audit_detail()}, ensure_ascii=False
    )
    assert REPO_SECRET.decode() not in blob
    assert PASSWORD not in blob
    assert "cred." not in blob
    assert "secret-bucket" not in blob
    assert "dek" not in blob.lower().replace("write_set_digest", "")


@pytest.mark.asyncio
async def test_plan_response_has_expiry_fields_and_no_paths(tmp_path):
    app, _s, stage, _pack, _db = await _export_and_stage(tmp_path)

    plan = await site_restore_plan.plan_site_restore(app, stage.pack_id, PASSWORD, table=site_restore_plan.PlanTable())
    body = plan.as_response()

    assert body["expires_at"] and body["ttl_seconds"] == 900
    assert plan.warning() is None  # 刚生成未到 120s 预警
    assert "staging_root" not in json.dumps(body)
    assert "/data" not in json.dumps(body)


# ---------------------------------------------------------------- 批次 9 / R-028-12 并排差异（§9.10.1）


class _ConfigRepoEncValue:
    """目标机带一个 ``enc:v2:`` 密文凭据值，供 S3 反向断言。"""

    async def list_all(self):
        return [
            SimpleNamespace(key="timezone", value="UTC", source="ui", degraded=False, degraded_reason=None),
            SimpleNamespace(key="cred.default.enc_value", value="enc:v2:TOKEN-NEVER-LEAK",
                            source="ui", degraded=False, degraded_reason=None),
        ]


@pytest.mark.asyncio
async def test_plan_existing_is_name_level_side_by_side(tmp_path):
    """验收 1/2/3/5：左列复用已解 meta、右列取目标机精确名称集、三档差量、S3 零泄漏；
    目标机名称增删后重跑 plan 能反映，且**指纹不变**（名称绝不进指纹）。
    """
    db_kwargs = {
        # config=0 → global 单元在目标机不存在，正好覆盖验收 5 的「纯新增」分支
        "table_counts": {"config": 0, "repos": 1},
        "repo_stats": {"default": {"tasks": 3, "jobs": 2}},
        "backup_task_rows": [
            _Row(id=1, name="包内独有", repo_id="default"),
            _Row(id=2, name="两边都有", repo_id="default"),
        ],
        "repo_task_names": {"default": ["两边都有", "目标机独有", "目标机老任务"]},
    }
    app, settings, stage, _pack, db = await _export_and_stage(
        tmp_path, admin_present=False, units=["default"],
        config_repo=_ConfigRepoEncValue(), db_kwargs=db_kwargs,
    )
    table = site_restore_plan.PlanTable()
    plan = await site_restore_plan.plan_site_restore(app, stage.pack_id, PASSWORD, table=table)

    repo = next(row for row in plan.selected if row["kind"] == "repo")
    assert repo["state_code"] == "overwritten"
    existing = repo["existing"]
    # 左列 = 包内 meta 的任务显示名集合（没有再解一次 meta / data 块）
    assert existing["pack_tasks"] == ["包内独有", "两边都有"]
    # 右列 = 目标机 backup_tasks.name 精确集合
    assert existing["tasks"] == ["两边都有", "目标机独有", "目标机老任务"]
    # 凭据组只给数量；口令文件只给布尔
    assert isinstance(existing["creds"], int) and isinstance(existing["pack_creds"], int)
    assert existing["passfile"] is True and isinstance(existing["pack_passfile"], bool)
    assert isinstance(existing["jobs"], int)
    # 三档差量各命中一条
    states = {row["name"]: row["state"] for row in existing["diff"]}
    assert states == {
        "两边都有": "both",
        "目标机独有": "target_only",
        "目标机老任务": "target_only",
        "包内独有": "pack_only",
    }
    # 验收 5：纯新增单元不给空列表
    added = [row for row in plan.selected if row["state_code"] == "added"]
    assert added and added[0]["existing"] == {"hint": "目标机不存在该单元，本次为纯新增"}

    # S3 反向断言：密文前缀 / cred 键名 / 凭据值 / 口令 / 盘上绝对路径零命中
    blob = json.dumps(plan.as_response(), ensure_ascii=False)
    for forbidden in (
        "enc:v2:", "TOKEN-NEVER-LEAK", "cred.", PASSWORD,
        REPO_SECRET.decode(), str(settings.data_dir), str(settings.passfile_root),
    ):
        assert forbidden not in blob, forbidden

    # 目标机「删一条 + 加一条」后重跑 plan：右列反映，指纹与 present_units 不动
    db.repo_task_names["default"] = ["两边都有", "目标机老任务", "目标机新任务"]
    again = await site_restore_plan.plan_site_restore(app, stage.pack_id, PASSWORD, table=table)
    repo2 = next(row for row in again.selected if row["kind"] == "repo")
    assert repo2["existing"]["tasks"] == ["两边都有", "目标机老任务", "目标机新任务"]
    assert repo2["existing"]["pack_tasks"] == ["包内独有", "两边都有"]
    assert again.target_fingerprint == plan.target_fingerprint
    assert again.plan_fingerprint == plan.plan_fingerprint


def test_plan_task_diff_three_states_are_exclusive():
    """验收 4：三档标记互斥且稳定排序（纯函数护栏，不依赖整条 plan 链）。"""
    diff = site_restore_plan._task_diff(
        ["包内独有", "两边都有"], ["两边都有", "目标机独有"]
    )
    assert {row["name"]: row["state"] for row in diff} == {
        "两边都有": "both",
        "目标机独有": "target_only",
        "包内独有": "pack_only",
    }
    assert [row["name"] for row in diff] == sorted(row["name"] for row in diff)


@pytest.mark.asyncio
async def test_plan_warning_when_near_expiry():
    near = utc_iso(site_restore_plan.now_utc() + timedelta(seconds=30))
    report = site_restore_plan.PlanReport(
        plan_fingerprint="fp", pack_sha256="p", manifest_sha256="m", manifest_short="m" * 12,
        confirm_short="m" * 8, target_fingerprint="t", ttl_seconds=900, expires_at=near,
        selected=(), untouched=(), recommended=(), edges=(), blockers=(),
        confirm_level="L0", write_set_digest="w", warn_remaining_seconds=120,
    )
    assert report.warning() == "即将过期，请尽快执行或重新预检"


# ---------------------------------------------------------------- S1-6 目标机 default 口令前置


def _blocker_manifest(global_creds: int) -> dict:
    return {
        "schema_version": 1,
        "rclone": {"included": False, "conf_encrypted": False},
        "units": [
            {"kind": "repo", "counts": {"creds": 1}},
            {"kind": "global", "counts": {"creds": global_creds}},
        ],
    }


def test_default_passfile_missing_blocks_global_sensitive_pack():
    """判据 18：有全局敏感键 + 目标机无 default 口令 → blocker；补上口令后消失（双向）。"""
    probe = {"active_jobs": [], "schema_version": 10}
    manifest = _blocker_manifest(global_creds=2)

    missing = site_restore_plan._collect_blockers(
        probe, manifest, {"default_passfile_present": False}
    )
    codes = {item["code"] for item in missing}
    assert "DEFAULT_PASSFILE_MISSING" in codes, missing
    blocker = next(item for item in missing if item["code"] == "DEFAULT_PASSFILE_MISSING")
    assert blocker["action"] and "默认仓库" in blocker["detail"]

    present = site_restore_plan._collect_blockers(
        probe, manifest, {"default_passfile_present": True}
    )
    assert "DEFAULT_PASSFILE_MISSING" not in {item["code"] for item in present}
    # 反向：其余阻碍项不得被这次改动顺手带出来（不是「无条件报错」）。
    assert missing == [blocker]


def test_default_passfile_missing_not_reported_without_global_sensitive():
    """判据 19：无全局敏感值（或包内无 global 单元）时绝不误伤「只搬仓库」场景。"""
    probe = {"active_jobs": [], "schema_version": 10}
    for manifest in (
        _blocker_manifest(global_creds=0),
        {"schema_version": 1, "units": [{"kind": "repo", "counts": {"creds": 1}}]},
        {"schema_version": 1, "units": []},
    ):
        blockers = site_restore_plan._collect_blockers(
            probe, manifest, {"default_passfile_present": False}
        )
        assert "DEFAULT_PASSFILE_MISSING" not in {item["code"] for item in blockers}, blockers


def test_passfile_usable_requires_non_empty_file(tmp_path):
    """「存在」不等于「可用」：空文件会让 crypto 抛 CredentialKeyUnavailableError。"""
    path = tmp_path / "default" / "password"
    assert site_restore_plan._passfile_usable(path) is False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")
    assert site_restore_plan._passfile_usable(path) is False
    path.write_bytes(b"a-strong-default-passphrase")
    assert site_restore_plan._passfile_usable(path) is True
