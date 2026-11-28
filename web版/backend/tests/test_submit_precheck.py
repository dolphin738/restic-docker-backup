"""票 2 回归：check/forget 提交前统一走前检（自动与手动），backup/restore 不受影响。

验证手段：spy runner 记录 ensure_no_stale_lock 与 JobsRepo.create 的调用顺序，
以及前检抛异常时原任务照常落库（fail-safe）。前检下沉在 submit 内部，故所有提交路径
（调度 _fire_check / maybe_auto_forget / 路由手动）都自动覆盖。
"""

from __future__ import annotations

import contextlib

import pytest
from _test_helpers import make_job_runner_env
from test_state_machine import FakeRestic

from app.constants import DEFAULT_REPO_ID
from app.db.repositories.audit_repo import AuditRepo
from app.db.repositories.job_repo import JobRepo
from app.db.repositories.repo_repo import ReposRepo
from app.services.job_runner import JobRunner
from app.services.parser import OutputParser


class SpyJobRunner(JobRunner):
    """仅记录调用，不改判据：events 里顺序即 behavior。"""

    def __init__(self, *args, **kwargs):  # noqa: ANN002, ANN003
        super().__init__(*args, **kwargs)
        self.events: list[str] = []
        self.precheck_error: Exception | None = None

    async def ensure_no_stale_lock(self, repo_id, detail_out=None):  # noqa: ANN001, ANN202
        self.events.append(f"precheck:{repo_id}")
        if self.precheck_error is not None:
            raise self.precheck_error
        return "skip"

    async def submit(self, job_type, **kwargs):  # noqa: ANN001, ANN202
        self.events.append(f"submit:{job_type}")
        return await super().submit(job_type, **kwargs)


async def _spy_runner(tmp_path):  # noqa: ANN001, ANN202
    db, settings = await make_job_runner_env(tmp_path)
    repos = ReposRepo(db)
    await repos.update(DEFAULT_REPO_ID, url="/repo/default")
    runner = SpyJobRunner(
        db, FakeRestic(), OutputParser(), AuditRepo(db), settings=settings
    )
    jobs = JobRepo(db)
    orig_create = jobs.create

    async def _create(**kwargs):  # noqa: ANN003, ANN202
        runner.events.append("create")
        return await orig_create(**kwargs)

    jobs.create = _create  # type: ignore[method-assign]
    runner._jobs = jobs  # type: ignore[attr-defined]
    return db, runner


async def _settle(runner, db) -> None:  # noqa: ANN001
    """等 submit 起的后台任务落库完再关库，避免 'closed database' 噪音。"""
    tasks = list(getattr(runner, "_tasks", {}).values())
    if tasks:
        import asyncio

        await asyncio.gather(*tasks, return_exceptions=True)
    await db.close()


@pytest.mark.parametrize("job_type", ["check", "forget"])
@pytest.mark.parametrize("trigger", ["scheduled", "manual"])
async def test_check_forget_run_precheck_before_create(
    tmp_path, job_type: str, trigger: str
) -> None:
    """定时/手动 check/forget 提交前都走前检，且在创建任务（拿仓库锁）之前。

    trigger 两值对应验收⑥「手动 check/forget」与调度自动路径：前检下沉在 submit，
    两种触发方式都应命中同一逻辑。关键不变量：前检在 create 之前 → unlock 提交(
    submit("unlock") 拿同一把仓库锁)无不可重入死锁。
    """
    db, runner = await _spy_runner(tmp_path)
    await runner.submit(job_type, repo_id=DEFAULT_REPO_ID, trigger=trigger)
    assert f"precheck:{DEFAULT_REPO_ID}" in runner.events
    assert "create" in runner.events
    assert runner.events.index(f"precheck:{DEFAULT_REPO_ID}") < runner.events.index("create")
    await _settle(runner, db)


@pytest.mark.parametrize("job_type", ["backup", "restore", "unlock"])
async def test_other_job_types_do_not_run_precheck(tmp_path, job_type: str) -> None:
    """backup/restore/unlock 不触发前检（写锁命令仅票 3 被动自愈；unlock 防递归）。"""
    db, runner = await _spy_runner(tmp_path)
    with contextlib.suppress(Exception):  # 提交后校验失败不影响前检断言
        await runner.submit(job_type, repo_id=DEFAULT_REPO_ID, trigger="scheduled")
    assert not any(e.startswith("precheck:") for e in runner.events)
    await _settle(runner, db)


async def test_precheck_failure_does_not_block_submission(tmp_path) -> None:
    """前检抛异常时不阻断原任务提交（fail-safe）。"""
    db, runner = await _spy_runner(tmp_path)
    runner.precheck_error = RuntimeError("probe boom")
    job = await runner.submit("forget", repo_id=DEFAULT_REPO_ID, trigger="scheduled")
    assert job.id
    assert "create" in runner.events
    await _settle(runner, db)
