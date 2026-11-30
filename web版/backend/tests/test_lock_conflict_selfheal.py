"""票 3 回归：锁冲突失败终态自愈 + 恰好一次重试（不循环、无凭据泄漏）。

公开 seam：submit → _run → 终态自愈（ensure_no_stale_lock → 重新 submit 带标记的同参 job）。
用可控 restic 替身让 backup 撞锁 exit 11、unlock 清锁后成功。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from _test_helpers import make_job_runner_env
from test_lock_info import GOLDEN_LINES
from test_state_machine import FakeProcess, FakeRestic

from app.constants import (
    AUDIT_AUTO_UNLOCK_ASSESS,
    DEFAULT_REPO_ID,
    PASSFILE_STATUS_CONFIGURED,
)
from app.db.repositories.audit_repo import AuditRepo
from app.db.repositories.job_repo import JobRepo
from app.db.repositories.repo_repo import ReposRepo
from app.services import job_runner as jr
from app.services.job_runner import JobRunner
from app.services.parser import OutputParser

# 含 "unable to create lock ... PID 2229 on localhost" → failure_kind=LOCKED
LOCK_LINES = GOLDEN_LINES
_SECRET = "SELFHEAL_SENTINEL_MUST_NOT_LEAK"


class SelfHealRestic(FakeRestic):
    """锁冲突替身：backup 撞锁 exit 11；unlock 清锁；probe_lock 反映锁态。"""

    def __init__(self, *, unlock_succeeds: bool = True, backup_always_fails: bool = False):
        super().__init__(lines=[])
        self.lock_present = True
        self.unlock_succeeds = unlock_succeeds
        self.backup_always_fails = backup_always_fails
        self.unlock_calls = 0
        self.backup_calls = 0

    def build(self, verb, *, args, env_extras=None):  # noqa: ANN001, ANN202
        return ["restic-fake", verb]

    def build_env(self, *, repo_url, repo_id="default", env_extras=None):  # noqa: ANN001, ANN202
        return {}

    async def probe_lock(  # noqa: ANN001, ANN202
        self, *, repo_url, repo_id="default", env_extras=None, timeout_seconds=None
    ):
        if self.lock_present:
            return SimpleNamespace(exit_code=11, lines=list(LOCK_LINES), truncated=False)
        return SimpleNamespace(exit_code=0, lines=[], truncated=False)

    async def spawn(self, argv, log_path, *, env=None):  # noqa: ANN001, ANN202
        verb = argv[1] if len(argv) > 1 else ""
        if verb == "unlock":
            self.unlock_calls += 1
            if self.unlock_succeeds:
                self.lock_present = False
            return FakeProcess(["unlock ok"], Path(log_path), 0)
        self.backup_calls += 1
        if self.backup_always_fails or self.lock_present:
            return FakeProcess(list(LOCK_LINES), Path(log_path), 11)
        return FakeProcess(["backup ok"], Path(log_path), 0)


class SpyRunner(JobRunner):
    """记录 submit 的 (job_type, params)，用于断言「恰好一次重试」与标记。"""

    def __init__(self, *args, **kwargs):  # noqa: ANN002, ANN003
        super().__init__(*args, **kwargs)
        self.submit_calls: list[tuple[str, dict]] = []

    async def submit(self, job_type, **kwargs):  # noqa: ANN001, ANN202
        self.submit_calls.append((job_type, dict(kwargs.get("params") or {})))
        return await super().submit(job_type, **kwargs)


async def _setup(tmp_path, monkeypatch: pytest.MonkeyPatch, fake: SelfHealRestic):  # noqa: ANN001
    monkeypatch.setattr(jr, "pid_is_alive", lambda pid: False)  # noqa: ARG005 - 死 PID 直接证据
    monkeypatch.setattr(jr.socket, "gethostname", lambda: "container-abc")
    monkeypatch.setattr(jr, "passfile_status", lambda *a, **k: PASSFILE_STATUS_CONFIGURED)
    db, settings = await make_job_runner_env(tmp_path)
    repos = ReposRepo(db)
    await repos.update(DEFAULT_REPO_ID, url="/repo/default")
    audit = AuditRepo(db)
    runner = SpyRunner(db, fake, OutputParser(), audit, settings=settings)
    jobs = JobRepo(db)
    return db, runner, jobs, audit


async def _settle(runner: SpyRunner) -> None:
    """反复收口后台任务（自愈会在原任务末尾再 submit 一个）。"""
    for _ in range(5):
        tasks = [t for t in runner._tasks.values() if not t.done()]  # noqa: SLF001
        if not tasks:
            break
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.sleep(0)


async def test_lock_conflict_selfheals_and_retries_once(tmp_path, monkeypatch) -> None:
    """锁冲突失败 → 清锁成功 → 恰好重试一次且带标记 → 重试成功。"""
    fake = SelfHealRestic()
    db, runner, jobs, _audit = await _setup(tmp_path, monkeypatch, fake)
    await runner.submit(
        "backup", repo_id=DEFAULT_REPO_ID, trigger="scheduled",
        params={"sources": ["/sources/data"]},
    )
    await _settle(runner)

    backup_params = [p for t, p in runner.submit_calls if t == "backup"]
    assert len(backup_params) == 2  # 原任务 + 恰好一次重试
    assert backup_params[1].get("_self_heal_retry") == 1
    assert fake.unlock_calls == 1
    rows, total = await jobs.list_page(job_type="backup")
    assert total == 2
    # 原任务撞锁失败(exit 11)，重试任务成功(exit 0)——终态历史两者都在
    assert any(r.exit_code == 11 for r in rows)
    assert any(r.exit_code == 0 for r in rows)
    await db.close()


async def test_selfheal_failure_means_zero_retry(tmp_path, monkeypatch) -> None:
    """清锁未成功（unlock 后锁仍在）→ 零重试，只记评估审计。"""
    fake = SelfHealRestic(unlock_succeeds=False)
    db, runner, _jobs, audit = await _setup(tmp_path, monkeypatch, fake)
    await runner.submit(
        "backup", repo_id=DEFAULT_REPO_ID, trigger="scheduled",
        params={"sources": ["/sources/data"]},
    )
    await _settle(runner)

    backup_params = [p for t, p in runner.submit_calls if t == "backup"]
    assert len(backup_params) == 1  # 零重试
    rows, _total = await audit.query(action=AUDIT_AUTO_UNLOCK_ASSESS)
    assert rows  # 评估审计有留痕
    await db.close()


async def test_no_retry_loop_on_second_lock_conflict(tmp_path, monkeypatch) -> None:
    """重试任务（带标记）再撞锁 → 不再自愈、不循环。"""
    fake = SelfHealRestic(backup_always_fails=True)
    db, runner, _jobs, _audit = await _setup(tmp_path, monkeypatch, fake)
    await runner.submit(
        "backup", repo_id=DEFAULT_REPO_ID, trigger="scheduled",
        params={"sources": ["/sources/data"]},
    )
    await _settle(runner)

    backup_params = [p for t, p in runner.submit_calls if t == "backup"]
    assert len(backup_params) == 2  # 只重试一次，第二次失败不再触发
    assert fake.unlock_calls == 1  # unlock 只提交一次
    await db.close()


async def test_selfheal_audit_detail_has_lock_metadata_no_credentials(tmp_path, monkeypatch) -> None:
    """评估审计 detail 含 lock 元数据与 skip_reason；真实凭据注入也不泄漏。"""
    fake = SelfHealRestic()
    db, runner, _jobs, audit = await _setup(tmp_path, monkeypatch, fake)
    # 把哨兵值真的注入凭据产物（passfile 路径返回内容含它），S3 若有泄漏必然写进 detail
    monkeypatch.setattr(
        jr, "load_credentials",
        lambda *a, **k: asyncio.sleep(0, result={"RESTIC_PASSWORD": _SECRET}),  # noqa: ARG005
    )
    await runner.submit(
        "backup", repo_id=DEFAULT_REPO_ID, trigger="scheduled",
        params={"sources": ["/sources/data"]},
    )
    await _settle(runner)

    rows, _total = await audit.query(action=AUDIT_AUTO_UNLOCK_ASSESS)
    assert rows
    detail = json.loads(rows[0].detail)
    assert "lock" in detail
    assert "pid" in detail["lock"]
    assert "skip_reason" in detail
    for row in rows:
        assert _SECRET not in (row.detail or "")  # 真注入后仍不泄漏
    await db.close()
