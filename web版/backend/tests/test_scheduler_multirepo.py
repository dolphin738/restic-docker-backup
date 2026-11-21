"""R-023 调度多仓库回归：备份任务的 cron 触发器/启动补跑必须覆盖全部仓库。

取证背景（真机 docker）：任务 id=2 建在自建仓库 ``r261119-048e6n``，任务卡片
显示「下次执行时间」，但整晚只有 ``maintenance-sessions`` 触发，``_fire_backup``
从未执行。根因是 ``SchedulerService.reload`` / ``catchup_on_startup`` 调用的
``TaskRepo.list_all()`` 原缺省 ``repo_id='default'``（现已改必填），只挂载默认仓库任务。

「卡片有下次执行时间」不能证明触发器已挂载：``next_fire_time`` 是同步推导
（拿到 task 对象后独立建 CronTrigger），与 APScheduler jobstore 无关。本文件
因此**双重断言**：真实 jobstore 中的 ``backup-task-<id>`` + 从该 job 直接触发
后的 submit 仓库归属，而不是只看 next_fire_time。
"""

from __future__ import annotations

from test_scheduler import (
    FIXED_NOW,
    _backup_job_ids,
    _backup_jobs,
    _make_fixed_datetime,
    await_job,
    create_task,
    insert_success_job,
    make_scheduler,
)

from app.constants import DEFAULT_REPO_ID
from app.db.repositories.repo_repo import ReposRepo
from app.db.repositories.task_repo import TaskRepo
from app.services import scheduler as scheduler_mod

OWN_REPO = "r261119-048e6n"
OWN_URL = "/repo/r261119-048e6n"


async def _seed_own_repo(db) -> None:
    """在真实 repos 表插入自建仓库（Task.repo_id 有外键，必须先建仓库）。"""
    repos = ReposRepo(db)
    if not await repos.exists(OWN_REPO):
        await repos.create(OWN_REPO, "自建仓库", url=OWN_URL)


async def _own_task(db, task_repo: TaskRepo, *, cron: str = "0 3 * * *", enabled: int = 1) -> object:
    """在自建仓库建任务；默认仓库保持零任务（负控前后都断言）。"""
    await _seed_own_repo(db)
    return await create_task(
        task_repo,
        "自建仓库每日备份",
        repo_id=OWN_REPO,
        cron=cron,
        enabled=enabled,
    )


async def test_reload_mounts_non_default_repo_task_and_fire_submits_to_it(tmp_path):
    """自建仓库 cron 任务在 reload 后真实挂载，且 job 触发提交落到该仓库。

    负控：默认仓库无任何任务——修复前 ``list_all()`` 只查 default，jobstore
    必然为空；修复后通过 ``list_all_repos`` 拿到任务并挂 ``backup-task-<id>``。
    """
    db, scheduler, task_repo, _, config_repo, runner = await make_scheduler(tmp_path)
    task = await _own_task(db, task_repo)
    assert await task_repo.list_all(DEFAULT_REPO_ID) == []  # default 仓库零任务（负控）
    assert task.repo_id == OWN_REPO

    await scheduler.reload()

    job_id = f"backup-task-{task.id}"
    assert _backup_job_ids(scheduler) == {job_id}
    job = _backup_jobs(scheduler)[0]
    assert job.id == job_id
    assert job.args == (task.id,)
    assert job.func == scheduler._fire_backup  # noqa: SLF001

    # 从真实挂载的 job 走完整触发链：_fire_backup → _submit → runner.submit。
    await config_repo.set("schedule.jitter", "0")  # 去掉随机睡眠，保持确定性
    submitted: list[dict] = []
    created_jobs: list[object] = []
    original_submit = runner.submit

    async def recording_submit(job_type, **kwargs):  # noqa: ANN001, ANN202
        submitted.append({"job_type": job_type, **kwargs})
        created = await original_submit(job_type, **kwargs)
        created_jobs.append(created)
        return created

    runner.submit = recording_submit
    mounted = next(item for item in scheduler._scheduler.get_jobs() if item.id == job_id)  # noqa: SLF001
    await mounted.func(*mounted.args)

    assert submitted == [
        {"job_type": "backup", "repo_id": OWN_REPO, "task_id": task.id, "trigger": "scheduled"}
    ]
    current = await task_repo.get(task.id)
    assert current is not None and current.last_run_at is not None  # 先记账后执行
    await await_job(runner, created_jobs[0].id)  # type: ignore[attr-defined]
    await db.close()


async def test_reload_keeps_default_and_non_default_repo_tasks(tmp_path):
    """两个仓库各有 cron 任务时，reload 挂载两个 job（job id 按全局 task.id 不冲突）。"""
    db, scheduler, task_repo, _, _, _ = await make_scheduler(tmp_path)
    await _seed_own_repo(db)
    default_task = await create_task(task_repo, "默认仓库任务", cron="0 4 * * *")
    own_task = await create_task(task_repo, "自建仓库任务", repo_id=OWN_REPO, cron="0 3 * * *")

    await scheduler.reload()

    assert _backup_job_ids(scheduler) == {
        f"backup-task-{default_task.id}",
        f"backup-task-{own_task.id}",
    }
    assert default_task.id != own_task.id  # SQLite INTEGER PRIMARY KEY 全局自增
    await db.close()


async def test_reload_does_not_mount_task_without_cron_in_non_default_repo(tmp_path):
    """负控：自建仓库「仅手动」任务不因修复而被误挂触发器。"""
    db, scheduler, task_repo, _, _, _ = await make_scheduler(tmp_path)
    task = await _own_task(db, task_repo, cron=None)

    await scheduler.reload()

    assert _backup_job_ids(scheduler) == set()
    assert scheduler.next_fire_time(await task_repo.get(task.id)) is None  # type: ignore[arg-type]
    await db.close()


async def test_catchup_on_startup_covers_non_default_repo_task(tmp_path, monkeypatch):
    """启动补跑必须覆盖自建仓库任务：冻结点已过 → 落 scheduled backup + repo_id 正确。"""
    db, scheduler, task_repo, job_repo, _, runner = await make_scheduler(tmp_path)
    task = await _own_task(db, task_repo, cron="0 3 * * *")  # 冻结在 12:00，03:00 已过
    assert await task_repo.list_all(DEFAULT_REPO_ID) == []  # 默认仓库零任务
    monkeypatch.setattr(scheduler_mod, "datetime", _make_fixed_datetime(FIXED_NOW))

    await scheduler.catchup_on_startup()

    jobs, total = await job_repo.list_page(task_id=task.id)
    assert total == 1
    assert jobs[0].trigger == "scheduled"
    assert jobs[0].repo_id == OWN_REPO
    await await_job(runner, jobs[0].id)
    await db.close()


async def test_catchup_skips_non_default_repo_task_when_already_succeeded(tmp_path, monkeypatch):
    """负控：自建仓库任务当天已有成功 backup → 不补跑（判据不受仓库过滤影响）。"""
    db, scheduler, task_repo, job_repo, _, _ = await make_scheduler(tmp_path)
    task = await _own_task(db, task_repo, cron="0 3 * * *")
    await insert_success_job(job_repo, "job-own-ok-today", task.id, "2026-10-13T03:30:00Z")
    monkeypatch.setattr(scheduler_mod, "datetime", _make_fixed_datetime(FIXED_NOW))

    await scheduler.catchup_on_startup()

    assert (await job_repo.list_page(task_id=task.id))[1] == 1
    await db.close()
