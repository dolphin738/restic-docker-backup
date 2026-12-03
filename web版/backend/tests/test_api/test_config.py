"""API 集成：E06/E07 配置读写（env 写保护、脱敏）、E29/E30 缺配置不 5xx、E32 排除集。"""

from __future__ import annotations

import pytest
from conftest import ORIGIN, finish_bootstrap


@pytest.fixture(autouse=True)
def _reset_repo_status_cache():
    """E30 的 TTL 缓存是模块级全局（已迁至 app.routers.repos）：用例间必须清零，
    否则前一个用例的探测结果会泄漏。"""
    from app.services import repo_status_cache as repos_router

    repos_router.status_cache.clear()
    yield
    repos_router.status_cache.clear()


async def test_e07_repo_archive_days_rejects_bad_value(app_client):
    """C6：archives 项 config_key 纳入保留期写侧校验组，坏值 422（与其余键同口径）。"""
    ns = app_client
    await finish_bootstrap(ns)
    resp = await ns.client.put(
        "/api/config",
        json={"patch": {"retention.repo_archive_days": "not-a-number"}},
        headers=ORIGIN,
    )
    assert resp.status_code == 422, resp.text
    ok = await ns.client.put(
        "/api/config",
        json={"patch": {"retention.repo_archive_days": "30"}},
        headers=ORIGIN,
    )
    assert ok.status_code == 200, ok.text


async def test_e06_read_config_masking(app_client):
    ns = app_client
    await finish_bootstrap(ns)
    client = ns.client

    # 写入敏感项（repo.url 已迁 repos 表，不走 E07）
    resp = await client.put(
        "/api/config",
        json={
            "patch": {
                "cred.aws_secret_access_key": "TOPSECRET",
                "notify.webhook.url": "dbpass",
            }
        },
        headers=ORIGIN,
    )
    assert resp.status_code == 200, resp.text

    # 仓库地址经 repos 端点设置
    resp = await client.put(
        "/api/repos/default", json={"url": "s3:s3.amazonaws.com/bk"}, headers=ORIGIN
    )
    assert resp.status_code == 200, resp.text

    resp = await client.get("/api/config")
    assert resp.status_code == 200
    body = resp.json()
    assert body["passfile_status"] == "configured"  # conftest 已挂密码文件

    items = {item["key"]: item for item in body["items"]}
    # repo.url 已不在 config 响应（迁 repos 表）；敏感项只回 has_value + source，不回明文
    for key in ("cred.aws_secret_access_key", "notify.webhook.url"):
        assert items[key]["sensitive"] is True
        assert items[key]["has_value"] is True
        assert items[key]["value"] is None
    assert "TOPSECRET" not in resp.text
    assert "dbpass" not in resp.text

    # 仓库地址在 repos 端点可见（config 的 cred.* 只回 has_value）
    resp = await client.get("/api/repos/default")
    assert resp.status_code == 200
    assert resp.json()["url"] == "s3:s3.amazonaws.com/bk"


async def test_e07_env_override_blocks_write(make_app):
    """RESTIC_REPOSITORY env → 仓库 url 为 source='env'：PUT repos/default → 409 ENV_OVERRIDDEN。"""
    ns = await make_app({"RESTIC_REPOSITORY": "s3:env-override-bucket"})
    await finish_bootstrap(ns)
    client = ns.client

    resp = await client.get("/api/repos/default")
    assert resp.status_code == 200
    body = resp.json()
    assert body["url_source"] == "env"
    assert body["url"] == "s3:env-override-bucket"

    resp = await client.put("/api/repos/default", json={"url": "x"}, headers=ORIGIN)
    assert resp.status_code == 409
    assert resp.json()["code"] == "ENV_OVERRIDDEN"


async def test_e07_env_override_all_or_nothing(make_app):
    """env 覆盖字段整体拒绝，不产生部分写入（repos 端点）。"""
    ns = await make_app({"RESTIC_REPOSITORY": "s3:env-override-bucket"})
    await finish_bootstrap(ns)

    # env 覆盖的 url 不可改；即使同包其他字段也整体拒绝
    resp = await ns.client.put(
        "/api/repos/default", json={"url": "x", "host_tag": "nas"}, headers=ORIGIN
    )
    assert resp.status_code == 409
    assert resp.json()["code"] == "ENV_OVERRIDDEN"

    resp = await ns.client.get("/api/repos/default")
    assert resp.json()["url"] == "s3:env-override-bucket"  # 未被部分写入


async def test_e07_illegal_key_422(app_client):
    await finish_bootstrap(app_client)
    resp = await app_client.client.put(
        "/api/config", json={"patch": {"Bad Key!": "x"}}, headers=ORIGIN
    )
    assert resp.status_code == 422
    assert resp.json()["code"] == "VALIDATION_ERROR"


async def test_e07_empty_patch_422(app_client):
    await finish_bootstrap(app_client)
    resp = await app_client.client.put("/api/config", json={"patch": {}}, headers=ORIGIN)
    assert resp.status_code == 422


@pytest.mark.parametrize(
    "key",
    [
        "retention.repo_passfile_days",  # 归档页新增 UI 入口，必须与同组键同受写侧 422 保护
        "retention.jobs_days",
        "retention.audit_days",
        "retention.audit_archive_days",
    ],
)
async def test_e07_retention_days_bad_value_422(app_client, key):
    """保留期键坏值须在写入侧前置 422（否则落库后仅在每日维护读取时 WARNING 回退）。"""
    await finish_bootstrap(app_client)
    client = app_client.client
    bad = await client.put("/api/config", json={"patch": {key: "abc"}}, headers=ORIGIN)
    assert bad.status_code == 422, bad.text
    assert bad.json()["code"] == "VALIDATION_ERROR"

    good = await client.put("/api/config", json={"patch": {key: "30"}}, headers=ORIGIN)
    assert good.status_code == 200, good.text


@pytest.mark.parametrize("value", ["abc", "0", "73", "-1", "4.5", ""])
async def test_e07_auto_unlock_stale_hours_bad_value_422(app_client, value):
    """锁龄阈值坏值写侧 422：缺省/越界/非整数落库会让启动判据静默回落默认。"""
    await finish_bootstrap(app_client)
    resp = await app_client.client.put(
        "/api/config", json={"patch": {"behavior.auto_unlock_stale_hours": value}}, headers=ORIGIN
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["code"] == "VALIDATION_ERROR"


async def test_e07_auto_unlock_stale_hours_good_value_saved(app_client):
    """锁龄阈值合法值（含边界 1 / 72）经既有 E07 端点保存，无需新增 schema。"""
    await finish_bootstrap(app_client)
    for value in ("1", "4", "72"):
        resp = await app_client.client.put(
            "/api/config",
            json={"patch": {"behavior.auto_unlock_stale_hours": value}},
            headers=ORIGIN,
        )
        assert resp.status_code == 200, resp.text
    items = (await app_client.client.get("/api/config", headers=ORIGIN)).json()["items"]
    assert next(item["value"] for item in items if item["key"] == "behavior.auto_unlock_stale_hours") == "72"


# ---------------------------------------------------------------- 批次 9 / R-028-18 代数键


@pytest.mark.parametrize("value", ["abc", "-1", "21", ""])
async def test_e07_site_restore_keep_count_bad_value_422(app_client, value):
    """代数键不是天数：非整数 / 负数 / 超上限一律写侧 422（不落库）。"""
    await finish_bootstrap(app_client)
    resp = await app_client.client.put(
        "/api/config", json={"patch": {"retention.site_restore_keep_count": value}}, headers=ORIGIN
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["code"] == "VALIDATION_ERROR"


@pytest.mark.parametrize("value", ["0", "1", "3", "20"])
async def test_e07_site_restore_keep_count_valid_value_200(app_client, value):
    """0=不按代数淘汰，1/3/20 均合法；上限取 constants 单一真源。"""
    await finish_bootstrap(app_client)
    resp = await app_client.client.put(
        "/api/config", json={"patch": {"retention.site_restore_keep_count": value}}, headers=ORIGIN
    )
    assert resp.status_code == 200, resp.text


async def test_e29_repo_test_without_config(app_client):
    """E29：仓库地址缺失不抛 5xx，回 ok:false + 可操作 reason（主理人裁决口径）。"""
    await finish_bootstrap(app_client)
    resp = await app_client.client.post("/api/repos/default/test", headers=ORIGIN)
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is False
    assert body["reason"]


async def test_e30_repo_status_without_config(app_client):
    """E30：仓库地址缺失不抛 5xx，回 connected:false + last_error（主理人裁决口径）。"""
    await finish_bootstrap(app_client)
    resp = await app_client.client.get("/api/repos/default/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["connected"] is False
    assert body["locked"] is False
    assert body["last_error"]
    assert body["capacity"]["size"] is None


async def test_e30_repo_status_cached(make_app):
    """E30 结果走 30s TTL 缓存：第二次请求直接命中（不再探测）。"""
    ns = await make_app()
    await finish_bootstrap(ns)
    resp1 = await ns.client.get("/api/repos/default/status")
    assert resp1.status_code == 200
    resp2 = await ns.client.get("/api/repos/default/status")
    assert resp2.status_code == 200
    assert resp2.json() == resp1.json()


async def test_e30_cache_invalidated_by_repo_write(make_app):
    """repos 端点写入 url 后 E30 缓存立即失效（真机缺陷：保存后状态卡仍是旧值）。"""
    ns = await make_app()
    await finish_bootstrap(ns)

    # 无配置时缓存的是"仓库地址未配置"
    r1 = await ns.client.get("/api/repos/default/status")
    assert r1.status_code == 200
    first_error = r1.json()["last_error"]
    assert "未配置" in first_error

    # 保存仓库 url → 缓存必须被清除，下一条状态重新探测（测试环境无 restic 二进制，
    # 走 run_json 的 OSError 兜底 → exit_code=-1 的结构化失败，而非"未配置"旧缓存）
    put = await ns.client.put("/api/repos/default", json={"url": "/repo"}, headers=ORIGIN)
    assert put.status_code == 200

    r2 = await ns.client.get("/api/repos/default/status")
    assert r2.status_code == 200
    body2 = r2.json()
    assert body2["connected"] is False
    assert body2["last_error"] != first_error, "repos 写入后 E30 仍返回旧缓存"


async def test_e07_rejects_retired_repo_keys_422(app_client):
    """E07：仓库配置键（repo.*）已迁 repos 端点，经 E07 写入 → 422 VALIDATION_ERROR（指路 /api/repos）。"""
    await finish_bootstrap(app_client)
    resp = await app_client.client.put(
        "/api/config", json={"patch": {"repo.type": "s3"}}, headers=ORIGIN
    )
    assert resp.status_code == 422
    body = resp.json()
    assert body["code"] == "VALIDATION_ERROR"
    assert "repo.type" in body["data"]["retired"]


async def test_e07_repo_type_derived_from_url(app_client):
    """repos 端点写 url → type 按协议前缀同源推导（s3:/b2:/其余→local），随 GET 返回。"""
    await finish_bootstrap(app_client)
    client = app_client.client

    for url, expected in (
        ("s3:s3.amazonaws.com/bk", "s3"),
        ("b2:bucket", "b2"),
        ("/mnt/repo", "local"),
    ):
        resp = await client.put("/api/repos/default", json={"url": url}, headers=ORIGIN)
        assert resp.status_code == 200, resp.text
        resp = await client.get("/api/repos/default")
        body = resp.json()
        assert body["type"] == expected, url
        assert body["url_source"] == "ui"

    # 清空 url（""=清除）→ 派生 type 随 url 消失
    resp = await client.put("/api/repos/default", json={"url": ""}, headers=ORIGIN)
    assert resp.status_code == 200
    resp = await client.get("/api/repos/default")
    assert not resp.json()["url"]


async def test_repo_type_derived_from_env_sync(make_app):
    """env 同步路径写 url → type 同源推导（source=env）。"""
    ns = await make_app({"RESTIC_REPOSITORY": "b2:env-bucket"})
    await finish_bootstrap(ns)
    resp = await ns.client.get("/api/repos/default")
    assert resp.status_code == 200
    body = resp.json()
    assert body["type"] == "b2"
    assert body["url_source"] == "env"


async def test_e32_exclusions_read_only(app_client):
    """E32：内置排除集只读暴露，必须鉴权；POST 方法不允许。"""
    ns = app_client
    client = ns.client

    resp = await client.get("/api/exclusions")
    assert resp.status_code == 401

    await finish_bootstrap(ns)
    resp = await client.get("/api/exclusions")
    assert resp.status_code == 200
    body = resp.json()
    assert "mode" not in body  # A0 模式收敛：响应不再带 mode 字段
    assert body["total"] == len(body["items"])
    assert "/sources/proc" in body["items"]
    assert "/sources/var/lib/docker" in body["items"]
    # core 是 items 的子集（模式无关语义核心 8 条）
    assert set(body["core"]) <= set(body["items"])
    assert len(body["core"]) == 8
    # 契约新增：展示形态字段（剥前缀，前端免过 PathMapper）
    assert "/proc" in body["display_items"]
    assert "/var/lib/docker" in body["display_items"]
    assert len(body["display_items"]) == len(body["items"])
    assert set(body["display_core"]) <= set(body["display_items"])
    assert len(body["display_core"]) == 8

    # 只读：写方法 405
    resp = await client.post("/api/exclusions", json={}, headers=ORIGIN)
    assert resp.status_code == 405


async def test_e32_exclusions_single_form(app_client):
    """A0 模式收敛后只有一种运行形态：无 mode 入参、无 mode 响应字段。"""
    await finish_bootstrap(app_client)
    resp = await app_client.client.get("/api/exclusions")
    assert resp.status_code == 200
    body = resp.json()
    assert "mode" not in body
    assert "/sources/proc" in body["items"]
