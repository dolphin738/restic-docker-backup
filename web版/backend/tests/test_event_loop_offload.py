"""L1–L6「同步阻塞点清理 + loop lag 观测」回归护栏。

依据：《架构评估-应用架构与持久化选型-2026-11-10》§7.1、决策备忘录
2026-11-13 §6.2 / §6.2.1。A③ 原档（TaskGroup / 执行器隔离）已撤销，本批只做
「把仍在事件循环里的同步点位搬进线程」+「让 lag 第一次可观测」。

护栏分三层（**反向断言不可省**）：

1. 观测本身可信：注入 200 ms 真同步阻塞时采样器必须测到——否则「lag 很小」可能
   只是采样失灵，不是修好了；
2. 真实路径行为门：E74 / E02 在注入同样的同步阻塞时，循环 lag 仍 < 20 ms，而
   端到端确实慢了 ≥200 ms（证明同步段在线程里，而不是恰好没走到）；
3. 字节闭环（L2）：E69 下载字节 == ``canonical_json(pack)`` == 暂存字节，
   ``sha256`` 与 ``pack_sha256`` / E73 回执对齐。旧实现 ``json.dumps(indent=1)``
   另发一份字节，是「下载文件与指纹对不上」的真缺陷，不只是重复劳动。
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import sys
import time

import pytest
from conftest import NEW_PASSWORD, ORIGIN, finish_bootstrap

from app.services.loop_lag import LoopLagSampler
from app.services.metrics import MetricsSnapshot, render_prometheus
from app.services.pack_v3 import canonical_json

PASSWORD = "Str0ngSitePass1"
_BLOCK_SECONDS = 0.2
_LAG_BUDGET_SECONDS = 0.02  # 与备忘录 §4.1「lag p99 < 10 ms」同量级，留一倍抖动余量


def _sampler() -> LoopLagSampler:
    """CI 用 10 ms 采样（比生产 100 ms 灵敏），200 点窗口足够包住一次调用。"""
    return LoopLagSampler(interval=0.01, window=200)


def _slow_down(func):
    """在真实函数前塞一段同步阻塞：验证「阻塞存在、但不在循环里」。"""

    def wrapped(*args, **kwargs):
        time.sleep(_BLOCK_SECONDS)
        return func(*args, **kwargs)

    return wrapped


# ---------------------------------------------------------------- 1 采样器本身


def test_sampler_percentiles_and_empty_window():
    """分位数口径 + 无样本回 -1（与 metrics 既有「无历史为 -1」一致）。"""
    sampler = _sampler()
    empty = sampler.snapshot()
    assert empty.samples == 0
    assert (empty.p50, empty.p99, empty.maximum) == (-1.0, -1.0, -1.0)
    assert not empty.available

    for i in range(1, 101):
        sampler.record(i / 1000.0)
    snap = sampler.snapshot()
    assert snap.samples == 100
    # nearest-rank：p50 = ceil(0.5*100)-1 → 第 50 个点；p99 → 第 99 个点
    assert snap.p50 == pytest.approx(0.05)
    assert snap.p99 == pytest.approx(0.099)
    assert snap.maximum == pytest.approx(0.1)
    assert snap.available

    sampler.reset()
    assert sampler.snapshot().samples == 0


@pytest.mark.asyncio
async def test_sampler_detects_injected_sync_block():
    """**反向断言**：真同步阻塞必须被测到（否则下面的 lag 断言没有意义）。"""
    sampler = _sampler()
    sampler.start()
    try:
        await asyncio.sleep(0.03)
        time.sleep(_BLOCK_SECONDS)  # 压住整条事件循环，采样 task 也被拖住
        await asyncio.sleep(0.03)
    finally:
        await sampler.stop()
    assert sampler.snapshot().maximum >= _BLOCK_SECONDS - 0.05


def test_metrics_exposes_lag_family():
    """L4：三个分位 + 样本数挂已有 /api/metrics，HELP/TYPE 不重复。"""
    snapshot = MetricsSnapshot(
        backup_jobs_by_status={},
        backup_success_ratio=None,
        last_backup=None,
        last_backup_success_at=None,
        jobs_active=0,
    )
    text = render_prometheus(snapshot)
    assert 'restic_web_event_loop_lag_seconds{quantile="0.5"}' in text
    assert 'restic_web_event_loop_lag_seconds{quantile="0.99"}' in text
    assert 'restic_web_event_loop_lag_seconds{quantile="max"}' in text
    assert "restic_web_event_loop_lag_samples" in text
    assert text.count("# TYPE restic_web_event_loop_lag_seconds gauge") == 1


# ---------------------------------------------------------------- 2 L2 下载字节闭环


@pytest.mark.asyncio
async def test_export_download_bytes_are_canonical(make_app):
    """下载字节 = canonical_json(pack) = 暂存字节；sha256 与 pack_sha256 对齐。"""
    ns = await make_app({"RESTIC_BINARY": sys.executable})
    await finish_bootstrap(ns)
    resp = await ns.client.post(
        "/api/site-backup/export", json={"password": PASSWORD}, headers=ORIGIN
    )
    assert resp.status_code == 200, resp.text
    pack = resp.json()
    assert resp.content == canonical_json(pack)
    assert b"\n" not in resp.content  # 旧 indent=1 会带大量装饰换行

    staged = await ns.client.post(
        "/api/site-backup/packs", json={"pack": pack}, headers=ORIGIN
    )
    assert staged.status_code == 200, staged.text
    assert staged.json()["sha256"] == hashlib.sha256(resp.content).hexdigest()


# ---------------------------------------------------------------- 3 L1 E74 行为门


@pytest.mark.asyncio
async def test_plan_open_pack_runs_outside_event_loop(make_app, monkeypatch):
    """L1：预检的 KDF + 读包 + 解 meta 整段不在事件循环上。

    与导出侧 E69 是同一把 Argon2id KDF；此前 ``site_restore_plan.py:24`` 还写着
    「由路由层统一 offload」的假注释，实际路由直接 await，133.8 ms 全压在循环上。
    """
    from app.services import site_restore, site_restore_plan

    ns = await make_app({"RESTIC_BINARY": sys.executable})
    await finish_bootstrap(ns)
    report = await site_restore.export_site_pack(ns.app, PASSWORD)
    staged = await ns.client.post(
        "/api/site-backup/packs", json={"pack": report.pack}, headers=ORIGIN
    )
    assert staged.status_code == 200, staged.text
    pack_id = staged.json()["pack_id"]

    monkeypatch.setattr(
        site_restore_plan, "open_pack", _slow_down(site_restore_plan.open_pack)
    )

    sampler = _sampler()
    sampler.start()
    started = time.monotonic()
    try:
        resp = await ns.client.post(
            "/api/site-backup/plan",
            json={"pack_id": pack_id, "password": PASSWORD},
            headers=ORIGIN,
        )
        await asyncio.sleep(0.03)
    finally:
        await sampler.stop()
    elapsed = time.monotonic() - started

    assert resp.status_code == 200, resp.text
    assert elapsed >= _BLOCK_SECONDS, "注入的同步阻塞没被执行，测试本身失效"
    assert sampler.snapshot().maximum < _LAG_BUDGET_SECONDS

    # 返回体形状与指纹不受 offload 影响（L1 要求逐字节不变）
    body = resp.json()
    assert {"plan_fingerprint", "pack_sha256", "confirm_level", "selected"} <= set(body)
    assert body["pack_sha256"] == report.pack_sha256
    assert body["pack_sha256"] == hashlib.sha256(report.raw).hexdigest()


# ---------------------------------------------------------------- 4 L3 E02 行为门


@pytest.mark.asyncio
async def test_login_verify_runs_outside_event_loop(make_app, monkeypatch):
    """L3：登录 Argon2 verify（实测 57.4 ms）整段在线程里。"""
    from app.auth import password as password_mod

    ns = await make_app({"RESTIC_BINARY": sys.executable})
    await finish_bootstrap(ns)
    monkeypatch.setattr(
        password_mod, "verify_password", _slow_down(password_mod.verify_password)
    )

    sampler = _sampler()
    sampler.start()
    started = time.monotonic()
    try:
        resp = await ns.client.post(
            "/api/auth/login", json={"password": NEW_PASSWORD}, headers=ORIGIN
        )
        await asyncio.sleep(0.03)
    finally:
        await sampler.stop()
    elapsed = time.monotonic() - started

    assert resp.status_code == 200, resp.text
    assert elapsed >= _BLOCK_SECONDS, "注入的同步阻塞没被执行，测试本身失效"
    assert sampler.snapshot().maximum < _LAG_BUDGET_SECONDS


# ---------------------------------------------------------------- 5 L5/L6 回退护栏


def test_l5_l6_offload_guards():
    """L5/L6：apply 解密与 SSE 重连扫描仍走 ``to_thread``（防后人回退）。

    这两处走完整生产路径成本高（apply 需要四道复核 + 恢复点、SSE 需要终态作业），
    故用源码级纪律断言守住调用点，行为正确性由全量既有测试（1635+）覆盖。
    """
    from app.services import site_restore_apply, sse

    apply_src = inspect.getsource(site_restore_apply.apply_site_restore)
    assert "asyncio.to_thread(" in apply_src
    assert "decrypt_blocks" in apply_src
    stream_src = inspect.getsource(sse.SseChannel.stream)
    assert "asyncio.to_thread(_scan_offset" in stream_src
    # L6 的扫描是纯函数、缓存写回留在循环线程，避免跨线程改 dict
    assert "_offset_cache[" in stream_src
    assert inspect.getsource(sse._scan_offset).startswith("def _scan_offset(")
