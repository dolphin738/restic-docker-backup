"""全站恢复 v2 的回滚引擎 + 恢复点列表（W7）单测——WSL 侧运行（tmp_path + 真 Database）。

守护口径（设计 §10.9.6 / ADR 0004 决策 5 / PRD R-028-07 / US-028-06）：
1. **全链路成功后回滚**：export → plan → apply（committed）→ rollback，DB 写集行、
   口令文件 / conf 字节逐项恢复到「本次 apply 之前」，未触碰面 sha256 前后全等；
2. **留新代**：回滚前现场先抄成新的一代（phase=committed、status=available），
   被用掉的一代转 status=used，第 4 代淘汰（恰 3 代）；
3. 恢复点列表只回**显示名** + 机读状态码 status_code（available / used /
   unavailable），绝不回中文协议值、不回不透明 unit_id（R-028-02）；
4. 前置 fail-closed：点不存在 / 非 committed / 已被使用 / 空写集 / 活跃作业 /
   已有恢复在跑，一律在写任何数据之前拒绝；
5. `site.rollback` 审计 detail 只含短码 / 单元名 / 恢复点名 / result，零凭据（S3）；
6. 错误码仍 34（W8 才 34 → 35）；S6 危险动作 30 → 31 由红线双保险断言。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.constants import AUDIT_SITE_ROLLBACK, ERROR_STATUS
from app.db.database import Database
from app.db.repositories.restore_repo import RestoreRepo, WriteSet
from app.errors import JobConflictError, NotFoundError, SitePackInvalidError
from app.services import (
    restore_fs,
    site_restore,
    site_restore_apply,
    site_restore_plan,
    site_restore_rollback,
)
from app.settings import Settings

PASSWORD = "PackPass!2026-x"
OLD_SECRET = b"OldRepoPass-1111"
NEW_SECRET = b"NewRepoPass-2222"
THIRD_SECRET = b"ThirdRepoPass-3333"
OLD_CONF = b"[old]\ntype = local\n"
NEW_CONF = b"[new]\ntype = s3\n"
THIRD_CONF = b"[third]\ntype = b2\n"

_NOW = "2026-01-01T00:00:00Z"


class _ConfigRepo:
    def __init__(self, tz: str = "UTC"):
        self.tz = tz

    async def list_all(self):
        return [
            SimpleNamespace(key="timezone", value=self.tz, source="ui",
                            degraded=False, degraded_reason=None),
        ]

    @staticmethod
    def encode_for_storage(key: str, value: str | None) -> str | None:
        """测试替身：无加密组件，存储形态 = 原文（D8 要求 apply 写库前必须过这个入口）。"""
        return value


class _Audit:
    def __init__(self):
        self.records: list[tuple[str, dict]] = []

    async def record(self, action, *, target=None, detail=None, result="ok"):
        self.records.append((action, dict(detail or {})))
        return len(self.records)


class _Scheduler:
    async def reload(self):
        return None


@pytest.fixture(autouse=True)
def _restore_roots():
    originals = (restore_fs.staging_root, restore_fs.restore_root, restore_fs.points_root)
    yield
    restore_fs.staging_root, restore_fs.restore_root, restore_fs.points_root = originals


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=str(tmp_path / "data"),
        passfile_root=str(tmp_path / "repos"),
        rclone_config=str(tmp_path / "rclone.conf"),
        site_pack_stage_ttl_seconds=1800,
        site_plan_ttl_seconds=900,
        site_pack_max_bytes=64 * 1024 * 1024,
        site_restore_keep_count=3,
    )


async def _seed(db: Database, settings: Settings, *, name: str, tz: str,
                secret: bytes, conf: bytes, admin_hash: str, job_id: str) -> None:
    """把 DB + 文件面置成一个确定的状态（OLD 或 NEW）。"""
    await db.write("UPDATE repos SET name = ?, url = ? WHERE id = 'default'",
                   (name, f"rclone:remote-{name}:bucket"))
    await db.write(
        "INSERT INTO config (key, value, source, updated_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        ("timezone", tz, "ui", _NOW),
    )
    await db.write(
        "INSERT INTO admin_account (id, password_hash, must_change, bootstrap_shown, updated_at) "
        "VALUES (1, ?, 0, 0, ?) ON CONFLICT(id) DO UPDATE SET password_hash = excluded.password_hash",
        (admin_hash, _NOW),
    )
    await db.write("DELETE FROM jobs")
    await db.write(
        "INSERT INTO jobs (id, type, status, trigger, log_path, created_at) "
        "VALUES (?, 'backup', 'success', 'manual', ?, ?)",
        (job_id, f"/data/jobs/{job_id}.log", _NOW),
    )
    p = settings.passfile_path("default")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(secret)
    Path(str(settings.rclone_config)).write_bytes(conf)


async def _make_app(tmp_path: Path) -> tuple[SimpleNamespace, Settings, Database, _Audit]:
    settings = _settings(tmp_path)
    db = Database(tmp_path / "restic.db")
    await db.connect()
    config_repo = _ConfigRepo()
    audit = _Audit()
    app = SimpleNamespace(state=SimpleNamespace(
        settings=settings, db=db, config_repo=config_repo, scheduler=_Scheduler(),
        audit=audit, restic=SimpleNamespace(set_timezone=lambda _x: None),
    ))
    restore_fs.staging_root = lambda _s: tmp_path / "stage"
    restore_fs.restore_root = lambda _s: tmp_path / "restore"
    restore_fs.points_root = lambda _s: tmp_path / "restore" / "points"
    return app, settings, db, audit


async def _apply_chain(app, tmp_path: Path):
    """OLD 状态导出包 → 把现场改成 NEW → plan/apply（写入 OLD）→ 返回 committed 点。"""
    db, settings = app.state.db, app.state.settings
    await _seed(db, settings, name="旧仓库", tz="Asia/Shanghai", secret=OLD_SECRET,
                conf=OLD_CONF, admin_hash="$argon2id$OLD", job_id="job-old")
    app.state.config_repo = _ConfigRepo(tz="Asia/Shanghai")
    report = await site_restore.export_site_pack(app, PASSWORD)

    # apply 之前的现场 = NEW（导入前的状态）；包内容 = OLD。
    await _seed(db, settings, name="新仓库", tz="UTC", secret=NEW_SECRET,
                conf=NEW_CONF, admin_hash="$argon2id$NEW", job_id="job-new")
    app.state.config_repo = _ConfigRepo(tz="UTC")

    stage = site_restore.stage_upload(settings, report.pack)
    table = site_restore_plan.PlanTable()
    plan = await site_restore_plan.plan_site_restore(
        app, stage.pack_id, PASSWORD, table=table
    )
    applied = await site_restore_apply.apply_site_restore(
        app, plan.plan_fingerprint, table=table
    )
    assert applied.status == "success", applied.error
    point_id = str(applied.restore_point_id)
    return report, point_id


async def _rows(db: Database, sql: str) -> list[dict]:
    return [dict(row) for row in await db.fetch_all(sql)]


# ---------------------------------------------------------------- 1 纯逻辑 / 契约


def test_error_catalog_is_35_in_w8():
    assert len(ERROR_STATUS) == 35
    assert "SITE_PLAN_STALE" in ERROR_STATUS
    assert "SITE_PACK_LEGACY" in ERROR_STATUS

def test_rollback_action_constant_is_registered():
    assert AUDIT_SITE_ROLLBACK == "site.rollback"


def test_write_set_roundtrip_from_point_state():
    ws = site_restore_rollback._write_set_from_state(
        {"write_set": {"repo_ids": ["default", "r2"], "config_keys": ["timezone"],
                       "admin": True, "forms": False}}
    )
    assert ws == WriteSet(repo_ids=("default", "r2"), config_keys=("timezone",),
                          admin=True, forms=False)
    assert json.loads(ws.as_json())["repo_ids"] == ["default", "r2"]


def test_state_from_tables_takes_single_admin_row():
    state = site_restore_rollback._state_from_tables(
        {"repos": [{"id": "default"}], "backup_tasks": [], "config": [],
         "admin_account": [{"password_hash": "h"}], "rclone_credential_forms": []}
    )
    assert state["admin_account"] == {"password_hash": "h"}
    assert state["repos"] == [{"id": "default"}]
    empty = site_restore_rollback._state_from_tables({"admin_account": []})
    assert empty["admin_account"] is None


def test_list_points_maps_status_and_never_exposes_unit_id(tmp_path):
    settings = _settings(tmp_path)
    restore_fs.restore_root = lambda _s: tmp_path / "restore"
    restore_fs.points_root = lambda _s: tmp_path / "restore" / "points"
    common = dict(kind="restore", unit_names=["默认仓库", "全局配置"],
                  plan_fingerprint="fp", manifest_short="abcd1234efgh",
                  write_set={"repo_ids": ["default"]}, tables={}, target={}, files={})
    committed = restore_fs.create_restore_point(
        settings, point_id="20261110T000001-a11111", **common)
    restore_fs.mark_restore_point(settings, committed,
                                  phase=restore_fs.PHASE_COMMITTED, status="available")
    used = restore_fs.create_restore_point(
        settings, point_id="20261110T000002-b22222", **common)
    restore_fs.mark_restore_point(settings, used,
                                  phase=restore_fs.PHASE_COMMITTED, status="used")
    pending = restore_fs.create_restore_point(
        settings, point_id="20261110T000003-c33333", **common)

    listed = site_restore_rollback.list_points(settings)
    by_id = {row["point_id"]: row for row in listed}
    assert by_id[committed]["status_code"] == "available"
    assert by_id[used]["status_code"] == "used"
    assert by_id[pending]["status_code"] == "unavailable"
    assert all("status" not in row for row in listed)  # 后端不再回中文协议值
    assert by_id[committed]["unit_names"] == ["默认仓库", "全局配置"]
    assert by_id[committed]["manifest_short"] == "abcd1234efgh"
    blob = json.dumps(listed, ensure_ascii=False)
    # 不透明 unit_id（12 位 hex）不得出现在列表里；这里用显示名，不含 unit- 句柄
    assert "unit-" not in blob
    assert "u3f9" not in blob


# ---------------------------------------------------------------- 2 前置 fail-closed


@pytest.mark.asyncio
async def test_rollback_rejects_missing_point(tmp_path):
    app, _s, db, audit = await _make_app(tmp_path)
    with pytest.raises(NotFoundError) as exc:
        await site_restore_rollback.rollback_site_restore(app, "no-such-point")
    assert exc.value.data["reason"] == "point_unavailable"
    assert audit.records == []
    await db.close()


@pytest.mark.asyncio
async def test_rollback_rejects_non_committed_and_used_points(tmp_path):
    app, settings, db, _audit = await _make_app(tmp_path)
    common = dict(kind="restore", unit_names=["默认仓库"], plan_fingerprint="fp",
                  manifest_short="abcd", write_set={"repo_ids": ["default"]},
                  tables={"repos": [{"id": "default"}]}, target={}, files={})
    pending = restore_fs.create_restore_point(
        settings, point_id="20261110T000001-a11111", **common)
    used = restore_fs.create_restore_point(
        settings, point_id="20261110T000002-b22222", **common)
    restore_fs.mark_restore_point(settings, used,
                                  phase=restore_fs.PHASE_COMMITTED, status="used")
    for pid in (pending, used):
        with pytest.raises(NotFoundError):
            await site_restore_rollback.rollback_site_restore(app, pid)
    await db.close()


@pytest.mark.asyncio
async def test_rollback_rejects_empty_write_set(tmp_path):
    app, settings, db, _audit = await _make_app(tmp_path)
    pid = restore_fs.create_restore_point(
        settings, kind="restore", unit_names=[], plan_fingerprint="fp",
        manifest_short="abcd", write_set={}, tables={"repos": []}, target={}, files={},
    )
    restore_fs.mark_restore_point(settings, pid, phase=restore_fs.PHASE_COMMITTED)
    with pytest.raises(SitePackInvalidError) as exc:
        await site_restore_rollback.rollback_site_restore(app, pid)
    assert exc.value.data["reason"] == "empty_write_set"
    await db.close()


@pytest.mark.asyncio
async def test_rollback_rejects_active_jobs_before_any_write(tmp_path):
    app, settings, db, _audit = await _make_app(tmp_path)
    await db.write(
        "INSERT INTO jobs (id, type, status, trigger, log_path, created_at) "
        "VALUES ('job-run', 'backup', 'running', 'manual', '/data/jobs/job-run.log', ?)",
        (_NOW,),
    )
    pid = restore_fs.create_restore_point(
        settings, kind="restore", unit_names=["默认仓库"], plan_fingerprint="fp",
        manifest_short="abcd", write_set={"repo_ids": ["default"]},
        tables={"repos": [{"id": "default"}]}, target={}, files={},
    )
    restore_fs.mark_restore_point(settings, pid, phase=restore_fs.PHASE_COMMITTED)
    with pytest.raises(JobConflictError) as exc:
        await site_restore_rollback.rollback_site_restore(app, pid)
    assert "active_jobs" in exc.value.data
    # 前置拒绝不得留新代
    assert len(restore_fs.list_restore_points(settings)) == 1
    await db.close()


@pytest.mark.asyncio
async def test_rollback_rejects_another_active_restore_run(tmp_path):
    app, settings, db, _audit = await _make_app(tmp_path)
    repo = RestoreRepo(db)
    run_id = await repo.create_run(kind="restore", plan_fingerprint="fp",
                                   write_set=WriteSet(repo_ids=("default",)))
    await repo.update_run_report(run_id, "{}", status="running")
    pid = restore_fs.create_restore_point(
        settings, kind="restore", unit_names=["默认仓库"], plan_fingerprint="fp",
        manifest_short="abcd", write_set={"repo_ids": ["default"]},
        tables={"repos": [{"id": "default"}]}, target={}, files={},
    )
    restore_fs.mark_restore_point(settings, pid, phase=restore_fs.PHASE_COMMITTED)
    with pytest.raises(JobConflictError) as exc:
        await site_restore_rollback.rollback_site_restore(app, pid)
    assert exc.value.data["run_id"] == run_id
    await db.close()


# ---------------------------------------------------------------- 3 全链路：成功后回滚


@pytest.mark.asyncio
async def test_full_chain_rollback_restores_db_files_and_leaves_new_generation(tmp_path):
    """成功后回滚：apply 写进包内容 OLD，rollback 恢复到 apply 前的 NEW 现场。"""
    app, settings, db, audit = await _make_app(tmp_path)
    _report, point_id = await _apply_chain(app, tmp_path)

    # apply 之后：恢复点存了旧行 NEW / 目标行 OLD / 旧文件 NEW。
    point = restore_fs.read_restore_point(settings, point_id)
    assert point["state"]["phase"] == restore_fs.PHASE_COMMITTED
    assert point["state"]["status"] == "available"
    assert point["db"]["tables"]["repos"][0]["name"] == "新仓库"   # apply 前现场
    assert point["db"]["target"]["repos"][0]["name"] == "旧仓库"   # 包内容
    assert point["state"]["unit_names"] and "unit-" not in json.dumps(point["state"]["unit_names"])
    # W6 修复背书：口令文件路径用真实 repo_id，不是不透明句柄
    assert "passfiles/default/password" in point["files"]
    assert point["files"]["passfiles/default/password"] == NEW_SECRET

    # apply 已把 DB 写成包内容 OLD；回滚前再把文件改成 THIRD，检验文件真恢复。
    applied_rows = await _rows(db, "SELECT name FROM repos WHERE id = 'default'")
    assert applied_rows[0]["name"] == "旧仓库"
    settings.passfile_path("default").write_bytes(THIRD_SECRET)
    Path(str(settings.rclone_config)).write_bytes(THIRD_CONF)

    result = await site_restore_rollback.rollback_site_restore(app, point_id)

    assert result.status == "success"
    assert result.untouched_ok
    assert result.point_id == point_id
    assert result.new_point_id and result.new_point_id != point_id
    assert result.unit_names == point["state"]["unit_names"]

    # ① DB 写集行恢复到 apply 之前（NEW）
    repos = await _rows(db, "SELECT name FROM repos WHERE id = 'default'")
    config = await _rows(db, "SELECT value FROM config WHERE key = 'timezone'")
    admin = await _rows(db, "SELECT password_hash FROM admin_account WHERE id = 1")
    assert repos[0]["name"] == "新仓库"
    assert config[0]["value"] == "UTC"
    assert admin[0]["password_hash"] == "$argon2id$NEW"
    # ② jobs 旧行必须回写（ADR 0004 D8），applied 已删、回滚恢复成 apply 前那条
    jobs = await _rows(db, "SELECT id FROM jobs ORDER BY id")
    assert [row["id"] for row in jobs] == ["job-new"]
    # ③ 旧文件字节还原（THIRD → NEW），不是删掉
    assert settings.passfile_path("default").read_bytes() == NEW_SECRET
    assert Path(str(settings.rclone_config)).read_bytes() == NEW_CONF
    # ④ 被用掉的一代转「已被使用」，新代可回滚
    old_state = restore_fs.read_restore_point(settings, point_id)["state"]
    assert old_state["status"] == "used"
    assert old_state["phase"] == restore_fs.PHASE_COMMITTED
    new_point = restore_fs.read_restore_point(settings, result.new_point_id)
    assert new_point["state"]["phase"] == restore_fs.PHASE_COMMITTED
    assert new_point["state"]["status"] == "available"
    # 新代的 target 必须是「回滚后 DB 状态」（旧行），否则启动期收敛会误判人工处置
    assert new_point["db"]["target"]["repos"][0]["name"] == "新仓库"
    # ⑤ 列表状态正确
    listed = {r["point_id"]: r["status_code"] for r in site_restore_rollback.list_points(settings)}
    assert listed[point_id] == "used"
    assert listed[result.new_point_id] == "available"
    # ⑥ site.rollback 审计：动作名独立，detail 零凭据
    assert audit.records and audit.records[0][0] == AUDIT_SITE_ROLLBACK
    detail_blob = json.dumps(audit.records[0][1], ensure_ascii=False)
    for secret in (OLD_SECRET, NEW_SECRET, THIRD_SECRET, PASSWORD):
        assert (secret.decode() if isinstance(secret, bytes) else secret) not in detail_blob
    assert "cred." not in detail_blob and "unit-" not in detail_blob
    # ⑦ 报告本身零泄漏
    report_blob = json.dumps(result.as_response(), ensure_ascii=False)
    assert PASSWORD not in report_blob
    assert OLD_SECRET.decode() not in report_blob
    await db.close()


@pytest.mark.asyncio
async def test_rollback_reads_legacy_plaintext_db_point(tmp_path):
    """S1-7 兼容：无 `db_enc` 的老点（明文 db.json）仍可回滚——只读兼容、不迁移。"""
    app, settings, db, _audit = await _make_app(tmp_path)
    _report, point_id = await _apply_chain(app, tmp_path)
    root = restore_fs.points_root(settings) / point_id

    point = restore_fs.read_restore_point(settings, point_id)
    assert point is not None
    # 手工降级成老形态：db.json 明文 + 去掉 S1-7 标记（files/ 仍是 S1-1 密文）
    (root / "db.json").write_bytes(
        json.dumps(
            {"tables": point["db"]["tables"], "target": point["db"]["target"]},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    )
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    state.pop("db_enc", None)
    state.pop("db_seal", None)
    (root / "state.json").write_text(json.dumps(state), encoding="utf-8")

    result = await site_restore_rollback.rollback_site_restore(app, point_id)

    assert result.status == "success"
    repos = await _rows(db, "SELECT name FROM repos WHERE id = 'default'")
    assert repos[0]["name"] == "新仓库"   # 回滚到 apply 前现场
    await db.close()


@pytest.mark.asyncio
async def test_rollback_keeps_exactly_three_generations(tmp_path):
    """连做 4 次恢复点后回滚，仍恰 3 代且最早被淘汰（R-028-07 / ADR 验收 5）。"""
    app, settings, db, _audit = await _make_app(tmp_path)
    _report, point_id = await _apply_chain(app, tmp_path)
    # 额外造两代 committed 点（模拟历史 apply）
    common = dict(kind="restore", unit_names=["默认仓库"], plan_fingerprint="fp",
                  manifest_short="abcd", write_set={"repo_ids": ["default"]},
                  tables={"repos": [{"id": "default", "name": "新仓库"}]}, target={}, files={})
    for suffix in ("d44444", "e55555"):
        pid = restore_fs.create_restore_point(
            settings, point_id=f"20261109T000000-{suffix}", **common)
        restore_fs.mark_restore_point(settings, pid, phase=restore_fs.PHASE_COMMITTED)
    assert len(restore_fs.list_restore_points(settings)) == 3

    result = await site_restore_rollback.rollback_site_restore(app, point_id)

    remaining = restore_fs.list_restore_points(settings)
    assert len(remaining) == settings.site_restore_keep_count == 3
    assert result.new_point_id in {r["point_id"] for r in remaining}
    # 回滚新留一代 → 必淘汰最老的一代
    assert result.evicted
    await db.close()


@pytest.mark.asyncio
async def test_w6_apply_snapshot_uses_real_repo_id_for_passfiles(tmp_path):
    """W6 修复护栏：恢复点口令文件键必须是真实 repo_id，不能是不透明 unit_id。"""
    app, settings, db, _audit = await _make_app(tmp_path)
    _report, point_id = await _apply_chain(app, tmp_path)
    point = restore_fs.read_restore_point(settings, point_id)
    keys = set(point["files"])
    assert "passfiles/default/password" in keys
    # 不透明句柄是 12 位 hex；不应出现任何 passfiles/<12hex>/password 键
    import re
    assert not [k for k in keys if re.fullmatch(r"passfiles/[0-9a-f]{12}/password", k)]
    assert point["files"]["passfiles/default/password"] == NEW_SECRET
    await db.close()
