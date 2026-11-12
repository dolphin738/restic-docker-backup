"""M3 存储与清理端点 E83/E84 集成断言（设计 v1.4 §6.6）。

反向断言为主：
1. dry-run **零删除、零写、零审计**（含审计归档落盘与恢复点墓碑）；
2. dry-run 候选数与非预览真删数一致（证明共用筛选，无第二份判定）；
3. ``<=0`` 不启用时预览与真删都是 0；
4. 未知项 404 / 未登录 401 / 跨站 403；
5. 单项真删走 ``run(names=...)`` 留一条 ``maintenance.cleanup`` 汇总审计。
"""

from __future__ import annotations

import json
import os
from datetime import timedelta

import pytest
from conftest import ORIGIN, finish_bootstrap

from app.constants import (
    AUDIT_MAINTENANCE_CLEANUP,
    DUMP_RETENTION_DAYS_KEY,
    RETENTION_SITE_RESTORE_POINTS_DAYS_KEY,
)
from app.services import restore_fs
from app.utils.time import now_utc, utc_iso

_EXPECTED_ITEMS = {
    "jobs", "audit", "audit_archives", "archives", "staged",
    "restore_points", "site_restore_runs", "sessions", "dump",
}


async def _login(make_app):
    ns = await make_app()
    await finish_bootstrap(ns)
    return ns


async def _scalar(ns, sql: str, params: tuple = ()) -> int:
    row = await ns.app.state.db.fetch_one(sql, params)
    return int(row["total"]) if row else 0


async def _post_cleanup(ns, name: str, dry_run: bool, *, headers=None):
    return await ns.client.post(
        "/api/maintenance/cleanup",
        json={"name": name, "dry_run": dry_run},
        headers=headers or ORIGIN,
    )


@pytest.mark.asyncio
async def test_endpoints_require_session(app_client):
    """S4：只读端点与写端点都不得免鉴权。"""
    ns = app_client
    assert (await ns.client.get("/api/maintenance/items")).status_code == 401
    resp = await _post_cleanup(ns, "sessions", True)
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_items_snapshot_has_nine_items_and_counts(make_app):
    ns = await _login(make_app)
    resp = await ns.client.get("/api/maintenance/items")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert {item["name"] for item in data["items"]} == _EXPECTED_ITEMS
    assert all({"retention_days", "usage_rows", "usage_bytes"} <= set(item) for item in data["items"])
    assert set(data["restore_points_summary"]) == {
        "total", "manual", "marked", "evicted", "keep_count", "keep_count_max",
    }
    assert data["restore_points_summary"]["keep_count"] > 0
    assert data["restore_points_summary"]["keep_count_max"] >= data["restore_points_summary"]["keep_count"]
    assert data["server_time"]


@pytest.mark.asyncio
async def test_dry_run_sessions_zero_write_and_matches_real_delete(make_app):
    ns = await _login(make_app)
    db = ns.app.state.db
    old = utc_iso(now_utc() - timedelta(days=2))
    future = utc_iso(now_utc() + timedelta(days=2))
    for index in range(2):
        await db.write(
            "INSERT INTO sessions (token_hash, last_seen_at, expires_at, created_at) VALUES (?,?,?,?)",
            (f"dry-run-{index}", old, old, old),
        )
    await db.write(
        "INSERT INTO sessions (token_hash, last_seen_at, expires_at, created_at) VALUES (?,?,?,?)",
        ("dry-run-live", old, future, old),
    )
    sessions_before = await _scalar(ns, "SELECT COUNT(*) AS total FROM sessions")
    summary_before = await _scalar(
        ns, "SELECT COUNT(*) AS total FROM audit_logs WHERE action = ?", (AUDIT_MAINTENANCE_CLEANUP,)
    )
    all_audit_before = await _scalar(ns, "SELECT COUNT(*) AS total FROM audit_logs")

    preview = await _post_cleanup(ns, "sessions", True)
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["dry_run"] is True
    assert body["estimated_deleted"] == 2
    assert body["deleted"] == 0
    # 零删除 / 零审计 / 零写
    assert await _scalar(ns, "SELECT COUNT(*) AS total FROM sessions") == sessions_before
    assert await _scalar(ns, "SELECT COUNT(*) AS total FROM audit_logs") == all_audit_before

    real = await _post_cleanup(ns, "sessions", False)
    assert real.status_code == 200, real.text
    assert real.json()["deleted"] == 2
    assert await _scalar(ns, "SELECT COUNT(*) AS total FROM sessions") == sessions_before - 2
    assert await _scalar(
        ns, "SELECT COUNT(*) AS total FROM audit_logs WHERE action = ?", (AUDIT_MAINTENANCE_CLEANUP,)
    ) == summary_before + 1


@pytest.mark.asyncio
async def test_dry_run_dump_keeps_file_then_real_delete_removes_it(make_app):
    ns = await _login(make_app)
    dump_dir = ns.app.state.settings.dump_dir
    dump_dir.mkdir(parents=True, exist_ok=True)
    old_file = dump_dir / "m3-old.dump"
    old_file.write_bytes(b"x" * 128)
    old_epoch = (now_utc() - timedelta(days=30)).timestamp()
    os.utime(old_file, (old_epoch, old_epoch))

    preview = await _post_cleanup(ns, "dump", True)
    assert preview.status_code == 200, preview.text
    assert preview.json()["estimated_deleted"] >= 1
    assert preview.json()["deleted"] == 0
    assert old_file.exists()  # 预览绝不删文件

    real = await _post_cleanup(ns, "dump", False)
    assert real.status_code == 200, real.text
    assert real.json()["deleted"] >= 1
    assert not old_file.exists()


@pytest.mark.asyncio
async def test_disabled_retention_means_zero_preview_and_zero_delete(make_app):
    ns = await _login(make_app)
    await ns.app.state.config_repo.set(DUMP_RETENTION_DAYS_KEY, "0")
    items = (await ns.client.get("/api/maintenance/items")).json()["items"]
    assert next(i for i in items if i["name"] == "dump")["retention_days"] == 0

    preview = await _post_cleanup(ns, "dump", True)
    assert preview.json()["estimated_deleted"] == 0
    real = await _post_cleanup(ns, "dump", False)
    assert real.json()["deleted"] == 0
    assert real.json()["skipped_reason"] == "disabled"


@pytest.mark.asyncio
async def test_dry_run_all_nine_items_zero_write(make_app):
    """§6.6 验收 1：dry_run=true 对 9 项零删除、零写、零审计（C5 补测）。

    逐项预览前后比对全库审计行数、墓碑行数、审计归档文件集合与 dump 文件集合，
    并对每项断言 deleted == 0；不依赖单项内部实现，机械守住「预览不产生写面」。
    """
    ns = await _login(make_app)
    db = ns.app.state.db
    old = "2000-01-01T00:00:00Z"
    await db.write(
        "INSERT INTO jobs (id, type, status, trigger, created_at, log_path) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        ("m3-old-job", "backup", "success", "manual", old, ""),
    )
    await db.write(
        "INSERT INTO audit_logs (ts, action, target, detail, result, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (old, "m3.old.audit", "maintenance", "{}", "ok", old),
    )
    await db.write(
        "INSERT INTO sessions (token_hash, last_seen_at, expires_at, created_at) "
        "VALUES (?, ?, ?, ?)",
        ("m3-old-session", old, old, old),
    )
    dump_dir = ns.app.state.settings.dump_dir
    dump_dir.mkdir(parents=True, exist_ok=True)
    stale_dump = dump_dir / "m3-stale.dump"
    stale_dump.write_bytes(b"x" * 64)
    old_epoch = (now_utc() - timedelta(days=30)).timestamp()
    os.utime(stale_dump, (old_epoch, old_epoch))

    archive_dir = ns.app.state.settings.audit_archive_dir
    archives_before = set(archive_dir.glob("*.jsonl.gz")) if archive_dir.is_dir() else set()
    dumps_before = {p.name for p in dump_dir.glob("*") if p.is_file()}
    audit_before = await _scalar(ns, "SELECT COUNT(*) AS total FROM audit_logs")
    tombs_before = await _scalar(
        ns, "SELECT COUNT(*) AS total FROM site_restore_point_evictions"
    )
    summary_before = await _scalar(
        ns, "SELECT COUNT(*) AS total FROM audit_logs WHERE action = ?", (AUDIT_MAINTENANCE_CLEANUP,)
    )

    for name in sorted(_EXPECTED_ITEMS):
        resp = await _post_cleanup(ns, name, True)
        assert resp.status_code == 200, (name, resp.text)
        assert resp.json()["deleted"] == 0, name
        assert await _scalar(ns, "SELECT COUNT(*) AS total FROM audit_logs") == audit_before, name
        assert await _scalar(
            ns, "SELECT COUNT(*) AS total FROM audit_logs WHERE action = ?", (AUDIT_MAINTENANCE_CLEANUP,)
        ) == summary_before, name
        assert await _scalar(
            ns, "SELECT COUNT(*) AS total FROM site_restore_point_evictions"
        ) == tombs_before, name
        archives_now = set(archive_dir.glob("*.jsonl.gz")) if archive_dir.is_dir() else set()
        assert archives_now == archives_before, name
        dumps_now = {p.name for p in dump_dir.glob("*") if p.is_file()}
        assert dumps_now == dumps_before, name


@pytest.mark.asyncio
async def test_audit_preview_candidates_come_from_single_source(make_app):
    """§4.5.2 / §6.6 验收 2：预览候选数与真删数同切片一致，无第二份判定（C5 补测）。"""
    ns = await _login(make_app)
    db = ns.app.state.db
    old = "2000-01-01T00:00:00Z"
    for index in range(3):
        await db.write(
            "INSERT INTO audit_logs (ts, action, target, detail, result, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (old, f"m3.old.{index}", "maintenance", "{}", "ok", old),
        )
    preview = await _post_cleanup(ns, "audit", True)
    assert preview.status_code == 200, preview.text
    estimated = preview.json()["estimated_deleted"]
    assert estimated >= 3
    assert preview.json()["deleted"] == 0
    real = await _post_cleanup(ns, "audit", False)
    assert real.status_code == 200, real.text
    assert real.json()["deleted"] == estimated


@pytest.mark.asyncio
async def test_unknown_name_404_cross_site_403_and_audit_preview_is_readonly(make_app):
    ns = await _login(make_app)
    unknown = await _post_cleanup(ns, "not-a-real-item", True)
    assert unknown.status_code == 404

    cross_site = await _post_cleanup(
        ns, "sessions", False, headers={"Origin": "http://evil.example"}
    )
    assert cross_site.status_code == 403
    assert cross_site.json()["code"] == "CSRF_ORIGIN"

    before = await _scalar(ns, "SELECT COUNT(*) AS total FROM audit_logs")
    preview = await _post_cleanup(ns, "audit", True)
    assert preview.status_code == 200, preview.text
    assert await _scalar(ns, "SELECT COUNT(*) AS total FROM audit_logs") == before


def _write_point(root, point_id: str, *, phase: str, created_at: str) -> None:
    point = root / point_id
    point.mkdir(parents=True, exist_ok=True)
    (point / "state.json").write_text(
        json.dumps(
            {
                "phase": phase,
                "status": "available",
                "created_at": created_at,
                "unit_names": [],
                "manifest_short": "",
                "kind": "apply",
            }
        ),
        encoding="utf-8",
    )


@pytest.mark.asyncio
async def test_dry_run_restore_points_keeps_manual_and_writes_no_tombstone(make_app):
    """预览不删目录、不写墓碑；manual 双豁免在预览与真删下都生效。"""
    ns = await _login(make_app)
    await ns.app.state.config_repo.set(RETENTION_SITE_RESTORE_POINTS_DAYS_KEY, "1")
    root = restore_fs.points_root(ns.app.state.settings)
    root.mkdir(parents=True, exist_ok=True)
    fresh = "2026-11-12T00:00:00Z"
    old = "2000-01-01T00:00:00Z"
    for suffix in ("a", "b", "c"):
        _write_point(root, f"2026111200000{suffix}-new", phase="committed", created_at=fresh)
    old_point = "20000101000000-old"
    manual_point = "20000101000001-manual"
    _write_point(root, old_point, phase="committed", created_at=old)
    _write_point(root, manual_point, phase="manual", created_at=old)

    preview = await _post_cleanup(ns, "restore_points", True)
    assert preview.status_code == 200, preview.text
    assert preview.json()["estimated_deleted"] == 1
    assert (root / old_point).is_dir()
    assert (root / manual_point).is_dir()
    assert await _scalar(
        ns, "SELECT COUNT(*) AS total FROM site_restore_point_evictions"
    ) == 0

    real = await _post_cleanup(ns, "restore_points", False)
    assert real.status_code == 200, real.text
    assert real.json()["deleted"] == 1
    assert not (root / old_point).exists()
    assert (root / manual_point).is_dir()  # manual 双豁免
    assert await _scalar(
        ns, "SELECT COUNT(*) AS total FROM site_restore_point_evictions"
    ) == 1


@pytest.mark.asyncio
async def test_audit_preview_does_not_create_archive_file(make_app):
    """审计预览不能产生 .jsonl.gz 归档落盘（dry-run 的全部写面为零）。"""
    ns = await _login(make_app)
    db = ns.app.state.db
    old = "2000-01-01T00:00:00Z"
    await db.write(
        "INSERT INTO audit_logs (ts, action, target, detail, result, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (old, "m3.old.audit", "maintenance", "{}", "ok", old),
    )
    archive_dir = ns.app.state.settings.audit_archive_dir
    before = set(archive_dir.glob("*.jsonl.gz")) if archive_dir.is_dir() else set()

    preview = await _post_cleanup(ns, "audit", True)
    assert preview.status_code == 200, preview.text
    assert preview.json()["estimated_deleted"] >= 1
    assert preview.json()["deleted"] == 0
    after = set(archive_dir.glob("*.jsonl.gz")) if archive_dir.is_dir() else set()
    assert after == before
    assert await _scalar(
        ns, "SELECT COUNT(*) AS total FROM audit_logs WHERE action = ?", ("m3.old.audit",)
    ) == 1
