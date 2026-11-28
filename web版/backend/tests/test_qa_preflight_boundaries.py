"""QA 独立复核：每日校验前置清锁的边界场景（真机 2026-11-25 一败一成）。

不改动源码。用真实 Database / JobRunner / SchedulerService + 离线 restic 替身覆盖
负责人列出的边界场景，验证生产链路：

    scheduler._fire_check → runner.ensure_no_stale_lock → decide_auto_unlock
        → _submit_auto("unlock") → submit("unlock")

另附 S3（凭据零泄漏）与 S6（job.submit / job.finished 审计）不变量核查。
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import pytest
from test_auto_unlock_multirepo import (
    OWN_REPO,
    STALE_80H_LINES,
    LockProbeRestic,
    make_unlock_runner,
    unlock_jobs,
)
from test_check_stale_lock_preflight import _scheduler
from test_lock_info import GOLDEN_LINES

from app.constants import (
    AUDIT_JOB_FINISHED,
    AUDIT_JOB_SUBMIT,
    BEHAVIOR_AUTO_UNLOCK_KEY,
    BEHAVIOR_AUTO_UNLOCK_STALE_HOURS_KEY,
    BEHAVIOR_CHECK_ENABLED_KEY,
    BEHAVIOR_MONTHLY_FULL_ENABLED_KEY,
    DEFAULT_REPO_ID,
    PASSFILE_STATUS_CONFIGURED,
)
from app.services import job_runner as job_runner_mod
from app.services import scheduler as scheduler_module
from app.settings import Settings

_SECRET = "QA_SENTINEL_SECRET_MUST_NOT_LEAK"


def _lock_lines(*, hours: float, host: str = "localhost", pid: int = 2229) -> list[str]:
    """从黄金样本派生一条可解析的 restic 锁原文（指定锁龄 / 主机名 / PID）。"""
    whole = int(hours)
    minutes = int(round((hours - whole) * 60))
    header = GOLDEN_LINES[0].replace("on localhost", f"on {host}").replace(
        "PID 2229", f"PID {pid}"
    )
    return [
        header,
        f"lock was created at 2026-11-21 19:53:12 ({whole}h{minutes}m0s ago)",
        *GOLDEN_LINES[2:],
    ]


def _conditions(monkeypatch: pytest.MonkeyPatch) -> None:
    """钉住 Docker 随机主机名 / PID 已死 / 密码文件已配置，排除测试机环境漂移。"""
    monkeypatch.setattr(job_runner_mod.socket, "gethostname", lambda: "container-abc")
    monkeypatch.setattr(job_runner_mod, "pid_is_alive", lambda _pid: False)
    monkeypatch.setattr(
        job_runner_mod, "passfile_status", lambda *_a, **_k: PASSFILE_STATUS_CONFIGURED
    )
    monkeypatch.setattr(
        scheduler_module, "passfile_status", lambda *_a, **_k: PASSFILE_STATUS_CONFIGURED
    )


# ---------------------------------------------------------------- 阈值语义


@pytest.mark.parametrize("hours", [5.0, 3.0])
async def test_live_pid_never_unlocks_regardless_of_age(
    tmp_path, monkeypatch, hours: float
) -> None:
    """ADR 0006：活 PID（含判活异常 fail-safe）永不解锁，锁龄达标也不放行。

    锁龄仍是兜底 veto 链的一环，但 pid_dead veto 恒挡；skip_reason 的精确分支
    由判据层 test_remote_and_undecidable_pid_locks_always_skip 覆盖。
    死 PID 绕过锁龄见 test_preflight_switch_off_8h_dead_pid_lock_is_unlocked。
    """
    _conditions(monkeypatch)
    monkeypatch.setattr(job_runner_mod, "pid_is_alive", lambda _pid: True)
    fake = LockProbeRestic(locks={DEFAULT_REPO_ID: _lock_lines(hours=hours)})
    db, runner, audit, jobs, config, _ = await make_unlock_runner(tmp_path, fake)
    await config.set(BEHAVIOR_AUTO_UNLOCK_KEY, "1")
    await config.set(BEHAVIOR_AUTO_UNLOCK_STALE_HOURS_KEY, "4")

    outcome = await runner.ensure_no_stale_lock(DEFAULT_REPO_ID)

    assert outcome == "skip"
    assert await unlock_jobs(jobs) == []
    await db.close()


async def test_switch_off_8h_dead_pid_lock_is_unlocked_even_e07_1h(tmp_path, monkeypatch) -> None:
    """ADR 0006：开关 off、8h 死 PID 本机锁直接证据自愈，不看 72h 兜底也不看 E07。

    反例（活 PID 零副作用）由 test_pid_alive_lock_never_unlocked 覆盖。
    """
    _conditions(monkeypatch)
    fake = LockProbeRestic(locks={DEFAULT_REPO_ID: GOLDEN_LINES})
    db, runner, _audit, jobs, config, _ = await make_unlock_runner(tmp_path, fake)
    await config.set(BEHAVIOR_AUTO_UNLOCK_KEY, "0")
    await config.set(BEHAVIOR_AUTO_UNLOCK_STALE_HOURS_KEY, "1")

    outcome = await runner.ensure_no_stale_lock(DEFAULT_REPO_ID)

    assert outcome == "unlock"
    assert [job.repo_id for job in await unlock_jobs(jobs)] == [DEFAULT_REPO_ID]
    await db.close()


async def test_switch_off_80h_lock_conservatively_unlocked(tmp_path, monkeypatch) -> None:
    """开关 off：80h（≥72h）且五道 veto 全过才兜底清锁。"""
    _conditions(monkeypatch)
    fake = LockProbeRestic(locks={DEFAULT_REPO_ID: STALE_80H_LINES})
    db, runner, _audit, jobs, config, _ = await make_unlock_runner(tmp_path, fake)
    await config.set(BEHAVIOR_AUTO_UNLOCK_KEY, "0")

    outcome = await runner.ensure_no_stale_lock(DEFAULT_REPO_ID)

    assert outcome == "unlock"
    assert [job.repo_id for job in await unlock_jobs(jobs)] == [DEFAULT_REPO_ID]
    await db.close()


# ---------------------------------------------------------------- 五道 veto


async def test_named_remote_host_lock_never_unlocked(tmp_path, monkeypatch) -> None:
    """具名他机锁（backup-host）即使锁龄 100h 也不清——环回白名单不得外溢。"""
    _conditions(monkeypatch)
    fake = LockProbeRestic(locks={DEFAULT_REPO_ID: _lock_lines(hours=100, host="backup-host")})
    db, runner, _audit, jobs, _config, _ = await make_unlock_runner(tmp_path, fake)

    outcome = await runner.ensure_no_stale_lock(DEFAULT_REPO_ID)

    assert outcome == "skip"
    assert await unlock_jobs(jobs) == []
    await db.close()


async def test_pid_alive_lock_never_unlocked(tmp_path, monkeypatch) -> None:
    """持锁 PID 仍存活 → veto 未过，绝不清锁（即使锁龄 80h）。"""
    _conditions(monkeypatch)
    monkeypatch.setattr(job_runner_mod, "pid_is_alive", lambda _pid: True)
    fake = LockProbeRestic(locks={DEFAULT_REPO_ID: STALE_80H_LINES})
    db, runner, _audit, jobs, _config, _ = await make_unlock_runner(tmp_path, fake)

    outcome = await runner.ensure_no_stale_lock(DEFAULT_REPO_ID)

    assert outcome == "skip"
    assert await unlock_jobs(jobs) == []
    await db.close()


async def test_only_repo_with_stale_lock_is_cleared(tmp_path, monkeypatch) -> None:
    """两仓库逐仓前置：只有带陈旧锁的默认仓被清，rclone 仓零 unlock 副作用。"""
    _conditions(monkeypatch)
    fake = LockProbeRestic(locks={DEFAULT_REPO_ID: STALE_80H_LINES})
    db, runner, _audit, jobs, _config, _ = await make_unlock_runner(tmp_path, fake)

    default_outcome = await runner.ensure_no_stale_lock(DEFAULT_REPO_ID)
    other_outcome = await runner.ensure_no_stale_lock(OWN_REPO)

    assert default_outcome == "unlock"
    assert other_outcome == "skip"
    assert [job.repo_id for job in await unlock_jobs(jobs)] == [DEFAULT_REPO_ID]
    await db.close()


# ---------------------------------------------------------------- 异常隔离


async def test_probe_exception_does_not_block_check(tmp_path, monkeypatch) -> None:
    """前置探测抛异常时不得阻断 check：两仓 check 均照常提交，零 unlock。"""
    _conditions(monkeypatch)
    fake = LockProbeRestic(probe_errors=(DEFAULT_REPO_ID,))
    db, runner, audit, jobs, config, _ = await make_unlock_runner(tmp_path, fake)
    await config.set(BEHAVIOR_CHECK_ENABLED_KEY, "1")
    await config.set(BEHAVIOR_MONTHLY_FULL_ENABLED_KEY, "1")
    scheduler = _scheduler(runner, db, config, audit, Settings(data_dir=str(tmp_path)), jobs)

    await scheduler._fire_check("full")  # noqa: SLF001

    checks, total = await jobs.list_page(job_type="check")
    assert total == 2
    assert {job.repo_id for job in checks} == {DEFAULT_REPO_ID, OWN_REPO}
    assert await unlock_jobs(jobs) == []
    await db.close()


class _SlowUnlockRestic(LockProbeRestic):
    """在 unlock 的 spawn 阶段可注入延迟，用于逼出前置等待超时分支。"""

    def __init__(self, **kwargs) -> None:  # noqa: ANN003
        super().__init__(**kwargs)
        self.delay_seconds = 0.0
        self.unlock_spawned = asyncio.Event()

    async def spawn(self, argv, log_path, *, env=None):  # noqa: ANN001, ANN202
        if "unlock" in argv:
            self.unlock_spawned.set()
            await asyncio.sleep(self.delay_seconds)
        return await super().spawn(argv, log_path, env=env)


async def test_unlock_wait_timeout_is_logged_and_check_still_submitted(
    tmp_path, monkeypatch, caplog
) -> None:
    """unlock 等待超时不得静默：有 WARNING 留痕；check 仍逐仓提交；unlock 任务不被取消。"""
    _conditions(monkeypatch)
    fake = _SlowUnlockRestic(locks={DEFAULT_REPO_ID: STALE_80H_LINES})
    fake.delay_seconds = 0.4
    db, runner, audit, jobs, config, _ = await make_unlock_runner(tmp_path, fake)
    runner._precheck_unlock_timeout_seconds = 0.05  # noqa: SLF001 - 注入阈值模拟慢 unlock
    await config.set(BEHAVIOR_CHECK_ENABLED_KEY, "1")
    await config.set(BEHAVIOR_MONTHLY_FULL_ENABLED_KEY, "1")
    scheduler = _scheduler(runner, db, config, audit, Settings(data_dir=str(tmp_path)), jobs)
    caplog.set_level(logging.WARNING, logger="app.services.job_runner")

    outcome = await runner.ensure_no_stale_lock(DEFAULT_REPO_ID)

    assert outcome == "unlock"
    assert fake.unlock_spawned.is_set()
    assert "等待超时" in caplog.text  # 不静默

    # 超时后 unlock 仍在后台运行（shield），check 链路不得被前置拖死
    await scheduler._fire_check("full")  # noqa: SLF001
    checks, total = await jobs.list_page(job_type="check")
    assert total == 2
    assert {job.repo_id for job in checks} == {DEFAULT_REPO_ID, OWN_REPO}
    # 残留风险（已在 QA 报告登记）：同仓 unlock 仍后台运行时，check 按 C1 既定互斥
    # 口径落 cancelled（不排队）。此断言只锁「两仓 check 行都在」，不把 cancelled
    # 固化为期望行为——30s 超时窗口属设计权衡，不应在测试里 rubber-stamp。

    # 收尾：等后台 unlock 结束，避免测试进程遗留任务
    unlocks = await unlock_jobs(jobs)
    assert len(unlocks) == 1
    task = runner._tasks.get(unlocks[0].id)  # noqa: SLF001
    if task is not None:
        await task
    await db.close()


# ---------------------------------------------------------------- S3 / S6


async def test_preflight_unlock_audit_s6_s3(tmp_path, monkeypatch) -> None:
    """前置清锁的审计覆盖 job.submit + job.finished（type=unlock），且凭据零泄漏。"""
    _conditions(monkeypatch)
    fake = LockProbeRestic(locks={DEFAULT_REPO_ID: STALE_80H_LINES})
    db, runner, audit, jobs, config, _ = await make_unlock_runner(tmp_path, fake)
    await config.set("cred.default.aws_secret_access_key", _SECRET)

    outcome = await runner.ensure_no_stale_lock(DEFAULT_REPO_ID)
    assert outcome == "unlock"
    unlocks = await unlock_jobs(jobs)
    assert len(unlocks) == 1
    task = runner._tasks.get(unlocks[0].id)  # noqa: SLF001
    if task is not None:
        await task

    submitted, _ = await audit.query(action=AUDIT_JOB_SUBMIT)
    unlock_submits = [row for row in submitted if json.loads(row.detail).get("type") == "unlock"]
    assert len(unlock_submits) == 1
    assert json.loads(unlock_submits[0].detail)["repo_id"] == DEFAULT_REPO_ID

    finished, _ = await audit.query(action=AUDIT_JOB_FINISHED)
    assert any(row.target == unlock_submits[0].target for row in finished)

    for row in [*submitted, *finished]:
        assert _SECRET not in row.detail
    log_text = Path(unlocks[0].log_path).read_text(encoding="utf-8", errors="ignore")
    assert _SECRET not in log_text
    await db.close()
