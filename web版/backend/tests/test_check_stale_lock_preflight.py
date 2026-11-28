"""每日校验前的陈旧锁安全处理回归（真机 2026-11-25 多仓库事故）。

现场：容器重启后默认仓库残留 80h 的 localhost 锁；rclone 仓库无锁；用户只手动
解锁了 rclone 仓库。04:00 月度全量校验逐仓提交，默认仓撞锁 exit=11、rclone 仓
num_errors=0 成功。这里用真实 Database / JobRunner / SchedulerService + 离线
restic 替身复现该场景，覆盖「check 前安全清锁、只清失效锁、不动健康仓」。
"""

from __future__ import annotations

from test_auto_unlock_multirepo import (
    OWN_REPO,
    STALE_80H_LINES,
    LockProbeRestic,
    make_unlock_runner,
    unlock_jobs,
)
from test_lock_info import GOLDEN_LINES

from app.constants import (
    BEHAVIOR_CHECK_ENABLED_KEY,
    BEHAVIOR_MONTHLY_FULL_ENABLED_KEY,
    DEFAULT_REPO_ID,
    PASSFILE_STATUS_CONFIGURED,
)
from app.db.repositories.task_repo import TaskRepo
from app.services import job_runner as job_runner_mod
from app.services import scheduler as scheduler_module
from app.services.retention import RetentionService
from app.services.scheduler import SchedulerService
from app.settings import Settings

_LIVE_LOCK_LINES = [
    STALE_80H_LINES[0].replace("PID 2229", "PID 4242"),
    *STALE_80H_LINES[1:],
]


def _scheduler(runner, db, config, audit, settings, jobs):  # noqa: ANN001
    """用真实仓储装配调度器（与生产 lifespan 同构）。"""
    return SchedulerService(
        TaskRepo(db),
        runner,
        config,
        settings=settings,
        jobs=jobs,
        retention=RetentionService(jobs, config, audit, settings),
    )


async def test_check_preflight_unlocks_only_stale_locked_repo(tmp_path, monkeypatch) -> None:
    """两仓库：默认仓 80h localhost 陈旧锁被安全清理，rclone 仓无锁不被误动。"""
    monkeypatch.setattr(job_runner_mod.socket, "gethostname", lambda: "container-abc")
    monkeypatch.setattr(job_runner_mod, "pid_is_alive", lambda pid: False)  # noqa: ARG005
    monkeypatch.setattr(
        scheduler_module, "passfile_status", lambda *a, **k: PASSFILE_STATUS_CONFIGURED
    )
    monkeypatch.setattr(
        job_runner_mod, "passfile_status", lambda *a, **k: PASSFILE_STATUS_CONFIGURED
    )
    fake = LockProbeRestic(locks={DEFAULT_REPO_ID: STALE_80H_LINES})
    db, runner, audit, jobs, config, _ = await make_unlock_runner(tmp_path, fake)
    await config.set(BEHAVIOR_CHECK_ENABLED_KEY, "1")
    await config.set(BEHAVIOR_MONTHLY_FULL_ENABLED_KEY, "1")
    scheduler = _scheduler(
        runner, db, config, audit, Settings(data_dir=str(tmp_path)), jobs
    )

    await scheduler._fire_check("full")  # noqa: SLF001

    assert set(fake.probe_calls) == {DEFAULT_REPO_ID, OWN_REPO}
    unlocked = await unlock_jobs(jobs)
    assert [job.repo_id for job in unlocked] == [DEFAULT_REPO_ID]
    for job in unlocked:
        task = runner._tasks.get(job.id)  # noqa: SLF001
        if task is not None:
            await task
    checks, total = await jobs.list_page(job_type="check")
    assert total == 2
    assert {job.repo_id for job in checks} == {DEFAULT_REPO_ID, OWN_REPO}
    for job in checks:
        task = runner._tasks.get(job.id)  # noqa: SLF001
        if task is not None:
            await task
    await db.close()


async def test_check_preflight_never_unlocks_live_lock(tmp_path, monkeypatch) -> None:
    """持锁 PID 仍存活 → 五道 veto 之一未过，不解锁，check 照常提交。"""
    monkeypatch.setattr(job_runner_mod.socket, "gethostname", lambda: "container-abc")
    monkeypatch.setattr(job_runner_mod, "pid_is_alive", lambda pid: True)  # noqa: ARG005
    monkeypatch.setattr(
        scheduler_module, "passfile_status", lambda *a, **k: PASSFILE_STATUS_CONFIGURED
    )
    monkeypatch.setattr(
        job_runner_mod, "passfile_status", lambda *a, **k: PASSFILE_STATUS_CONFIGURED
    )
    fake = LockProbeRestic(locks={DEFAULT_REPO_ID: _LIVE_LOCK_LINES})
    db, runner, audit, jobs, config, _ = await make_unlock_runner(tmp_path, fake)
    await config.set(BEHAVIOR_CHECK_ENABLED_KEY, "1")
    await config.set(BEHAVIOR_MONTHLY_FULL_ENABLED_KEY, "1")
    scheduler = _scheduler(
        runner, db, config, audit, Settings(data_dir=str(tmp_path)), jobs
    )

    await scheduler._fire_check("full")  # noqa: SLF001

    assert await unlock_jobs(jobs) == []
    checks, total = await jobs.list_page(job_type="check")
    assert total == 2
    await db.close()


async def test_preflight_switch_off_8h_dead_pid_lock_is_unlocked(tmp_path, monkeypatch) -> None:
    """ADR 0006：开关 off、8h36m 本机锁 PID 已死 → 直接证据判陈旧，前置清锁。

    这正是原事故场景：12h 级死 PID 残留锁不再被 72h 兜底阈值挡住。
    """
    monkeypatch.setattr(job_runner_mod.socket, "gethostname", lambda: "container-abc")
    monkeypatch.setattr(job_runner_mod, "pid_is_alive", lambda pid: False)  # noqa: ARG005
    monkeypatch.setattr(
        job_runner_mod, "passfile_status", lambda *a, **k: PASSFILE_STATUS_CONFIGURED
    )
    fake = LockProbeRestic(locks={DEFAULT_REPO_ID: GOLDEN_LINES})  # 8h36m
    db, runner, _audit, jobs, _config, _ = await make_unlock_runner(tmp_path, fake)

    detail: dict[str, object] = {}
    outcome = await runner.ensure_no_stale_lock(DEFAULT_REPO_ID, detail_out=detail)

    assert outcome == "unlock"
    assert detail["decision"] == "unlock"
    assert detail["skip_reason"] is None
    assert [job.repo_id for job in await unlock_jobs(jobs)] == [DEFAULT_REPO_ID]
    await db.close()


async def test_preflight_detail_out_surfaces_skip_reason(tmp_path, monkeypatch) -> None:
    """前检 detail_out 让上游拿到判定与 skip_reason（票 1 验收项；含 ACTIVE_JOB 分支）。"""
    monkeypatch.setattr(job_runner_mod.socket, "gethostname", lambda: "container-abc")
    monkeypatch.setattr(job_runner_mod, "pid_is_alive", lambda pid: False)  # noqa: ARG005
    monkeypatch.setattr(
        job_runner_mod, "passfile_status", lambda *a, **k: PASSFILE_STATUS_CONFIGURED
    )
    fake = LockProbeRestic(locks={DEFAULT_REPO_ID: GOLDEN_LINES})
    db, runner, _audit, jobs, _config, _ = await make_unlock_runner(tmp_path, fake)
    # 直接钉住「同仓有活跃任务」→ ACTIVE_JOB veto，该原因必须经 detail_out 冒泡
    async def _one_active(_repo_id: str):  # noqa: ANN202
        return [object()]

    monkeypatch.setattr(runner._jobs, "list_active", _one_active)  # noqa: SLF001

    detail: dict[str, object] = {}
    outcome = await runner.ensure_no_stale_lock(DEFAULT_REPO_ID, detail_out=detail)

    assert outcome == "skip"
    assert detail["decision"] == "skip"
    assert detail["skip_reason"] == "active_job"
    assert await unlock_jobs(jobs) == []
    await db.close()


async def test_preflight_switch_off_80h_lock_is_unlocked(tmp_path, monkeypatch) -> None:
    """owner 裁决 A：开关 off 但锁龄 80h（≥72h）且五道 veto 全过 → 前置清锁。"""
    monkeypatch.setattr(job_runner_mod.socket, "gethostname", lambda: "container-abc")
    monkeypatch.setattr(job_runner_mod, "pid_is_alive", lambda pid: False)  # noqa: ARG005
    monkeypatch.setattr(
        job_runner_mod, "passfile_status", lambda *a, **k: PASSFILE_STATUS_CONFIGURED
    )
    fake = LockProbeRestic(locks={DEFAULT_REPO_ID: STALE_80H_LINES})
    db, runner, _audit, jobs, _config, _ = await make_unlock_runner(tmp_path, fake)

    outcome = await runner.ensure_no_stale_lock(DEFAULT_REPO_ID)

    assert outcome == "unlock"
    assert [job.repo_id for job in await unlock_jobs(jobs)] == [DEFAULT_REPO_ID]
    await db.close()
