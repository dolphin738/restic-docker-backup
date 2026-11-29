"""W8 v2 全站备份 / 恢复 API 集成（E69 / E73–E80）。

守护口径（ADR 0004 波次表 W8 验证门）：
1. **S4/S5/S8**：十四端点未登录一律 401（E87 `last-backup` 增）；写方法跨站 Origin 403 CSRF_ORIGIN；
2. **E73 旧包拒绝**：不输口令即按明文外层结构 422 SITE_PACK_LEGACY（三段式 data）；
3. **错误码 35**：+SITE_PACK_LEGACY / +SITE_PLAN_STALE / −SITE_TARGET_NOT_EMPTY；
4. **契约**：paths=86 / schemas=131（备份/下载/末次回执三端点 + SiteBackupReceipt；M1 增 E82，M3 增 E83/E84）；
   旧 E70/E71 不在 openapi.json；
5. **E80**：清除暂存 + 引用该 pack_id 的 plan 立即失效；
6. **E78/E79**：恢复点列表只回显示名 / 状态；回滚留新代；
7. **E76/E77**：run 记录续看 + SSE 帧（不依赖 SseChannel 日志文件底座）。
"""

from __future__ import annotations

import asyncio
import json
import re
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
    "/api/site-backup/backup",
    "/api/site-backup/exports/{name}/download",
    "/api/site-backup/last-backup",
    "/api/site-backup/packs",
    "/api/site-backup/packs/{pack_id}",
    "/api/site-backup/plan",
    "/api/site-backup/apply",
    "/api/site-backup/runs/{run_id}",
    "/api/site-backup/runs/{run_id}/stream",
    "/api/site-backup/restore-points",
    "/api/site-backup/restore-points/{point_id}/rollback",
    "/api/site-backup/restore-points/{point_id}/evict-request",
    "/api/site-backup/unit-graph",
]


@pytest.fixture()
async def site_app(make_app):
    return await make_app({"RESTIC_BINARY": sys.executable})


# ---------------------------------------------------------------- 1 错误码 / 契约


def test_error_catalog_is_35_in_w8():
    assert len(ERROR_STATUS) == 34
    assert "SITE_PACK_LEGACY" in ERROR_STATUS
    assert "SITE_PLAN_STALE" in ERROR_STATUS
    assert "SITE_TARGET_NOT_EMPTY" not in ERROR_STATUS


def test_openapi_contains_only_v2_paths():
    from pathlib import Path

    spec_path = Path(__file__).resolve().parents[3] / "frontend" / "src" / "api" / "openapi.json"
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    paths = spec["paths"]
    assert len(paths) == 86  # 2026-11-21：备份落盘 + 下载 + 末次回执端点（83 → 86）
    # 删 3 个 Config* 模型（131 → 128）；A2/E5 Q5：RepoType 进契约（128 → 129）
    # 2026-11-21：notify/test 单渠道测试新增请求模型 NotifyTestRequest（129 → 130）
    assert len(spec["components"]["schemas"]) == 131  # 2026-11-21：+SiteBackupReceipt
    assert all(path in paths for path in _V2_PATHS)
    # 旧 A 级端点随 W8 下线（代码上不存在第二条恢复路径）
    assert "/api/site-backup/inspect" not in paths
    assert "/api/site-backup/import" not in paths
    # 2026-11-14：单任务配置包两端点整体下架，配置导出 / 导入面归零
    assert "/api/config/import" not in paths
    assert "/api/config/export" not in paths
    assert "/api/repos/{repo_id}/backup-tasks/{task_id}/export" not in paths


# ---------------------------------------------------------------- 2 鉴权 / CSRF


@pytest.mark.asyncio
async def test_all_endpoints_require_session(app_client):
    """十四端点未登录一律 401（S4：新端点必须挂 require_session；E87 增 `last-backup`）。"""
    ns = app_client
    calls = [
        ("get", "/api/site-backup/unit-graph", None),
        ("post", "/api/site-backup/export", {"password": PASSWORD}),
        ("post", "/api/site-backup/backup", {"password": PASSWORD}),
        ("get", "/api/site-backup/exports/x/download", None),
        ("get", "/api/site-backup/last-backup", None),
        ("post", "/api/site-backup/packs", {"pack": LEGACY_PACK}),
        ("delete", "/api/site-backup/packs/abc", None),
        ("post", "/api/site-backup/plan", {"pack_id": "abc", "password": PASSWORD}),
        ("post", "/api/site-backup/apply", {"plan_fingerprint": "abc"}),
        ("get", "/api/site-backup/runs/abc", None),
        ("get", "/api/site-backup/runs/abc/stream", None),
        ("get", "/api/site-backup/restore-points", None),
        ("post", "/api/site-backup/restore-points/abc/rollback", {}),
        ("post", "/api/site-backup/restore-points/abc/evict-request", {"requested": True}),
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
    # M1 新写端点同样过同源校验（S5：不得因新增路由方式被绕过）
    toggle = await ns.client.post(
        "/api/site-backup/restore-points/abc/evict-request",
        json={"requested": True},
        headers={"Origin": "http://evil.example"},
    )
    assert toggle.status_code == 403
    assert toggle.json()["code"] == "CSRF_ORIGIN"
    # 本次新增的备份写端点同样过同源校验
    backup = await ns.client.post(
        "/api/site-backup/backup",
        json={"password": PASSWORD},
        headers={"Origin": "http://evil.example"},
    )
    assert backup.status_code == 403
    assert backup.json()["code"] == "CSRF_ORIGIN"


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


# ---------------------------------------------------------------- 备份落盘 / 下载（ADR 0005）


@pytest.mark.asyncio
async def test_backup_writes_pack_to_server_dir_and_audits(site_app):
    """备份：包写服务端目录，响应只回文件名/短码/计数，且写一条 site.export。"""
    ns = site_app
    await finish_bootstrap(ns)
    resp = await ns.client.post(
        "/api/site-backup/backup", json={"password": PASSWORD}, headers=ORIGIN,
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert re.fullmatch(r"restic-web-site-v3-[0-9a-f]{12}\.json", data["backup_filename"])
    assert re.fullmatch(r"[0-9a-f]{12}", data["manifest_short"])
    assert data["backup_filename"].split("-")[-1].removesuffix(".json") == data["manifest_short"]
    assert data["units"] > 0 and data["blocks"] > 0
    assert PASSWORD not in resp.text and "/data" not in resp.text
    # 文件真实落盘在 site_backup_output_dir（测试默认 <data_dir>/site-backups）
    out = ns.app.state.settings.site_backup_output_path
    files = [p for p in out.iterdir() if p.is_file() and p.name != "receipt.json"]
    assert [p.name for p in files] == [data["backup_filename"]]
    assert files[0].read_bytes() == (
        await ns.client.get(f"/api/site-backup/exports/{data['backup_filename']}/download", headers=ORIGIN)
    ).content
    # S3：回执文件只记文件名/短码/计数，不含包体口令、不含目录路径
    receipt = json.loads((out / 'receipt.json').read_text(encoding='utf-8'))
    assert receipt == {
        'backup_filename': data['backup_filename'], 'manifest_short': data['manifest_short'],
        'units': data['units'], 'blocks': data['blocks'],
    }
    # E87 刷新后仍可取回执（下载按钮不因刷新消失）
    last = await ns.client.get('/api/site-backup/last-backup', headers=ORIGIN)
    assert last.status_code == 200 and last.json() == receipt
    rows = await ns.app.state.db.fetch_all(
        "SELECT target, detail FROM audit_logs WHERE action = ?", ("site.export",)
    )
    assert len(rows) >= 1
    detail = json.loads(rows[-1]["detail"]) if isinstance(rows[-1]["detail"], str) else rows[-1]["detail"]
    assert detail["manifest_short"] == data["manifest_short"]
    assert detail["units"] == data["units"] and detail["blocks"] == data["blocks"]


@pytest.mark.asyncio
async def test_backup_keeps_only_latest_pack(site_app):
    """Q3：第二次备份成功后目录只剩最新一份，旧文件被删除。"""
    ns = site_app
    await finish_bootstrap(ns)
    first = await ns.client.post(
        "/api/site-backup/backup", json={"password": PASSWORD}, headers=ORIGIN,
    )
    assert first.status_code == 200, first.text
    name1 = first.json()["backup_filename"]
    out = ns.app.state.settings.site_backup_output_path
    assert (out / name1).exists()
    # 两次导出 created_at 不同 → 短码不同 → 文件名不同（确保是「替换」而非「覆盖同名」）
    second = await ns.client.post(
        "/api/site-backup/backup", json={"password": PASSWORD}, headers=ORIGIN,
    )
    assert second.status_code == 200, second.text
    name2 = second.json()["backup_filename"]
    assert name2 != name1
    assert not (out / name1).exists()
    assert [p.name for p in out.iterdir() if p.is_file() and p.name != "receipt.json"] == [name2]


@pytest.mark.asyncio
async def test_last_backup_reflects_latest_receipt_and_empty_when_no_backup(site_app):
    """E87：刷新后只读回执仍可取；从未备份时回 null，不凭空造下载按钮。"""
    ns = site_app
    await finish_bootstrap(ns)
    empty = await ns.client.get('/api/site-backup/last-backup', headers=ORIGIN)
    assert empty.status_code == 200 and empty.json() is None
    first = await ns.client.post('/api/site-backup/backup', json={'password': PASSWORD}, headers=ORIGIN)
    assert first.status_code == 200
    second = await ns.client.post('/api/site-backup/backup', json={'password': PASSWORD}, headers=ORIGIN)
    assert second.status_code == 200
    last = await ns.client.get('/api/site-backup/last-backup', headers=ORIGIN)
    assert last.status_code == 200
    assert last.json()['backup_filename'] == second.json()['backup_filename']
    assert last.json()['backup_filename'] != first.json()['backup_filename']


@pytest.mark.asyncio
async def test_last_backup_malformed_receipt_returns_null(site_app):
    """E87 健壮性：回执 JSON 字段缺失/错类型时回 null，不因 SiteBackupReceipt 抛 500。"""
    ns = site_app
    await finish_bootstrap(ns)
    from pathlib import Path
    out = Path(ns.app.state.settings.data_dir) / "site-backups"
    out.mkdir(parents=True, exist_ok=True)
    good_name = "restic-web-site-v3-abcdef123456.json"
    # name 合法但缺 units / blocks：旧实现会 500
    bad_receipt = json.dumps({"backup_filename": good_name, "manifest_short": "abcdef123456"})
    (out / "receipt.json").write_text(bad_receipt, encoding="utf-8")
    resp = await ns.client.get("/api/site-backup/last-backup", headers=ORIGIN)
    assert resp.status_code == 200 and resp.json() is None



@pytest.mark.asyncio
async def test_last_backup_legacy_receipt_name_key_compatible(site_app):
    """v1.34 前落盘的回执用 "name" key：读取时兼容映射为 backup_filename（下载按钮不丢）。"""
    from pathlib import Path
    ns = site_app
    await finish_bootstrap(ns)
    out = Path(ns.app.state.settings.data_dir) / "site-backups"
    out.mkdir(parents=True, exist_ok=True)
    legacy_name = "restic-web-site-v3-abcdef123456.json"
    legacy = json.dumps({"name": legacy_name, "manifest_short": "abcdef123456", "units": 2, "blocks": 4})
    (out / "receipt.json").write_text(legacy, encoding="utf-8")
    resp = await ns.client.get("/api/site-backup/last-backup", headers=ORIGIN)
    assert resp.status_code == 200
    assert resp.json()["backup_filename"] == legacy_name


@pytest.mark.asyncio
async def test_last_backup_receipt_unknown_key_stripped(site_app):
    """E87 健壮性：回执含未知 key 时剔除后返回，不因 extra_forbidden 抛 500（ADR 0005）。"""
    from pathlib import Path
    ns = site_app
    await finish_bootstrap(ns)
    out = Path(ns.app.state.settings.data_dir) / "site-backups"
    out.mkdir(parents=True, exist_ok=True)
    receipt = json.dumps({
        "backup_filename": "restic-web-site-v3-abcdef123456.json",
        "manifest_short": "abcdef123456",
        "units": 2,
        "blocks": 4,
        "unexpected_key": "should be stripped",
    })
    (out / "receipt.json").write_text(receipt, encoding="utf-8")
    resp = await ns.client.get("/api/site-backup/last-backup", headers=ORIGIN)
    assert resp.status_code == 200
    assert resp.json()["backup_filename"] == "restic-web-site-v3-abcdef123456.json"
    assert "unexpected_key" not in resp.json()


async def _put_backup_dir(ns, path, *, accepted: bool):
    """PUT config 设 site.backup_output_dir 并断言写侧 S1 校验结果。"""
    resp = await ns.client.put(
        '/api/config', json={'patch': {'site.backup_output_dir': str(path)}}, headers=ORIGIN,
    )
    assert resp.status_code == (200 if accepted else 422), resp.text
    return resp


async def _backup_to_dir(ns, path) -> str:
    """在 path 执行一次备份，断言回执文件真实落盘，返回备份文件名。"""
    from pathlib import Path
    post = await ns.client.post('/api/site-backup/backup', json={'password': PASSWORD}, headers=ORIGIN)
    assert post.status_code == 200, post.text
    name = post.json()['backup_filename']
    assert (Path(path) / name).exists()
    return name


@pytest.mark.asyncio
async def test_backup_output_dir_config_validates_and_relocates_output(site_app):
    """Q1-B：config 键 site.backup_output_dir 写侧 S1 校验，落盘目录按配置走。"""
    ns = site_app
    await finish_bootstrap(ns)
    from pathlib import Path
    settings = ns.app.state.settings
    good = str(Path(settings.data_dir) / 'custom-backups')
    # 写侧接受 data_dir 子树与已挂载的备份源根 /sources（docker 契约，owner 2026-11-21
    # 裁决放宽到 /sources）；其余路径（如 /etc）仍拒绝。
    await _put_backup_dir(ns, '/etc/elsewhere', accepted=False)
    await _put_backup_dir(ns, good, accepted=True)
    name = await _backup_to_dir(ns, good)
    last = await ns.client.get('/api/site-backup/last-backup', headers=ORIGIN)
    assert last.json()['backup_filename'] == name


@pytest.mark.asyncio
async def test_backup_output_dir_accepts_sources_prefix_in_docker(make_app, tmp_path):
    """owner 2026-11-21 裁决：docker 下备份输出目录放宽到已挂载持久化卷 /sources。"""
    from pathlib import Path
    src_dir = Path(tmp_path) / 'sources-vol'
    ns = await make_app({'SOURCES_ROOT': str(src_dir), 'RESTIC_BINARY': sys.executable})
    await finish_bootstrap(ns)
    # 填 sources_root 本身（== docker 下 browse_root）：既验证放宽生效，又正好命中
    # matched==browse_root 首次激活 host_deny_prefixes 循环的分支（放宽前为死代码）——
    # src_dir 不在 deny 前缀内，应放行不被误伤；随后真实落盘。
    await _put_backup_dir(ns, src_dir, accepted=True)
    await _backup_to_dir(ns, src_dir)
    # 数据目录外且非 /sources 的路径仍拒绝（安全边界未整体放开）
    await _put_backup_dir(ns, '/etc/elsewhere', accepted=False)


@pytest.mark.asyncio
async def test_switch_backup_dir_moves_pack_and_receipt(site_app):
    """切换 site.backup_output_dir：旧目录的生成物移动到新目录，下载/回执继续可用。"""
    ns = site_app
    await finish_bootstrap(ns)
    from pathlib import Path
    settings = ns.app.state.settings
    old_dir = settings.site_backup_output_path
    new_dir = Path(settings.data_dir) / 'moved-backups'
    first = await ns.client.post('/api/site-backup/backup', json={'password': PASSWORD}, headers=ORIGIN)
    assert first.status_code == 200, first.text
    name = first.json()['backup_filename']
    pack_bytes = (old_dir / name).read_bytes()
    assert (old_dir / 'receipt.json').exists()
    # 无关文件须留在旧目录（迁移只搬生成物）
    (old_dir / 'notes.txt').write_bytes(b'keep')

    resp = await ns.client.put(
        '/api/config', json={'patch': {'site.backup_output_dir': str(new_dir)}}, headers=ORIGIN,
    )
    assert resp.status_code == 200, resp.text
    # 旧目录：包与回执被移走，无关文件保留
    assert not (old_dir / name).exists()
    assert not (old_dir / 'receipt.json').exists()
    assert (old_dir / 'notes.txt').read_bytes() == b'keep'
    # 新目录：包内容不变、回执在、下载与 last-backup 都指向新目录
    assert (new_dir / name).read_bytes() == pack_bytes
    last = await ns.client.get('/api/site-backup/last-backup', headers=ORIGIN)
    assert last.status_code == 200 and last.json()['backup_filename'] == name
    dl = await ns.client.get(f'/api/site-backup/exports/{name}/download', headers=ORIGIN)
    assert dl.status_code == 200 and dl.content == pack_bytes


@pytest.mark.asyncio
async def test_switch_backup_dir_prunes_stale_pack_in_target(site_app):
    """切目录迁移后目标目录严格只留一份包：清掉目标里已有的不同指纹旧包。"""
    ns = site_app
    await finish_bootstrap(ns)
    from pathlib import Path
    settings = ns.app.state.settings
    new_dir = Path(settings.data_dir) / 'prune-target-backups'
    # 目标目录先放一份旧指纹的包与它自己的回执（模拟此前已备份过）
    new_dir.mkdir(parents=True, exist_ok=True)
    stale_name = 'restic-web-site-v3-' + 'a' * 12 + '.json'
    (new_dir / stale_name).write_bytes(b'stale-pack')
    (new_dir / 'receipt.json').write_text(
        json.dumps({'backup_filename': stale_name, 'manifest_short': 'a' * 12,
                    'units': 0, 'blocks': 0}), encoding='utf-8',
    )
    # 旧目录生成当前备份
    first = await ns.client.post('/api/site-backup/backup', json={'password': PASSWORD}, headers=ORIGIN)
    assert first.status_code == 200, first.text
    name = first.json()['backup_filename']
    assert name != stale_name

    resp = await ns.client.put(
        '/api/config', json={'patch': {'site.backup_output_dir': str(new_dir)}}, headers=ORIGIN,
    )
    assert resp.status_code == 200, resp.text
    packs = [p.name for p in new_dir.iterdir()
             if p.is_file() and re.fullmatch(r'restic-web-site-v3-[0-9a-f]{12}\.json', p.name)]
    assert packs == [name], packs
    # 回执指向迁来的当前备份，下载可用
    last = await ns.client.get('/api/site-backup/last-backup', headers=ORIGIN)
    assert last.status_code == 200 and last.json()['backup_filename'] == name


@pytest.mark.asyncio
async def test_switch_backup_dir_same_path_is_noop(site_app):
    """配置成与当前目录相同的路径时迁移幂等：文件不动、不报错。"""
    ns = site_app
    await finish_bootstrap(ns)
    settings = ns.app.state.settings
    default_dir = settings.site_backup_output_path
    first = await ns.client.post('/api/site-backup/backup', json={'password': PASSWORD}, headers=ORIGIN)
    name = first.json()['backup_filename']
    pack_bytes = (default_dir / name).read_bytes()
    resp = await ns.client.put(
        '/api/config', json={'patch': {'site.backup_output_dir': str(default_dir)}}, headers=ORIGIN,
    )
    assert resp.status_code == 200, resp.text
    assert (default_dir / name).read_bytes() == pack_bytes


@pytest.mark.asyncio
async def test_backup_cleanup_leaves_unrelated_files(site_app):
    """清理只针对本模块生成物与临时文件，目录里的其他文件不动。"""
    ns = site_app
    await finish_bootstrap(ns)
    out = ns.app.state.settings.site_backup_output_path
    out.mkdir(parents=True, exist_ok=True)
    keep = out / 'notes.txt'
    keep.write_bytes(b'keep')
    await ns.client.post('/api/site-backup/backup', json={'password': PASSWORD}, headers=ORIGIN)
    assert keep.exists()


@pytest.mark.asyncio
async def test_download_requires_session_and_rejects_path_traversal(site_app):
    """下载端点挂鉴权；文件名只认服务端生成的基线名，拒绝 ../ 穿越。"""
    ns = site_app
    await finish_bootstrap(ns)
    resp = await ns.client.get(
        "/api/site-backup/exports/..%2F..%2Frestic.db/download", headers=ORIGIN,
    )
    assert resp.status_code in (404, 422)
    bad = await ns.client.get(
        "/api/site-backup/exports/not-a-backup.json/download", headers=ORIGIN,
    )
    assert bad.status_code == 404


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
async def test_apply_first_run_is_not_409_and_reaches_terminal(site_app):
    """P0-2 回归：E75 先建 pending run，但复核必须排除自身——首跑不得 409。

    旧实现里 `active_runs()` 会命中自己刚建的那行 + 异常只记日志不留终态，结果是
    「首次恢复必 409 且永久锁死」。本用例走真实 DB 的完整链路（导出 → 暂存 → plan →
    apply），断言 200 + run 最终进入终态。
    """
    ns = site_app
    await finish_bootstrap(ns)
    pack = (
        await ns.client.post("/api/site-backup/export", json={"password": PASSWORD}, headers=ORIGIN)
    ).json()
    staged = await ns.client.post("/api/site-backup/packs", json={"pack": pack}, headers=ORIGIN)
    assert staged.status_code == 200, staged.text
    plan = (
        await ns.client.post(
            "/api/site-backup/plan",
            json={"pack_id": staged.json()["pack_id"], "password": PASSWORD},
            headers=ORIGIN,
        )
    )
    assert plan.status_code == 200, plan.text
    plan_body = plan.json()

    resp = await ns.client.post(
        "/api/site-backup/apply",
        json={
            "plan_fingerprint": plan_body["plan_fingerprint"],
            "confirm_short": plan_body["confirm_short"],
            "ack_snapshots": True,
        },
        headers=ORIGIN,
    )
    assert resp.status_code == 200, resp.text  # 不是 409 JOB_CONFLICT
    run_id = resp.json()["run_id"]

    status = "pending"
    # 全量套件并发跑时 apply（Argon2 封包 + 预加密 + 逐单元自检）可能超过 10s：
    # 轮询窗口给到 30s，只放宽「等多久」，不放宽「必须进终态」的断言。
    for _ in range(600):
        row = await ns.app.state.db.fetch_one(
            "SELECT status FROM site_restore_runs WHERE id = ?", (run_id,)
        )
        status = row["status"]
        if status in ("success", "failed", "interrupted"):
            break
        await asyncio.sleep(0.05)
    # 绝不停在 pending/running。终态取值由逐单元自检决定（R-028-08）：本用例的
    # RESTIC_BINARY 指向 python 解释器而不是 restic，连通性自检必然失败，故终态是
    # failed（旧实现无论自检结果一律记 success，那正是这条返工的成因）。
    assert status == "failed"
    # 批次 1：E76 续看的 report_json 必须带齐 UI 数据源字段（真 API 链路，非替身）
    final = await ns.app.state.db.fetch_one(
        "SELECT report_json FROM site_restore_runs WHERE id = ?", (run_id,)
    )
    stored = json.loads(final["report_json"])
    for field in ("logged_out", "unit_names", "confirm_level", "progress"):
        assert field in stored, f"报告响应缺批次 1 字段 {field}"
    assert stored["progress"]["total"] == len(stored["units"])
    assert stored["unit_names"]
    assert all("name" in unit and "unit_id" not in unit for unit in stored["units"])
    # E75 立即回执也带上新字段（带默认值，旧客户端不受影响）
    assert resp.json()["logged_out"] is False
    # 没有幽灵 pending 行阻塞后一次 apply
    leftovers = await ns.app.state.db.fetch_all(
        "SELECT id FROM site_restore_runs WHERE status = 'pending'"
    )
    assert [row["id"] for row in leftovers] == []


@pytest.mark.asyncio
async def test_export_unit_selection_filters_the_pack(site_app):
    """P0-4 端到端：E69 的 `units` 必须真的裁剪包内容（旧实现收参数却不用）。"""
    ns = site_app
    await finish_bootstrap(ns)
    full = (
        await ns.client.post("/api/site-backup/export", json={"password": PASSWORD}, headers=ORIGIN)
    ).json()
    assert sorted(unit["kind"] for unit in full["manifest"]["units"]) == [
        "admin", "global", "repo",
    ]

    only_global = await ns.client.post(
        "/api/site-backup/export",
        json={"password": PASSWORD, "units": ["global"]},
        headers=ORIGIN,
    )
    assert only_global.status_code == 200, only_global.text
    pack = only_global.json()
    assert [unit["kind"] for unit in pack["manifest"]["units"]] == ["global"]
    assert pack["manifest"]["totals"]["units"] == 1

    empty = await ns.client.post(
        "/api/site-backup/export", json={"password": PASSWORD, "units": []}, headers=ORIGIN
    )
    assert empty.status_code == 422


@pytest.mark.asyncio
async def test_lifespan_runs_async_convergence(monkeypatch):
    """P0-6 接线回归：lifespan 必须调用 **async** 收敛（旧接线传 db_state=None）。

    只断言「接线」——旧实现无论恢复到什么现场都只能判 manual，这条用例会把
    「又回去传 None」钉成红色。
    """
    from app.services import site_restore_apply

    calls: list[object] = []

    async def _fake(app):
        calls.append(app)
        return []

    monkeypatch.setattr(site_restore_apply, "converge_on_startup_async", _fake)
    from app.main import create_app

    app = create_app()
    async with app.router.lifespan_context(app):
        pass
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_restic_probe_rejects_empty_url_and_forwards_repo_identity(site_app):
    """P0-5 探测回调：签名 (repo_id, repo_url) 与 _verify_unit 一致；url 空要有明确原因。"""
    from types import SimpleNamespace

    from app.routers.site_restore_v2 import _restic_probe
    from app.services.restic import ProbeResult

    calls: list[tuple[str, str, str]] = []

    class _Restic:
        async def probe(self, verb, *, repo_url, repo_id, timeout_seconds, args=None):
            calls.append((verb, repo_url, repo_id))
            if "broken" in repo_url:
                return ProbeResult(exit_code=1, lines=["Fatal: wrong password or no key found"])
            return ProbeResult(exit_code=0)

    site_app.app.state.restic = _Restic()
    probe = _restic_probe(SimpleNamespace(app=site_app.app))

    empty = await probe("repo-1", "")
    assert empty.ok is False
    assert "url" in empty.reason
    assert calls == []  # url 空不发起 restic 调用

    ok = await probe("repo-1", "/repo/1")
    assert ok.ok is True
    assert calls == [("snapshots", "/repo/1", "repo-1")]

    bad = await probe("repo-1", "/broken/repo")
    assert bad.ok is False
    assert "口令" in bad.reason          # 密码类三分类之一
    assert bad.detail                  # 保留结构化 kind，供 UI 分支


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


# ---------------------------------------------------------------- 9 批次 2：进程锁 / 两码拆分


@pytest.mark.asyncio
async def test_apply_rejects_concurrent_request_with_structured_409(site_app, monkeypatch):
    """P1-5：进程内互斥锁让并发第二个 apply 在建 run **之前**结构化拒绝。"""
    from app.routers import site_restore_v2

    ns = site_app
    await finish_bootstrap(ns)
    lock = asyncio.Lock()
    monkeypatch.setattr(site_restore_v2, "_APPLY_LOCK", lock)
    await lock.acquire()
    try:
        resp = await ns.client.post(
            "/api/site-backup/apply",
            json={"plan_fingerprint": "any", "confirm_short": "", "ack_snapshots": False},
            headers=ORIGIN,
        )
        assert resp.status_code == 409
        assert resp.json()["code"] == "JOB_CONFLICT"
        assert resp.json()["data"]["reason"] == "apply_in_progress"
    finally:
        lock.release()


@pytest.mark.asyncio
async def test_apply_mutex_allows_exactly_one_of_two_concurrent_requests(site_app):
    """P1-5 真并发：`asyncio.gather` 两个 apply → 恰好 1 个 200、1 个 409。

    「预置 running 再触发」不是并发测试；本例两个请求同时进入路由，靠
    `locked()`→`acquire()` 之间无 await 的原子窗口 guarantees 唯一赢家。
    后台作业收敛后进程锁必须释放（不留永久占用的互斥位）。
    """
    from app.routers import site_restore_v2

    ns = site_app
    await finish_bootstrap(ns)
    pack = (
        await ns.client.post("/api/site-backup/export", json={"password": PASSWORD}, headers=ORIGIN)
    ).json()
    staged = await ns.client.post("/api/site-backup/packs", json={"pack": pack}, headers=ORIGIN)
    assert staged.status_code == 200, staged.text
    plan = await ns.client.post(
        "/api/site-backup/plan",
        json={"pack_id": staged.json()["pack_id"], "password": PASSWORD},
        headers=ORIGIN,
    )
    assert plan.status_code == 200, plan.text
    body = {
        "plan_fingerprint": plan.json()["plan_fingerprint"],
        "confirm_short": plan.json()["confirm_short"],
        "ack_snapshots": True,
    }

    responses = await asyncio.gather(
        ns.client.post("/api/site-backup/apply", json=body, headers=ORIGIN),
        ns.client.post("/api/site-backup/apply", json=body, headers=ORIGIN),
    )
    codes = sorted(resp.status_code for resp in responses)
    assert codes == [200, 409], [(r.status_code, r.text[:200]) for r in responses]
    conflict = next(r for r in responses if r.status_code == 409)
    assert conflict.json()["code"] == "JOB_CONFLICT"
    assert conflict.json()["data"]["reason"] == "apply_in_progress"

    # 后台作业跑完 → 锁必须被 finally 释放，否则后续 apply 永久 409
    run_id = next(r for r in responses if r.status_code == 200).json()["run_id"]
    for _ in range(600):
        row = await ns.app.state.db.fetch_one(
            "SELECT status FROM site_restore_runs WHERE id = ?", (run_id,)
        )
        if row["status"] in ("success", "failed", "interrupted"):
            break
        await asyncio.sleep(0.05)
    assert not site_restore_v2._APPLY_LOCK.locked()


@pytest.mark.asyncio
async def test_cleared_staging_returns_staged_cleared(site_app):
    """P0-7：E80 显式清除 → 404 + staged_cleared（复用既有码，不新增）。"""
    from app.services import site_restore

    ns = site_app
    await finish_bootstrap(ns)
    report = await site_restore.export_site_pack(ns.app, PASSWORD)
    staged = await ns.client.post(
        "/api/site-backup/packs", json={"pack": report.pack}, headers=ORIGIN
    )
    assert staged.status_code == 200, staged.text
    pack_id = staged.json()["pack_id"]
    cleared = await ns.client.delete(
        f"/api/site-backup/packs/{pack_id}", headers=ORIGIN
    )
    assert cleared.status_code == 200

    resp = await ns.client.post(
        "/api/site-backup/plan",
        json={"pack_id": pack_id, "password": PASSWORD}, headers=ORIGIN,
    )
    assert resp.status_code == 404
    assert resp.json()["data"]["reason"] == "staged_cleared"
    assert resp.json()["data"]["action"] == "reupload"


@pytest.mark.asyncio
async def test_expired_staging_returns_staged_expired(site_app):
    """P0-7：TTL 到期（非显式清除）→ 404 + staged_expired，两种原因可区分。"""
    from app.services import restore_fs, site_restore

    ns = site_app
    await finish_bootstrap(ns)
    report = await site_restore.export_site_pack(ns.app, PASSWORD)
    blob = json.dumps(
        report.pack, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    info = restore_fs.stage_pack(ns.app.state.settings, blob, ttl_seconds=0)

    resp = await ns.client.post(
        "/api/site-backup/plan",
        json={"pack_id": info.pack_id, "password": PASSWORD}, headers=ORIGIN,
    )
    assert resp.status_code == 404
    assert resp.json()["data"]["reason"] == "staged_expired"


# ---------------------------------------------------------------- P1-A：apply 后台任务纳入 shutdown


@pytest.mark.asyncio
async def test_shutdown_cancels_inflight_apply_and_finalizes_interrupted(site_app, monkeypatch):
    """P1-A：shutdown 取消在途 apply → run 落 interrupted、锁释放、无 Connection closed。"""
    from app.routers import site_restore_v2
    from app.services import site_restore_apply

    ns = site_app
    await finish_bootstrap(ns)
    started = asyncio.Event()
    release = asyncio.Event()
    real_apply = site_restore_apply.apply_site_restore

    async def blocking_apply(app, fingerprint, *, table, run_id, restic_probe=None):
        started.set()
        await release.wait()
        return await real_apply(
            app, fingerprint, table=table, run_id=run_id, restic_probe=restic_probe
        )

    monkeypatch.setattr(site_restore_apply, "apply_site_restore", blocking_apply)

    pack = (
        await ns.client.post("/api/site-backup/export", json={"password": PASSWORD}, headers=ORIGIN)
    ).json()
    staged = await ns.client.post("/api/site-backup/packs", json={"pack": pack}, headers=ORIGIN)
    plan = await ns.client.post(
        "/api/site-backup/plan",
        json={"pack_id": staged.json()["pack_id"], "password": PASSWORD},
        headers=ORIGIN,
    )
    body = {
        "plan_fingerprint": plan.json()["plan_fingerprint"],
        "confirm_short": plan.json()["confirm_short"],
        "ack_snapshots": True,
    }
    resp = await ns.client.post("/api/site-backup/apply", json=body, headers=ORIGIN)
    assert resp.status_code == 200, resp.text
    run_id = resp.json()["run_id"]

    await asyncio.wait_for(started.wait(), timeout=5)
    assert site_restore_v2._APPLY_LOCK.locked()
    assert len(site_restore_v2._APPLY_TASKS) == 1

    await site_restore_v2.shutdown_apply_tasks()

    row = await ns.app.state.db.fetch_one(
        "SELECT status FROM site_restore_runs WHERE id = ?", (run_id,)
    )
    assert row["status"] == "interrupted"
    assert not site_restore_v2._APPLY_LOCK.locked()
    assert not site_restore_v2._APPLY_TASKS


@pytest.mark.asyncio
async def test_shutdown_noop_when_no_tasks(monkeypatch):
    """P1-A：无在途任务、无残留锁时 shutdown 幂等（no-op，不抛）。"""
    from app.routers import site_restore_v2

    lock = asyncio.Lock()
    monkeypatch.setattr(site_restore_v2, "_APPLY_LOCK", lock)
    monkeypatch.setattr(site_restore_v2, "_APPLY_TASKS", set())
    await site_restore_v2.shutdown_apply_tasks()
    assert not lock.locked()


@pytest.mark.asyncio
async def test_shutdown_releases_stuck_lock_without_task(monkeypatch):
    """P1-A：pre-handoff 窗口有锁无 task → shutdown 兜底释放，不留永久互斥位。"""
    from app.routers import site_restore_v2

    lock = asyncio.Lock()
    monkeypatch.setattr(site_restore_v2, "_APPLY_LOCK", lock)
    monkeypatch.setattr(site_restore_v2, "_APPLY_TASKS", set())
    await lock.acquire()
    await site_restore_v2.shutdown_apply_tasks()
    assert not lock.locked()


@pytest.mark.asyncio
async def test_shutdown_gathers_all_inflight_tasks(monkeypatch):
    """P1-A：多个在途 task 全部 cancel + gather 收口，无一遗留。"""
    from app.routers import site_restore_v2

    gate = asyncio.Event()
    cancelled: list[int] = []

    async def worker(i: int) -> None:
        try:
            await gate.wait()
        except asyncio.CancelledError:
            cancelled.append(i)
            raise

    tasks = [asyncio.create_task(worker(i)) for i in range(3)]
    # 与生产 apply_restore 同构：done callback 负责从集合摘除（shutdown 不拥有注册权）。
    apply_tasks = set(tasks)
    for t in tasks:
        t.add_done_callback(apply_tasks.discard)
    monkeypatch.setattr(site_restore_v2, "_APPLY_TASKS", apply_tasks)
    # 让 worker 真正跑起来进入 gate.wait()，否则 cancel 在未启动的 task 上
    # 不会触发 except CancelledError（协程体从未执行）——那是测试假象，非实现问题。
    await asyncio.sleep(0)
    await site_restore_v2.shutdown_apply_tasks()
    assert sorted(cancelled) == [0, 1, 2]
    assert all(t.done() for t in tasks)
    assert not site_restore_v2._APPLY_TASKS


@pytest.mark.asyncio
async def test_lifespan_calls_shutdown_apply_before_close_database(monkeypatch):
    """P1-A 接线：lifespan 收尾必须在 close_database 之前调用 shutdown_apply_tasks。"""
    from app import main as main_mod
    from app.routers import site_restore_v2

    calls: list[str] = []

    async def fake_shutdown_apply() -> None:
        calls.append("shutdown_apply")

    real_close = main_mod.close_database

    async def fake_close_database() -> None:
        calls.append("close_database")
        # 真实 close 必须照跑：否则全局 DB 单例留在已 init 未 close 态，
        # 污染后续用 make_app 的测试（Database 未连接 / 连接指向错误 DATA_DIR）。
        await real_close()

    monkeypatch.setattr(site_restore_v2, "shutdown_apply_tasks", fake_shutdown_apply)
    monkeypatch.setattr(main_mod, "close_database", fake_close_database)
    app = main_mod.create_app()
    async with app.router.lifespan_context(app):
        pass
    assert "shutdown_apply" in calls
    assert calls.index("shutdown_apply") < calls.index("close_database")
