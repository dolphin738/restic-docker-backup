"""M0 统一清理框架（核查报告 §9 批次 7 / 设计 v1.3 §4、§6.5）单测。

守护口径：
1. 9 项清单唯一、``dump`` 不进每日默认集合（否则一天被清两次）；
2. **逐项异常隔离**——单项抛错不影响其余项，汇总审计仍只记一条；
3. ``run_item()`` 单项、``names=`` 过滤、重名拒绝；
4. ``RetentionService.cleanup_once`` 与注册表共用同一批 ``*_scope`` 方法（无第二份清理逻辑）；
5. ``<=0`` fail-safe、sessions 清过期、dump 单项清过期产物；
6. **生产接线**：``make_app`` 跑真实 lifespan 后断言 ``app.state.maintenance`` 与
   ``scheduler._maintenance`` 是同一个对象——针对「单测走注入路径、生产断线抓不到」
   的既有教训（v2 核查 §8）。
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.auth.session import SessionService
from app.constants import (
    AUDIT_MAINTENANCE_CLEANUP,
    DUMP_RETENTION_DAYS_KEY,
    RETENTION_JOBS_DAYS_KEY,
    RETENTION_SITE_RESTORE_POINTS_DAYS_KEY,
    RETENTION_SITE_RESTORE_RUNS_DAYS_KEY,
)
from app.db.database import Database
from app.db.repositories.audit_repo import AuditRepo
from app.db.repositories.config_repo import ConfigRepo
from app.db.repositories.job_repo import JobRepo
from app.db.repositories.restore_repo import RestoreRepo
from app.services import restore_fs
from app.services.maintenance import (
    CleanupItem,
    ItemReport,
    MaintenanceService,
    build_items,
)
from app.services.retention import RetentionService
from app.settings import Settings
from app.utils.time import utc_iso

NOW = datetime(2026, 11, 12, 12, 0, 0, tzinfo=UTC)
_OLD = utc_iso(NOW - timedelta(days=100))
_NEVER = "2099-01-01T00:00:00Z"

_EXPECTED_ITEMS = (
    "jobs", "audit", "audit_archives", "archives", "staged",
    "restore_points", "site_restore_runs", "sessions", "dump",
)


class _Audit:
    def __init__(self):
        self.records: list[tuple[str, dict, str]] = []

    async def record(self, action, *, target=None, detail=None, result="ok"):
        self.records.append((action, dict(detail or {}), result))
        return len(self.records)


async def _env(tmp_path, monkeypatch):
    """真 DB + 真仓储 + 真 SessionService，文件面隔离到 tmp_path。"""
    settings = Settings(
        data_dir=str(tmp_path / "data"),
        passfile_root=str(tmp_path / "repos"),
        rclone_config=str(tmp_path / "rclone.conf"),
        site_restore_keep_count=3,
    )
    settings.jobs_dir.mkdir(parents=True, exist_ok=True)
    settings.dump_dir.mkdir(parents=True, exist_ok=True)
    db = Database(tmp_path / "m0.db")
    await db.connect()
    config = ConfigRepo(db)
    audit = AuditRepo(db)
    retention = RetentionService(
        JobRepo(db), config, audit, settings, restore_repo=RestoreRepo(db)
    )
    sessions = SessionService(db, settings)
    monkeypatch.setattr(restore_fs, "staging_root", lambda _s: tmp_path / "stage")
    monkeypatch.setattr(restore_fs, "restore_root", lambda _s: tmp_path / "restore")
    monkeypatch.setattr(restore_fs, "points_root", lambda _s: tmp_path / "restore" / "points")
    service = MaintenanceService(
        audit=audit,
        items=build_items(
            retention=retention, settings=settings, sessions=sessions,
            config=config, audit=audit,
        ),
    )
    return SimpleNamespace(
        settings=settings, db=db, config=config, audit=audit,
        retention=retention, sessions=sessions, service=service,
    )


def _item(name: str, handler, *, in_daily_run: bool = True) -> CleanupItem:
    return CleanupItem(name, "db", None, 0, None, handler, in_daily_run=in_daily_run)


async def _ok(now: datetime, dry_run: bool = False) -> ItemReport:
    del now, dry_run
    return ItemReport(deleted=1)


async def _boom(now: datetime, dry_run: bool = False) -> ItemReport:
    del now, dry_run
    raise RuntimeError("cleanup boom")


# ---------------------------------------------------------------- ① 清单


async def test_registry_has_nine_unique_items(tmp_path, monkeypatch):
    env = await _env(tmp_path, monkeypatch)
    items = env.service.items()
    names = tuple(item.name for item in items)
    assert names == _EXPECTED_ITEMS
    assert len(set(names)) == 9
    dump = next(item for item in items if item.name == "dump")
    assert dump.in_daily_run is False       # 由 maintenance-dump-cleanup 独立触发
    assert all(item.in_daily_run for item in items if item.name != "dump")
    await env.db.close()


def test_register_rejects_duplicate_name():
    service = MaintenanceService(items=[_item("a", _ok)])
    with pytest.raises(ValueError, match="重名"):
        service.register(_item("a", _ok))


# ---------------------------------------------------------------- ② 异常隔离 + 汇总审计


async def test_run_isolates_item_failure_and_writes_one_summary():
    audit = _Audit()
    service = MaintenanceService(
        audit=audit,
        items=[_item("a", _ok), _item("b", _boom), _item("c", _ok)],
    )

    report = await service.run(now=NOW)

    assert [result.name for result in report.items] == ["a", "b", "c"]
    assert report.failures == ["b"]
    assert report.deleted == 2 and report.freed_bytes == 0
    assert report.items[1].report.skipped_reason == "error"
    assert [row[0] for row in audit.records] == [AUDIT_MAINTENANCE_CLEANUP]
    action, detail, result = audit.records[0]
    assert action == AUDIT_MAINTENANCE_CLEANUP
    assert detail["items"] == 3 and detail["deleted"] == 2 and detail["failures"] == 1
    assert detail["names"] == ["a", "b", "c"]
    assert result == "failed"
    # S3：汇总 detail 不含路径 / 凭据 / 包原文
    text = str(detail)
    assert "/data" not in text and "password" not in text and "pack" not in text


async def test_summary_audit_failure_does_not_break_cleanup():
    class _BrokenAudit:
        async def record(self, *args, **kwargs):
            raise RuntimeError("audit down")

    service = MaintenanceService(audit=_BrokenAudit(), items=[_item("a", _ok)])
    report = await service.run(now=NOW)
    assert report.failures == [] and report.deleted == 1


async def test_run_skips_separately_scheduled_items_and_honours_names():
    audit = _Audit()
    service = MaintenanceService(
        audit=audit,
        items=[_item("a", _ok), _item("dump", _ok, in_daily_run=False)],
    )

    daily = await service.run(now=NOW)
    assert [result.name for result in daily.items] == ["a"]
    single = await service.run(now=NOW, names=["dump"])
    assert [result.name for result in single.items] == ["dump"]
    assert len(audit.records) == 2


async def test_run_item_does_not_write_summary_audit():
    audit = _Audit()
    service = MaintenanceService(audit=audit, items=[_item("a", _ok)])
    result = await service.run_item("a", now=NOW)
    assert result.deleted == 1 and audit.records == []
    with pytest.raises(KeyError, match="未知维护项"):
        await service.run_item("missing", now=NOW)


# ---------------------------------------------------------------- ③ 同源 scope（无第二份逻辑）


async def test_cleanup_once_and_registry_share_the_same_scope(tmp_path, monkeypatch):
    env = await _env(tmp_path, monkeypatch)
    calls: list[str] = []
    original = env.retention.cleanup_jobs_scope

    async def recording(moment: datetime, *, dry_run: bool = False):
        calls.append("scope")
        return await original(moment, dry_run=dry_run)

    env.retention.cleanup_jobs_scope = recording  # noqa: SLF001 - 实例级替身
    await env.retention.cleanup_once(now=NOW)
    await env.service.run(now=NOW, names=["jobs"])
    assert calls == ["scope", "scope"]
    await env.db.close()


# ---------------------------------------------------------------- ④ fail-safe / 单项真行为


async def test_disabled_retention_keys_mean_zero_deletion(tmp_path, monkeypatch):
    env = await _env(tmp_path, monkeypatch)
    for key in (
        RETENTION_JOBS_DAYS_KEY,
        RETENTION_SITE_RESTORE_RUNS_DAYS_KEY,
        RETENTION_SITE_RESTORE_POINTS_DAYS_KEY,
    ):
        await env.config.set(key, "0")

    jobs = JobRepo(env.db)
    await jobs.create(
        job_id="job-old", job_type="backup", trigger="scheduled",
        log_path=str(env.settings.jobs_dir / "job-old.log"), status="success",
    )
    await env.db.write(
        "UPDATE jobs SET created_at = ? WHERE id = ?", (_OLD, "job-old")
    )

    report = await env.service.run(now=NOW)
    assert report.failures == []
    assert report.deleted == 0
    assert (await jobs.get("job-old")) is not None
    rows, total = await env.audit.query(action=AUDIT_MAINTENANCE_CLEANUP)
    assert total == 1 and "names" in (rows[0].detail or "")
    await env.db.close()


async def test_sessions_item_purges_only_expired_rows(tmp_path, monkeypatch):
    env = await _env(tmp_path, monkeypatch)
    for token, expires in (("old", _OLD), ("fresh", _NEVER)):
        await env.db.write(
            "INSERT INTO sessions (token_hash, last_seen_at, expires_at, created_at) "
            "VALUES (?, ?, ?, ?)",
            (token, _OLD, expires, _OLD),
        )

    result = await env.service.run_item("sessions", now=NOW)

    assert result.deleted == 1
    rows = await env.db.fetch_all("SELECT token_hash FROM sessions")
    assert {str(row["token_hash"]) for row in rows} == {"fresh"}
    await env.db.close()


async def test_dump_item_disabled_and_real_purge(tmp_path, monkeypatch):
    env = await _env(tmp_path, monkeypatch)
    old = env.settings.dump_dir / "old.dump"
    fresh = env.settings.dump_dir / "fresh.dump"
    old.write_bytes(b"x" * 32)
    fresh.write_bytes(b"y" * 16)
    stale_epoch = (NOW - timedelta(days=30)).timestamp()
    recent_epoch = (NOW - timedelta(hours=1)).timestamp()
    os.utime(old, (stale_epoch, stale_epoch))
    os.utime(fresh, (recent_epoch, recent_epoch))

    await env.config.set(DUMP_RETENTION_DAYS_KEY, "0")
    disabled = await env.service.run_item("dump", now=NOW)
    assert disabled.skipped_reason == "disabled" and disabled.deleted == 0
    assert old.exists() and fresh.exists()

    await env.config.set(DUMP_RETENTION_DAYS_KEY, "7")
    purged = await env.service.run_item("dump", now=NOW)
    assert purged.deleted == 1 and purged.freed_bytes == 32
    assert not old.exists() and fresh.exists()
    await env.db.close()


# ---------------------------------------------------------------- ⑤ 生产接线（关键）


async def test_production_lifespan_wires_maintenance_into_scheduler(make_app):
    """真 lifespan：app.state.maintenance 存在且与 scheduler._maintenance 同一对象。

    这条断言专门防「注册表写对了但 main.py 没接上、测试全绿线上没生效」。
    """
    ns = await make_app()
    app = ns.app
    assert hasattr(app.state, "maintenance")
    assert app.state.scheduler._maintenance is app.state.maintenance  # noqa: SLF001
    names = tuple(item.name for item in app.state.maintenance.items())
    assert names == _EXPECTED_ITEMS
    assert app.state.maintenance._audit is app.state.audit  # noqa: SLF001
