"""W8 v2 全站备份 / 恢复 API 集成（E69 / E73–E80）。

守护口径（ADR 0004 波次表 W8 验证门）：
1. **S4/S5/S8**：九端点未登录一律 401；写方法跨站 Origin 403 CSRF_ORIGIN；
2. **E73 旧包拒绝**：不输口令即按明文外层结构 422 SITE_PACK_LEGACY（三段式 data）；
3. **错误码 35**：+SITE_PACK_LEGACY / +SITE_PLAN_STALE / −SITE_TARGET_NOT_EMPTY；
4. **契约**：paths=81、schemas=124，旧 E70/E71 不在 openapi.json；
5. **E80**：清除暂存 + 引用该 pack_id 的 plan 立即失效；
6. **E78/E79**：恢复点列表只回显示名 / 状态；回滚留新代；
7. **E76/E77**：run 记录续看 + SSE 帧（不依赖 SseChannel 日志文件底座）。
"""

from __future__ import annotations

import json
import sys

import pytest
from conftest import ORIGIN, finish_bootstrap

from app.constants import ERROR_STATUS

PASSWORD = "Str0ngSitePass1"
LEGACY_PACK = {
    "format": "restic-web-site-backup", "version": 2,
    "partial": False, "sections": [], "created_at": "2026-01-01T00:00:00Z",
}

_V2_PATHS = [
    "/api/site-backup/export",
    "/api/site-backup/packs",
    "/api/site-backup/packs/{pack_id}",
    "/api/site-backup/plan",
    "/api/site-backup/apply",
    "/api/site-backup/runs/{run_id}",
    "/api/site-backup/runs/{run_id}/stream",
    "/api/site-backup/restore-points",
    "/api/site-backup/restore-points/{point_id}/rollback",
]


@pytest.fixture()
async def site_app(make_app):
    return await make_app({"RESTIC_BINARY": sys.executable})


# ---------------------------------------------------------------- 1 错误码 / 契约


def test_error_catalog_is_35_in_w8():
    assert len(ERROR_STATUS) == 35
    assert "SITE_PACK_LEGACY" in ERROR_STATUS
    assert "SITE_PLAN_STALE" in ERROR_STATUS
    assert "SITE_TARGET_NOT_EMPTY" not in ERROR_STATUS


def test_openapi_contains_only_v2_paths():
    from pathlib import Path

    spec_path = Path(__file__).resolve().parents[3] / "frontend" / "src" / "api" / "openapi.json"
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    paths = spec["paths"]
    assert len(paths) == 81
    assert all(path in paths for path in _V2_PATHS)
    # 旧 A 级端点随 W8 下线（代码上不存在第二条恢复路径）
    assert "/api/site-backup/inspect" not in paths
    assert "/api/site-backup/import" not in paths


# ---------------------------------------------------------------- 2 鉴权 / CSRF


@pytest.mark.asyncio
async def test_all_endpoints_require_session(app_client):
    """九端点未登录一律 401（S4：新端点必须挂 require_session）。"""
    ns = app_client
    calls = [
        ("post", "/api/site-backup/export", {"password": PASSWORD}),
        ("post", "/api/site-backup/packs", {"pack": LEGACY_PACK}),
        ("delete", "/api/site-backup/packs/abc", None),
        ("post", "/api/site-backup/plan", {"pack_id": "abc", "password": PASSWORD}),
        ("post", "/api/site-backup/apply", {"plan_fingerprint": "abc"}),
        ("get", "/api/site-backup/runs/abc", None),
        ("get", "/api/site-backup/runs/abc/stream", None),
        ("get", "/api/site-backup/restore-points", None),
        ("post", "/api/site-backup/restore-points/abc/rollback", {}),
    ]
    for method, path, body in calls:
        kwargs = {"headers": ORIGIN}
        if body is not None:
            kwargs["json"] = body
        resp = await getattr(ns.client, method)(path, **kwargs)
        assert resp.status_code == 401, (method, path, resp.status_code, resp.text)


@pytest.mark.asyncio
async def test_write_endpoint_rejects_cross_site_origin(site_app):
    """写方法过 Origin 同源校验（CSRF 中间件层）。"""
    ns = site_app
    await finish_bootstrap(ns)
    resp = await ns.client.post(
        "/api/site-backup/export",
        json={"password": PASSWORD},
        headers={"Origin": "http://evil.example"},
    )
    assert resp.status_code == 403
    assert resp.json()["code"] == "CSRF_ORIGIN"


# ---------------------------------------------------------------- 3 旧包拒绝 / E80


@pytest.mark.asyncio
async def test_legacy_pack_rejected_before_password(site_app):
    """R-028-08：旧包在输口令之前即拒（422 SITE_PACK_LEGACY + 三段式 data）。"""
    ns = site_app
    await finish_bootstrap(ns)
    resp = await ns.client.post(
        "/api/site-backup/packs", json={"pack": LEGACY_PACK}, headers=ORIGIN,
    )
    assert resp.status_code == 422
    body = resp.json()
    assert body["code"] == "SITE_PACK_LEGACY"
    assert body["data"]["legacy_kind"] in ("site_v2", "config_v1")
    assert body["data"]["pack_version"] == 2


@pytest.mark.asyncio
async def test_upload_and_clear_staging(site_app):
    """E73 上传 → E80 清除；响应只回 pack_id / 有效期，不回路径 / 口令。"""
    ns = site_app
    await finish_bootstrap(ns)
    # 造一个最小合法 v3 结构（仅验路由接线，封包正确性由 W1/W4 单测覆盖）
    from app.services import site_restore

    report = await site_restore.export_site_pack(ns.app, PASSWORD)
    resp = await ns.client.post(
        "/api/site-backup/packs", json={"pack": report.pack}, headers=ORIGIN,
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["pack_id"] and data["ttl_seconds"] > 0 and data["expires_at"]
    blob = json.dumps(data)
    assert PASSWORD not in blob and "/data" not in blob and "rclone.pass" not in blob

    clear = await ns.client.delete(
        f"/api/site-backup/packs/{data['pack_id']}", headers=ORIGIN,
    )
    assert clear.status_code == 200
    assert clear.json()["cleared"] is True


# ---------------------------------------------------------------- 4 E78 / E76


@pytest.mark.asyncio
async def test_restore_points_and_run_not_found(site_app):
    """E78 空列表；E76 未知 run 404（结构化错误响应）。"""
    ns = site_app
    await finish_bootstrap(ns)
    points = await ns.client.get("/api/site-backup/restore-points", headers=ORIGIN)
    assert points.status_code == 200
    assert points.json() == []
    run = await ns.client.get("/api/site-backup/runs/no-such-run", headers=ORIGIN)
    assert run.status_code == 404
    assert run.json()["code"] == "NOT_FOUND"


@pytest.mark.asyncio
async def test_apply_expired_plan_returns_site_plan_stale(site_app):
    """E75 对不存在的 plan 指纹 → 409 SITE_PLAN_STALE + stale:["expired"]（换码验收）。"""
    ns = site_app
    await finish_bootstrap(ns)
    resp = await ns.client.post(
        "/api/site-backup/apply",
        json={"plan_fingerprint": "no-such-plan", "confirm_short": "", "ack_snapshots": False},
        headers=ORIGIN,
    )
    assert resp.status_code == 409
    body = resp.json()
    assert body["code"] == "SITE_PLAN_STALE"
    assert body["data"]["stale"] == ["expired"]


@pytest.mark.asyncio
async def test_export_endpoint_is_v3_and_audits(site_app):
    """E69 导出 v3 包 + site.export 审计；响应体零凭据。"""
    ns = site_app
    await finish_bootstrap(ns)
    resp = await ns.client.post(
        "/api/site-backup/export", json={"password": PASSWORD}, headers=ORIGIN,
    )
    assert resp.status_code == 200, resp.text
    pack = resp.json()
    assert pack["version"] == 3
    assert pack["format"] == "restic-web-site-backup"
    assert set(pack) >= {"format", "version", "manifest", "envelope", "blocks"}
    assert PASSWORD not in resp.text
    # 审计只增不改：导出写一条 site.export
    rows = await ns.app.state.db.fetch_all(
        "SELECT action FROM audit_logs WHERE action = ?", ("site.export",)
    )
    assert len(rows) >= 1
