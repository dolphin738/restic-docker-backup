"""E30 仓库状态卡用 probe_lock 可靠检测遗留锁（含 cat config 不取锁的场景）。

旧实现 locked 只来自 cat config 失败输出关键词，而 cat config 不申请锁：
遗留锁时它仍成功 → locked=False（前端显示「无锁」），与真机取证一致。
修复：cat config 成功后追加 probe_lock()（snapshots 申请读锁），
failure_kind==locked 时置 locked=True。
"""

from __future__ import annotations

from conftest import ORIGIN, finish_bootstrap

from app.constants import REPO_LOCK_PROBE_TIMEOUT_SECONDS, REPO_PROBE_TIMEOUT_SECONDS
from app.services.restic import ProbeResult

_LOCK_LINE = "Fatal: repository is already locked by PID 8495 on localhost by root (UID 0, GID 0)"


async def test_legacy_lock_shown_with_cat_config_success(make_app, monkeypatch):
    """遗留锁：cat config 成功（不取锁）+ probe_lock 报锁 → locked=True（旧实现 False，红）。"""
    ns = await make_app()
    await finish_bootstrap(ns)
    # 配置一个 repo url，让探测进入真实分支
    await ns.client.put("/api/repos/default", json={"url": "/repo"}, headers=ORIGIN)

    calls: list[str] = []

    async def fake_probe(verb, **kwargs):
        calls.append(verb)
        if verb in ("cat", "stats"):
            return ProbeResult(exit_code=0, lines=[])  # cat 不取锁 → 成功；stats 容量空
        raise AssertionError(f"Unexpected probe verb: {verb}")

    async def fake_probe_lock(**kwargs):
        calls.append("probe_lock")
        return ProbeResult(exit_code=11, lines=[_LOCK_LINE])

    monkeypatch.setattr(ns.app.state.restic, "probe", fake_probe)
    monkeypatch.setattr(ns.app.state.restic, "probe_lock", fake_probe_lock)

    resp = await ns.client.get("/api/repos/default/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["connected"] is True
    assert body["locked"] is True, "遗留锁必须显示 locked=True（旧实现显示 False）"
    assert "probe_lock" in calls


async def test_no_lock_shown_unlocked(make_app, monkeypatch):
    """无锁：cat config 成功 + probe_lock 成功 → locked=False（守卫不误报）。"""
    ns = await make_app()
    await finish_bootstrap(ns)
    await ns.client.put("/api/repos/default", json={"url": "/repo"}, headers=ORIGIN)

    async def fake_probe(verb, **kwargs):
        return ProbeResult(exit_code=0, lines=[])

    async def fake_probe_lock(**kwargs):
        return ProbeResult(exit_code=0, lines=[])

    monkeypatch.setattr(ns.app.state.restic, "probe", fake_probe)
    monkeypatch.setattr(ns.app.state.restic, "probe_lock", fake_probe_lock)

    resp = await ns.client.get("/api/repos/default/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["connected"] is True
    assert body["locked"] is False


async def test_lock_probe_timeout_failsafe_unlocked(make_app, monkeypatch):
    """锁探测超时/截断 → 保守 locked=False（fail-safe，不误报）。"""
    ns = await make_app()
    await finish_bootstrap(ns)
    await ns.client.put("/api/repos/default", json={"url": "/repo"}, headers=ORIGIN)

    async def fake_probe(verb, **kwargs):
        return ProbeResult(exit_code=0, lines=[])

    async def fake_probe_lock(**kwargs):
        return ProbeResult(exit_code=-1, lines=[], truncated=True)

    monkeypatch.setattr(ns.app.state.restic, "probe", fake_probe)
    monkeypatch.setattr(ns.app.state.restic, "probe_lock", fake_probe_lock)

    resp = await ns.client.get("/api/repos/default/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["connected"] is True
    assert body["locked"] is False


async def test_lock_probe_uses_short_polling_timeout(make_app, monkeypatch):
    """E30 是轮询端点：锁探测必须走 REPO_LOCK_PROBE_TIMEOUT_SECONDS（5s），不是 15s 档。"""
    ns = await make_app()
    await finish_bootstrap(ns)
    await ns.client.put("/api/repos/default", json={"url": "/repo"}, headers=ORIGIN)

    seen: dict[str, object] = {}

    async def fake_probe(verb, **kwargs):
        return ProbeResult(exit_code=0, lines=[])

    async def fake_probe_lock(**kwargs):
        seen.update(kwargs)
        return ProbeResult(exit_code=0, lines=[])

    monkeypatch.setattr(ns.app.state.restic, "probe", fake_probe)
    monkeypatch.setattr(ns.app.state.restic, "probe_lock", fake_probe_lock)

    resp = await ns.client.get("/api/repos/default/status")
    assert resp.status_code == 200
    assert seen.get("timeout_seconds") == REPO_LOCK_PROBE_TIMEOUT_SECONDS


async def test_rclone_repo_uses_connectivity_timeout_and_detects_lock(make_app, monkeypatch):
    """rclone 仓库（唯一支持的远端）：锁探测保留且用 15s 连通性档；遗留锁仍显示 locked=True（#12）。"""
    ns = await make_app()
    await finish_bootstrap(ns)
    await ns.client.put("/api/repos/default", json={"url": "rclone:mywebdav:bucket"}, headers=ORIGIN)

    seen: dict[str, object] = {}

    async def fake_probe(verb, **kwargs):
        return ProbeResult(exit_code=0, lines=[])

    async def fake_probe_lock(**kwargs):
        seen.update(kwargs)
        return ProbeResult(exit_code=11, lines=[_LOCK_LINE])

    monkeypatch.setattr(ns.app.state.restic, "probe", fake_probe)
    monkeypatch.setattr(ns.app.state.restic, "probe_lock", fake_probe_lock)

    resp = await ns.client.get("/api/repos/default/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["connected"] is True
    assert body["locked"] is True, "rclone 仓库的遗留锁必须显示"
    assert seen.get("timeout_seconds") == REPO_PROBE_TIMEOUT_SECONDS, (
        "rclone 锁探测必须走 15s 连通性档（5s 对慢远端太紧，易自造锁）"
    )


async def test_unsupported_remote_skips_lock_probe(make_app, monkeypatch):
    """s3:/b2:/sftp:/azure:/gs:/rest: 未支持远端：跳过锁探测（#12——不为它们自造锁）。"""
    ns = await make_app()
    await finish_bootstrap(ns)
    await ns.client.put("/api/repos/default", json={"url": "s3:s3.example.com/bucket"}, headers=ORIGIN)

    calls: list[str] = []

    async def fake_probe(verb, **kwargs):
        calls.append(verb)
        return ProbeResult(exit_code=0, lines=[])

    async def fake_probe_lock(**kwargs):
        calls.append("probe_lock")
        return ProbeResult(exit_code=0, lines=[])

    monkeypatch.setattr(ns.app.state.restic, "probe", fake_probe)
    monkeypatch.setattr(ns.app.state.restic, "probe_lock", fake_probe_lock)

    resp = await ns.client.get("/api/repos/default/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["connected"] is True
    assert body["locked"] is False
    assert calls.count("cat") == 1
    assert "probe_lock" not in calls, "未支持远端不得做锁探测"
    # stats（容量）仍照常执行
    assert "stats" in calls


async def test_lock_probe_assembly_error_failsafe_unlocked(make_app, monkeypatch):
    """锁探测抛装配错误（凭据适配器未注入）→ 保守 locked=False 且仍返 200（该 try 的唯一理由）。"""
    ns = await make_app()
    await finish_bootstrap(ns)
    await ns.client.put("/api/repos/default", json={"url": "/repo"}, headers=ORIGIN)

    async def fake_probe(verb, **kwargs):
        return ProbeResult(exit_code=0, lines=[])

    async def boom(repo_id):
        raise RuntimeError("ResticCmd 未注入凭据来源适配器，无法读取凭据")

    monkeypatch.setattr(ns.app.state.restic, "probe", fake_probe)
    # probe_lock 的 env_extras=await credential_extras(...) 是实参求值，异常在进入
    # probe_lock 之前就抛出（故无需 patch probe_lock 本身）
    monkeypatch.setattr(ns.app.state.restic, "credential_extras", boom)

    resp = await ns.client.get("/api/repos/default/status")
    assert resp.status_code == 200, "锁探测失败不得让状态卡 5xx"
    body = resp.json()
    assert body["connected"] is True
    assert body["locked"] is False


# ---- #13：建锁失败（写权限不足）不是锁残留 ----

_WRITE_DENIED_LINE = (
    "unable to create lock in backend: open /repo/locks/abc-tmp-1: permission denied"
)


async def test_write_denied_repo_not_locked_with_hint(make_app, monkeypatch):
    """只读仓库（cat config 成功 + 建锁失败）→ locked=False 且 last_error 指权限（#13）。"""
    ns = await make_app()
    await finish_bootstrap(ns)
    await ns.client.put("/api/repos/default", json={"url": "/repo"}, headers=ORIGIN)

    async def fake_probe(verb, **kwargs):
        return ProbeResult(exit_code=0, lines=[])

    async def fake_probe_lock(**kwargs):
        # 真机取证：restic 0.19.1 写权限不足时降级为警告并 exit 0 继续无锁运行
        return ProbeResult(exit_code=0, lines=[_WRITE_DENIED_LINE])

    monkeypatch.setattr(ns.app.state.restic, "probe", fake_probe)
    monkeypatch.setattr(ns.app.state.restic, "probe_lock", fake_probe_lock)

    resp = await ns.client.get("/api/repos/default/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["connected"] is True
    assert body["locked"] is False, "建锁失败不是锁残留，不得假阳（#13 核心）"
    assert body["last_error"] and "只读" in body["last_error"], (
        "写权限问题必须给权限方向的 last_error 指引，避免用户误走解锁"
    )


async def test_true_lock_golden_combined_line_still_locked(make_app, monkeypatch):
    """真锁黄金行（unable to create lock + already locked 同行，exit 11）必须仍 locked=True。"""
    ns = await make_app()
    await finish_bootstrap(ns)
    await ns.client.put("/api/repos/default", json={"url": "/repo"}, headers=ORIGIN)

    async def fake_probe(verb, **kwargs):
        return ProbeResult(exit_code=0, lines=[])

    async def fake_probe_lock(**kwargs):
        return ProbeResult(exit_code=11, lines=[
            "unable to create lock in backend: repository is already locked by PID 2229 "
            "on localhost by root (UID 0, GID 0)",
        ])

    monkeypatch.setattr(ns.app.state.restic, "probe", fake_probe)
    monkeypatch.setattr(ns.app.state.restic, "probe_lock", fake_probe_lock)

    resp = await ns.client.get("/api/repos/default/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["locked"] is True, "拆分分类不得劫持真锁判定（#13 回归守卫）"
