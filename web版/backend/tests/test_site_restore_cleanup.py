"""M1 存储清理（核查报告 §9 批次 6）单测：§6.3 六条反向断言 + 生产接线证据。

守护口径（设计 v1.1 §3.1/§3.2/§6.3）：
1. ``manual`` 事故现场双豁免——不因代数被挤掉、也不因超期被删；
2. ``site_restore_runs`` 的 ``running`` / ``pending`` 行永不被保留期清理；
3. 「最新 N 代 **∪** 保留天数内」是**并集**，只超一个维度的点不动；两个都超才删且写墓碑；
4. ``marked`` 点非周期路径不删、周期内复核 state.json 后删且留审计、撤销后不删；
5. 墓碑落独立表——runs 被清 90 天后墓碑仍在（不落错表）；
6. 两个 ``retention.*_days <= 0`` 时零删除（fail-safe）。

真机接线证据：本文件用**真 Database / 真 RestoreRepo / 真 RetentionService.cleanup_once**
跑整条每日维护链，而不是只调被测私有函数——避免「仓储方法写对了但调度器没接上」
这类只有生产才暴露的断线（v2 核查的核心教训）。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.constants import (
    AUDIT_RESTORE_POINT_PURGE,
    AUDIT_RETENTION_CLEANUP,
    EVICT_REASON_AGE,
    EVICT_REASON_MARKED,
    RETENTION_SITE_RESTORE_KEEP_COUNT_KEY,
    RETENTION_SITE_RESTORE_POINTS_DAYS_KEY,
    RETENTION_SITE_RESTORE_RUNS_DAYS_KEY,
)
from app.db.database import Database
from app.db.repositories.audit_repo import AuditRepo
from app.db.repositories.config_repo import ConfigRepo
from app.db.repositories.job_repo import JobRepo
from app.db.repositories.restore_repo import RestoreRepo
from app.errors import NotFoundError, ValidationError
from app.routers import site_restore_v2
from app.schemas.api_schemas import SiteEvictRequest
from app.services import restore_fs, site_restore_cleanup, site_restore_rollback
from app.services.retention import RetentionService
from app.settings import Settings
from app.utils.time import utc_iso

NOW = datetime(2026, 11, 12, 12, 0, 0, tzinfo=UTC)
_OLD = utc_iso(NOW - timedelta(days=100))
_RECENT = utc_iso(NOW - timedelta(days=1))


def _settings(tmp_path) -> Settings:
    return Settings(
        data_dir=str(tmp_path / "data"),
        passfile_root=str(tmp_path / "repos"),
        rclone_config=str(tmp_path / "rclone.conf"),
        site_restore_keep_count=3,
    )


async def _env(tmp_path):
    """真 DB + 真仓储 + 真每日维护服务（只把文件系统落点隔离到 tmp_path）。"""
    settings = _settings(tmp_path)
    settings.jobs_dir.mkdir(parents=True, exist_ok=True)
    db = Database(tmp_path / "restic.db")
    await db.connect()
    config = ConfigRepo(db)
    audit = AuditRepo(db)
    repo = RestoreRepo(db)
    service = RetentionService(JobRepo(db), config, audit, settings, restore_repo=repo)
    return SimpleNamespace(
        settings=settings, db=db, config=config, audit=audit, repo=repo, service=service
    )


def _point(env, pid: str, *, age_days: int = 1, phase: str = restore_fs.PHASE_COMMITTED,
           marked: bool = False) -> str:
    """造一代恢复点并把 created_at / phase / 打标改到测试需要的值。

    ``point_id`` 字典序即代数序（与 ``list_restore_points`` 的倒序切片一致），
    故测试里 p04 → p01 恒为「新 → 旧」。
    """
    restore_fs.create_restore_point(
        env.settings, kind="restore", unit_names=["默认仓库"], plan_fingerprint="fp",
        manifest_short="ab12cd34", write_set={}, tables={}, target={}, files={},
        point_id=pid,
    )
    path = restore_fs.points_root(env.settings) / pid / "state.json"
    state = json.loads(path.read_text(encoding="utf-8"))
    state["created_at"] = utc_iso(NOW - timedelta(days=age_days))
    state["phase"] = phase
    if marked:
        state["evict_requested_at"] = utc_iso(NOW - timedelta(hours=1))
    restore_fs.atomic_write_json(path, state)
    return pid


def _exists(env, pid: str) -> bool:
    return (restore_fs.points_root(env.settings) / pid).is_dir()


async def _seed_run(env, run_id: str, *, status: str, created_at: str) -> None:
    await env.db.write(
        "INSERT INTO site_restore_runs (id, kind, status, plan_fingerprint, "
        "write_set_json, report_json, restore_point_id, error, started_at, "
        "finished_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (run_id, "restore", status, "fp", "{}", "{}", None, None, None, None, created_at),
    )


async def _evict(env, *, periodic: bool, points_days: int = 30) -> list[str]:
    return await site_restore_cleanup.evict_points(
        repo=env.repo, settings=env.settings, audit=env.audit,
        periodic=periodic, points_days=points_days, now=NOW,
    )


# ---------------------------------------------------------------- ① manual 双豁免

async def test_1_manual_survives_generation_and_age_eviction(tmp_path):
    """验收 ①：manual 是第 4 代且超期 100 天，非周期与周期都不删。"""
    env = await _env(tmp_path)
    _point(env, "p04", age_days=1)
    _point(env, "p03", age_days=2)
    _point(env, "p02", age_days=3)
    _point(env, "p01", age_days=100, phase=restore_fs.PHASE_MANUAL)

    assert restore_fs.evict_restore_points(env.settings) == []  # 非周期：代数淘汰
    assert restore_fs.evict_restore_points(
        env.settings, points_days=30, now=NOW, periodic=True
    ) == []  # 周期：代数 ∪ 时间
    assert _exists(env, "p01")
    assert await env.repo.list_point_evictions() == []
    await env.db.close()


# ---------------------------------------------------------------- ② 活跃作业行

async def test_2_active_runs_never_deleted(tmp_path):
    """验收 ②：走完整 ``cleanup_once``，超期活跃行不被 90 天清理抹掉。"""
    env = await _env(tmp_path)
    await _seed_run(env, "r-old-ok", status="success", created_at=_OLD)
    await _seed_run(env, "r-old-running", status="running", created_at=_OLD)
    await _seed_run(env, "r-old-pending", status="pending", created_at=_OLD)
    await _seed_run(env, "r-new-ok", status="success", created_at=_RECENT)

    await env.service.cleanup_once(now=NOW)

    ids = {row["id"] for row in await env.db.fetch_all("SELECT id FROM site_restore_runs")}
    assert "r-old-ok" not in ids
    assert {"r-old-running", "r-old-pending", "r-new-ok"} <= ids
    rows, total = await env.audit.query(action=AUDIT_RETENTION_CLEANUP)
    assert total >= 1
    assert any("site_restore_runs" in (row.target or "") for row in rows)
    await env.db.close()


# ---------------------------------------------------------------- ③ 并集保留 + 墓碑

async def test_3_aged_and_out_of_generation_is_evicted_with_tombstone(tmp_path):
    """验收 ③：两个维度都超才删，写墓碑 + 留一条 purge 审计，列表派生 evicted 行。"""
    env = await _env(tmp_path)
    _point(env, "p04", age_days=1)
    _point(env, "p03", age_days=2)
    _point(env, "p02", age_days=3)
    _point(env, "p01", age_days=100)

    assert await _evict(env, periodic=True) == ["p01"]
    assert not _exists(env, "p01")
    tombs = await env.repo.list_point_evictions()
    assert len(tombs) == 1
    assert tombs[0]["point_id"] == "p01"
    assert tombs[0]["reason"] == EVICT_REASON_AGE
    assert tombs[0]["phase_at_evict"] == restore_fs.PHASE_COMMITTED

    rows, total = await env.audit.query(action=AUDIT_RESTORE_POINT_PURGE)
    assert total == 1
    detail = rows[0].detail or ""
    assert '"count": 1' in detail and EVICT_REASON_AGE in detail and '"periodic": true' in detail
    # S3：审计 detail 不含目录路径 / 包原文 / 凭据字样
    assert "/data" not in detail and "password" not in detail

    listed = site_restore_rollback.list_points(env.settings, evictions=tombs)
    assert any(row["status_code"] == site_restore_rollback.POINT_EVICTED for row in listed)
    await env.db.close()


async def test_3b_union_keeps_point_that_only_exceeds_one_dimension(tmp_path):
    """并集语义：只超期（仍在最新 3 代内）或只超代数（仍在 30 天内）都不删。"""
    env = await _env(tmp_path)
    _point(env, "p04", age_days=100)
    _point(env, "p03", age_days=100)
    _point(env, "p02", age_days=100)
    assert await _evict(env, periodic=True) == []  # 全超期，但都在最新 3 代内
    assert all(_exists(env, pid) for pid in ("p04", "p03", "p02"))

    _point(env, "p01", age_days=1)  # 第 4 代，但仍在 30 天内
    assert await _evict(env, periodic=True) == []
    assert _exists(env, "p01")
    await env.db.close()


# ---------------------------------------------------------------- ④ marked

async def test_4_marked_only_deleted_in_daily_cycle_with_audit_and_undo(tmp_path):
    """验收 ④：非周期跳过 / 周期复核后删且留审计 / 撤销后不删。"""
    env = await _env(tmp_path)
    _point(env, "p04", age_days=1)
    _point(env, "p03", age_days=2)
    _point(env, "p02", age_days=3)
    _point(env, "p01", age_days=100, phase=restore_fs.PHASE_MANUAL, marked=True)

    assert restore_fs.evict_restore_points(env.settings) == []
    assert _exists(env, "p01")

    assert await _evict(env, periodic=True) == ["p01"]
    assert not _exists(env, "p01")
    tombs = await env.repo.list_point_evictions()
    assert tombs[0]["reason"] == EVICT_REASON_MARKED
    assert tombs[0]["phase_at_evict"] == restore_fs.PHASE_MANUAL
    rows, total = await env.audit.query(action=AUDIT_RESTORE_POINT_PURGE)
    assert total == 1 and EVICT_REASON_MARKED in (rows[0].detail or "")

    _point(env, "p00", age_days=100, phase=restore_fs.PHASE_MANUAL, marked=True)
    assert restore_fs.set_evict_request(env.settings, "p00", requested=False) is True
    assert await _evict(env, periodic=True) == []
    assert _exists(env, "p00")
    await env.db.close()


async def test_4b_recheck_refuses_marked_point_with_changed_phase(tmp_path):
    """复核 fail-closed：标记残留但 phase 已变 → 不删，也**不回落**成普通超期淘汰。"""
    env = await _env(tmp_path)
    _point(env, "p04", age_days=1)
    _point(env, "p03", age_days=2)
    _point(env, "p02", age_days=3)
    _point(env, "p01", age_days=100, phase=restore_fs.PHASE_MANUAL, marked=True)
    path = restore_fs.points_root(env.settings) / "p01" / "state.json"
    state = json.loads(path.read_text(encoding="utf-8"))
    state["phase"] = restore_fs.PHASE_COMMITTED  # 模拟标记残留 / 并发改动
    restore_fs.atomic_write_json(path, state)

    assert await _evict(env, periodic=True) == []
    assert _exists(env, "p01")
    assert await env.repo.list_point_evictions() == []
    await env.db.close()


# ---------------------------------------------------------------- ⑤ 墓碑独立表

async def test_5_tombstone_survives_run_purge(tmp_path):
    """验收 ⑤：同一次 ``cleanup_once`` 清掉 100 天前的 runs 行，墓碑仍在。"""
    env = await _env(tmp_path)
    _point(env, "p04", age_days=1)
    _point(env, "p03", age_days=2)
    _point(env, "p02", age_days=3)
    _point(env, "p01", age_days=100)
    await _seed_run(env, "r-old-ok", status="success", created_at=_OLD)

    await env.service.cleanup_once(now=NOW)

    assert not _exists(env, "p01")
    assert (await env.db.fetch_one("SELECT id FROM site_restore_runs WHERE id = 'r-old-ok'")) is None
    tombs = await env.repo.list_point_evictions()
    assert len(tombs) == 1 and tombs[0]["point_id"] == "p01"
    await env.db.close()


# ---------------------------------------------------------------- ⑥ <=0 fail-safe

async def test_6_days_disabled_means_zero_deletion(tmp_path):
    """验收 ⑥：两个新键都 <=0 → runs 与恢复点零删除、无 purge 审计。"""
    env = await _env(tmp_path)
    await env.config.set(RETENTION_SITE_RESTORE_RUNS_DAYS_KEY, "0")
    await env.config.set(RETENTION_SITE_RESTORE_POINTS_DAYS_KEY, "0")
    _point(env, "p04", age_days=1)
    _point(env, "p03", age_days=2)
    _point(env, "p02", age_days=3)
    _point(env, "p01", age_days=100, phase=restore_fs.PHASE_MANUAL, marked=True)
    await _seed_run(env, "r-old-ok", status="success", created_at=_OLD)

    await env.service.cleanup_once(now=NOW)

    assert all(_exists(env, pid) for pid in ("p04", "p03", "p02", "p01"))
    assert (await env.db.fetch_one("SELECT id FROM site_restore_runs WHERE id = 'r-old-ok'")) is not None
    assert await env.repo.list_point_evictions() == []
    _, total = await env.audit.query(action=AUDIT_RESTORE_POINT_PURGE)
    assert total == 0
    await env.db.close()


# ---------------------------------------------------------------- E82 端点（打标 / 撤销 / 反向）

async def test_endpoint_toggle_and_guards(tmp_path):
    """E82：只允许 manual 打标；不存在 → 404、非 manual → 422；撤销后不再 marked。"""
    env = await _env(tmp_path)
    _point(env, "p01", age_days=1, phase=restore_fs.PHASE_MANUAL)
    _point(env, "p02", age_days=1, phase=restore_fs.PHASE_COMMITTED)
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(settings=env.settings, db=env.db))
    )

    with pytest.raises(NotFoundError):
        await site_restore_v2.request_point_eviction(
            "missing", SiteEvictRequest(requested=True), request
        )
    with pytest.raises(ValidationError):
        await site_restore_v2.request_point_eviction(
            "p02", SiteEvictRequest(requested=True), request
        )

    marked = await site_restore_v2.request_point_eviction(
        "p01", SiteEvictRequest(requested=True), request
    )
    assert marked.status_code == site_restore_rollback.POINT_MARKED
    assert marked.evict_requested_at is not None
    assert marked.can_request_evict is True

    undone = await site_restore_v2.request_point_eviction(
        "p01", SiteEvictRequest(requested=False), request
    )
    assert undone.status_code == site_restore_rollback.POINT_UNAVAILABLE
    assert undone.evict_requested_at is None
    await env.db.close()


# ---------------------------------------------------------------- 批次 9 / R-028-18 代数可配


async def test_keep_count_resolution_falls_back_without_raising(tmp_path):
    """缺键 / 非整数 / 越界 / 空值一律回落部署缺省；0 是合法值（不按代数淘汰）。"""
    env = await _env(tmp_path)
    assert await site_restore_cleanup.resolve_keep_count(None, env.settings) == 3
    assert await site_restore_cleanup.resolve_keep_count(env.config, env.settings) == 3

    await env.config.set(RETENTION_SITE_RESTORE_KEEP_COUNT_KEY, "5")
    assert await site_restore_cleanup.resolve_keep_count(env.config, env.settings) == 5
    for bad in ("abc", "-1", "999", ""):
        await env.config.set(RETENTION_SITE_RESTORE_KEEP_COUNT_KEY, bad)
        assert await site_restore_cleanup.resolve_keep_count(env.config, env.settings) == 3
    await env.config.set(RETENTION_SITE_RESTORE_KEEP_COUNT_KEY, "0")
    assert await site_restore_cleanup.resolve_keep_count(env.config, env.settings) == 0
    await env.db.close()


async def test_keep_count_config_drives_daily_and_apply_eviction(tmp_path):
    """验收：代数改配后第 N+1 代淘汰；每日周期与 apply/回滚非周期两条路径都接上配置。"""
    env = await _env(tmp_path)
    for pid in ("p01", "p02", "p03", "p04"):
        _point(env, pid, age_days=100)
    await env.config.set(RETENTION_SITE_RESTORE_KEEP_COUNT_KEY, "2")

    # ① 生产接线：真 RetentionService.cleanup_once（周期路径）读配置键
    await env.service.cleanup_once(now=NOW)
    assert not _exists(env, "p01") and not _exists(env, "p02")
    assert _exists(env, "p03") and _exists(env, "p04")

    # ② apply / 回滚用的非周期路径同样读配置键
    _point(env, "p05", age_days=100)
    removed = await site_restore_cleanup.evict_points(
        repo=env.repo, settings=env.settings, audit=env.audit, config=env.config,
        periodic=False, now=NOW,
    )
    assert removed == ["p03"]
    assert _exists(env, "p04") and _exists(env, "p05")
    await env.db.close()
