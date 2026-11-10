"""全站恢复 v2 预检 plan（W5）单测——WSL 侧运行（tmp_path 夹具）。

守护七组口径（§10.9.5 / ADR 0004 决策 4 / PRD R-028-04·05·12）：
1. **test_plan_writes_nothing**：plan 自身零业务写入、不写审计、不改任何单元；
2. 解全部 meta 块（未选单元也要进未触碰正面清单）、三态（新增·覆盖·不触碰）；
3. 四道指纹（pack / target / selection / write_set）任一变化即 plan_fingerprint 变；
4. L0/L1/L2 服务端复核 + **空凭据组不触发 L2**（R-028-05 回归护栏）；
5. **DEK 到期真丢**（不是打过期标记）：assert_plan_fresh 过期 409 + stale:["expired"]，
   PlanEntry.drop_dek 后 has_dek False、口令与已解 meta 一并清空；
6. 暂存失联 404 + data{reason,action:"reupload"}、闭包缺口 422 data.missing、
   活跃作业 409、错口令 401（错误码仍 34，W8 才立新码）；
7. S3：PlanReport 响应 / 审计 detail 不含凭据值 / 条目 ID / config key 名 / 口令 / 包原文。
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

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
    return Settings(
        data_dir=str(tmp_path / "data"),
        passfile_root=str(tmp_path / "repos"),
        rclone_config=str(tmp_path / "rclone.conf"),
        site_pack_stage_ttl_seconds=1800,
        site_plan_ttl_seconds=900,
        site_pack_max_bytes=64 * 1024 * 1024,
    )


class _DB:
    """只读 DB 替身：记录所有 SQL，任何写语句立即引爆（plan 零写入护栏）。"""

    def __init__(self, *, repo_ids=("default",), admin_present=True, active_jobs=None):
        self.repo_ids = tuple(repo_ids)
        self.admin_present = admin_present
        self.active_jobs = list(active_jobs or [])
        self.sql_log: list[str] = []

    async def fetch_all(self, sql, params=()):
        self.sql_log.append(sql)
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
        if "PRAGMA user_version" in sql:
            return _Row(user_version=11)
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


async def _export_and_stage(tmp_path: Path, *, repo_ids=("default",), admin_present=True):
    """用 W4 真实导出链产出一个 v3 包并上传暂存，返回 (app, settings, stage_info, pack)。"""
    settings = _settings(tmp_path)
    p = settings.passfile_path("default")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(REPO_SECRET)
    db = _DB(repo_ids=repo_ids, admin_present=admin_present)
    app = SimpleNamespace(state=SimpleNamespace(settings=settings, db=db, config_repo=_ConfigRepo()))
    restore_fs.staging_root = lambda _s: tmp_path / "stage"
    report = await site_restore.export_site_pack(app, PASSWORD)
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
async def test_plan_decrypts_all_meta_and_reports_three_states(tmp_path):
    app, _s, stage, pack, _db = await _export_and_stage(tmp_path)
    table = site_restore_plan.PlanTable()

    plan = await site_restore_plan.plan_site_restore(app, stage.pack_id, PASSWORD, table=table)

    assert plan.confirm_short == manifest_sha256(pack["manifest"])[:8]
    assert plan.manifest_short == manifest_sha256(pack["manifest"])[:12]
    # 全选：3 个单元全进 selected，未触碰为空
    assert len(plan.selected) == len(pack["manifest"]["units"]) == 3
    assert plan.untouched == ()
    states = {row["state"] for row in plan.selected}
    assert "新增" in states or "覆盖" in states
    # meta 全部解密后，显示名不是不透明 unit_id
    assert all(row["name"] != row["unit_id"] for row in plan.selected)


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
    assert all(row["state"] == "不触碰" for row in plan.untouched)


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
        [{"state": "新增", "counts": {}}], has_admin=False, has_creds=False
    )
    l1 = site_restore_plan.confirm_level(
        [{"state": "覆盖", "counts": {}}], has_admin=False, has_creds=False
    )
    l2_admin = site_restore_plan.confirm_level(
        [{"state": "新增", "counts": {}}], has_admin=True, has_creds=False
    )
    l2_creds = site_restore_plan.confirm_level(
        [{"state": "新增", "counts": {"creds": 1}}], has_admin=False, has_creds=True
    )

    assert (l0, l1, l2_admin, l2_creds) == ("L0", "L1", "L2", "L2")


@pytest.mark.asyncio
async def test_empty_cred_group_does_not_trigger_l2(tmp_path):
    """R-028-05 回归护栏：空凭据组（creds=0）不能让 L2 成为默认档。"""
    level = site_restore_plan.confirm_level(
        [{"state": "新增", "counts": {"creds": 0}}], has_admin=False, has_creds=False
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
async def test_plan_closure_gap_is_422_with_missing(tmp_path):
    """勾 default 而不勾 global（G5）→ 422 data.missing，不静默自动带入。"""
    app, _s, stage, pack, _db = await _export_and_stage(tmp_path)
    default_uid = next(
        u["unit_id"] for u in pack["manifest"]["units"]
        if u["kind"] == "repo"
    )
    table = site_restore_plan.PlanTable()

    with pytest.raises(SitePackInvalidError) as excinfo:
        await site_restore_plan.plan_site_restore(
            app, stage.pack_id, PASSWORD, units=[default_uid], table=table
        )

    assert excinfo.value.status == 422
    assert excinfo.value.data["missing"]
    assert any(item["code"] == "GLOBAL_REQUIRED" for item in excinfo.value.data["missing"])
    assert len(table) == 0  # 缺口时绝不登记 plan（DEK 不驻留）


@pytest.mark.asyncio
async def test_plan_active_jobs_conflict_is_409(tmp_path):
    app, _s, stage, _pack, _db = await _export_and_stage(tmp_path)
    app.state.db.active_jobs = [
        {"id": "j1", "type": "backup", "status": "running", "created_at": "2026-01-01T00:00:00Z"}
    ]

    with pytest.raises(JobConflictError) as excinfo:
        await site_restore_plan.plan_site_restore(app, stage.pack_id, PASSWORD, table=site_restore_plan.PlanTable())

    assert excinfo.value.status == 409
    assert excinfo.value.data["active_jobs"][0]["id"] == "j1"


def test_error_catalog_is_35_in_w8():
    assert len(ERROR_STATUS) == 35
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


@pytest.mark.asyncio
async def test_plan_warning_when_near_expiry():
    near = utc_iso(site_restore_plan.now_utc() + timedelta(seconds=30))
    report = site_restore_plan.PlanReport(
        plan_fingerprint="fp", pack_sha256="p", manifest_sha256="m", manifest_short="m" * 12,
        confirm_short="m" * 8, target_fingerprint="t", ttl_seconds=900, expires_at=near,
        selected=(), untouched=(), recommended=(), edges=(), blockers=(),
        confirm_level="L0", write_set_digest="w",
    )
    assert report.warning() == "即将过期，请尽快执行或重新预检"
