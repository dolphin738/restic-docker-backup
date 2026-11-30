"""启动期自动解锁的多仓编排回归：全仓覆盖 / 开关零回归 / 异常隔离 / 阈值来自 E07。

用真实 Database / ReposRepo / ConfigRepo / AuditRepo + 离线 restic 替身，
确保「每仓一次探测、一条 assess 审计」在多仓库下逐条成立。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from test_lock_info import GOLDEN_LINES
from test_state_machine import FakeRestic, await_job

from app.constants import (
    AUDIT_AUTO_UNLOCK_ASSESS,
    BEHAVIOR_AUTO_UNLOCK_KEY,
    BEHAVIOR_AUTO_UNLOCK_STALE_HOURS_KEY,
    DEFAULT_REPO_ID,
    REPO_PROBE_TIMEOUT_SECONDS,
)
from app.db.database import Database
from app.db.repositories.audit_repo import AuditRepo
from app.db.repositories.config_repo import ConfigRepo
from app.db.repositories.job_repo import JobRepo
from app.db.repositories.repo_repo import ReposRepo
from app.services import job_runner as job_runner_mod
from app.services.job_runner import JobRunner
from app.services.parser import OutputParser
from app.services.restic import ResticCmd
from app.settings import Settings

OWN_REPO = "r261119-048e6n"
THIRD_REPO = "backup-archive-b"


class LockProbeRestic(FakeRestic):
    """FakeRestic 扩展：分离 cat config（初始化判定）与 snapshots（锁探测）。"""

    def __init__(
        self,
        *,
        locks: dict[str, list[str]] | None = None,
        not_initialized: tuple[str, ...] = (),
        probe_errors: tuple[str, ...] = (),
    ) -> None:
        super().__init__(lines=[])
        self.locks = dict(locks or {})
        self.not_initialized = set(not_initialized)
        self.probe_errors = set(probe_errors)
        self.probe_calls: list[str] = []
        self.cat_calls: list[str] = []

    def build(self, verb, *, args, env_extras=None):  # noqa: ANN001, ANN202
        return ["restic-fake", verb]

    def build_env(self, *, repo_url, repo_id="default", env_extras=None):  # noqa: ANN001, ANN202
        return {"FAKE_REPO_URL": repo_url, "FAKE_REPO_ID": repo_id}

    async def run_json(self, argv, *, env, timeout_seconds, max_lines=200_000):  # noqa: ANN001, ANN202
        repo_id = env.get("FAKE_REPO_ID", "default")
        self.cat_calls.append(repo_id)
        if repo_id in self.not_initialized:
            return SimpleNamespace(
                exit_code=1, lines=["unable to open config file"], truncated=False
            )
        return SimpleNamespace(exit_code=0, lines=[], truncated=False)

    async def probe_lock(  # noqa: ANN001, ANN202
        self, *, repo_url, repo_id="default", env_extras=None, timeout_seconds=None
    ):
        self.probe_calls.append(repo_id)
        if repo_id in self.probe_errors:
            raise RuntimeError("probe boom")
        lines = self.locks.get(repo_id)
        if lines is None:
            return SimpleNamespace(exit_code=0, lines=[], truncated=False)
        return SimpleNamespace(exit_code=11, lines=list(lines), truncated=False)


async def make_unlock_runner(
    tmp_path, fake: LockProbeRestic, *, extra_repos: tuple[str, ...] = ()
):
    """装配真实多仓 DB + 离线 runner 的测试基座。"""
    db = Database(tmp_path / "unlock.db")
    await db.connect()
    settings = Settings(data_dir=str(tmp_path))
    settings.jobs_dir.mkdir(parents=True, exist_ok=True)
    audit = AuditRepo(db)
    runner = JobRunner(
        db, fake, OutputParser(), audit, settings=settings  # type: ignore[arg-type]
    )
    repos = ReposRepo(db)
    await repos.update(DEFAULT_REPO_ID, url="/repo/default")
    await repos.create(OWN_REPO, "自建仓库", url="/repo/own")
    for repo_id in extra_repos:
        await repos.create(repo_id, f"仓库 {repo_id}", url=f"/repo/{repo_id}")
    jobs = JobRepo(db)
    config = ConfigRepo(db)
    return db, runner, audit, jobs, config, repos


async def test_probe_lock_uses_snapshots_read_lock(tmp_path) -> None:
    """restic 薄封装：snapshots 申请读锁（锁残留时退出码 11），超时走统一探测常量。"""
    cmd = ResticCmd(settings=Settings(data_dir=str(tmp_path)))
    seen: dict[str, object] = {}

    async def capture(argv, *, env, timeout_seconds, max_lines=200_000):  # noqa: ANN001, ANN202
        seen.update(argv=list(argv), env=dict(env), timeout=timeout_seconds)
        return SimpleNamespace(exit_code=11, lines=list(GOLDEN_LINES), truncated=False)

    cmd.run_json = capture  # type: ignore[method-assign]
    result = await cmd.probe_lock(repo_url="/repo/default", repo_id="default", env_extras={})

    assert "snapshots" in seen["argv"]
    assert seen["env"]["RESTIC_REPOSITORY"] == "/repo/default"
    assert seen["timeout"] == REPO_PROBE_TIMEOUT_SECONDS
    assert result.exit_code == 11


async def test_probe_lock_honours_explicit_timeout(tmp_path) -> None:
    """显式 timeout_seconds 覆写缺省（E30 轮询用短档，慢远端分支仍留 15s 缺省）。"""
    cmd = ResticCmd(settings=Settings(data_dir=str(tmp_path)))
    seen: dict[str, object] = {}

    async def capture(argv, *, env, timeout_seconds, max_lines=200_000):  # noqa: ANN001, ANN202
        seen.update(timeout=timeout_seconds)
        return SimpleNamespace(exit_code=0, lines=[], truncated=False)

    cmd.run_json = capture  # type: ignore[method-assign]
    await cmd.probe_lock(
        repo_url="/repo/default", repo_id="default", env_extras={}, timeout_seconds=5.0
    )

    assert seen["timeout"] == 5.0


def force_unlock_conditions(monkeypatch: pytest.MonkeyPatch) -> None:
    """把本机名与 PID 判活钉成「本机 + 已死」，避免测试机环境影响判据。"""
    monkeypatch.setattr(job_runner_mod.socket, "gethostname", lambda: "localhost")
    monkeypatch.setattr(job_runner_mod, "pid_is_alive", lambda pid: False)


async def assess_rows(audit: AuditRepo) -> list:
    """读取全部 assess 审计（倒序）。"""
    rows, _ = await audit.query(action=AUDIT_AUTO_UNLOCK_ASSESS)
    return rows


def detail_of(row) -> dict:  # noqa: ANN001
    """审计 detail 落库为 JSON 字符串，解码成字典后断言。"""
    return json.loads(row.detail)


async def unlock_jobs(jobs: JobRepo) -> list:
    """读取全部 unlock 任务。"""
    rows, _ = await jobs.list_page(job_type="unlock")
    return rows


async def test_switch_off_young_lock_has_zero_unlock_side_effects(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR 0006：开关 off 时仍探测，但**活 PID** 的 8h 新锁零解锁副作用。

    钉住 pid_is_alive=True（fail-safe 视存活）——本机死 PID 的新锁按 ADR 0006 会
    自愈（见 test_preflight_switch_off_8h_dead_pid_lock_is_unlocked），只有活 PID
    才走锁龄兜底并保持零副作用。不钉住判活会依赖测试机 PID 2229 是否恰好存在，
    造成环境相关（WSL 下该 PID 不存在即误判为陈旧锁）。
    """
    monkeypatch.setattr(job_runner_mod, "pid_is_alive", lambda pid: True)  # noqa: ARG005
    fake = LockProbeRestic(locks={DEFAULT_REPO_ID: GOLDEN_LINES, OWN_REPO: GOLDEN_LINES})
    db, runner, audit, jobs, config, _ = await make_unlock_runner(tmp_path, fake)
    await config.set(BEHAVIOR_AUTO_UNLOCK_KEY, "0")
    await config.set(BEHAVIOR_AUTO_UNLOCK_STALE_HOURS_KEY, "1")  # opt-in 会放行，兜底不会

    await runner.recover_on_startup()

    assert set(fake.probe_calls) == {DEFAULT_REPO_ID, OWN_REPO}
    assert await unlock_jobs(jobs) == []
    rows = await assess_rows(audit)
    assert {row.target for row in rows} == {DEFAULT_REPO_ID, OWN_REPO}
    assert all(detail_of(row)["skip_reason"] == "age_below_threshold" for row in rows)
    assert all(detail_of(row)["threshold_hours"] == 72 for row in rows)
    await db.close()


async def test_switch_off_80h_lock_is_conservatively_unlocked(tmp_path, monkeypatch) -> None:
    """真机 2026-11-25：开关 off 时 80h localhost 陈旧锁仍被安全清理。"""
    monkeypatch.setattr(job_runner_mod.socket, "gethostname", lambda: "container-abc")
    monkeypatch.setattr(job_runner_mod, "pid_is_alive", lambda pid: False)  # noqa: ARG005
    fake = LockProbeRestic(locks={DEFAULT_REPO_ID: STALE_80H_LINES})
    db, runner, audit, jobs, config, _ = await make_unlock_runner(tmp_path, fake)
    await config.set(BEHAVIOR_AUTO_UNLOCK_KEY, "0")

    await runner.recover_on_startup()

    assert [job.repo_id for job in await unlock_jobs(jobs)] == [DEFAULT_REPO_ID]
    rows = {row.target: row for row in await assess_rows(audit)}
    assert detail_of(rows[DEFAULT_REPO_ID])["decision"] == "unlock"
    assert detail_of(rows[DEFAULT_REPO_ID])["criteria"]["host_local"] is True
    await db.close()


async def test_switch_on_assesses_every_repo_and_unlocks_eligible(tmp_path, monkeypatch) -> None:
    """全仓：default + 自建仓均被探测；五道判据全过者各自提交 unlock（repo_id 正确）。"""
    force_unlock_conditions(monkeypatch)
    fake = LockProbeRestic(locks={DEFAULT_REPO_ID: GOLDEN_LINES, OWN_REPO: GOLDEN_LINES})
    db, runner, audit, jobs, config, _ = await make_unlock_runner(tmp_path, fake)
    await config.set(BEHAVIOR_AUTO_UNLOCK_KEY, "1")
    await config.set(BEHAVIOR_AUTO_UNLOCK_STALE_HOURS_KEY, "1")

    await runner.recover_on_startup()

    assert set(fake.probe_calls) == {DEFAULT_REPO_ID, OWN_REPO}
    rows = await assess_rows(audit)
    assert {row.target for row in rows} == {DEFAULT_REPO_ID, OWN_REPO}
    assert all(row.result == "ok" for row in rows)
    created = await unlock_jobs(jobs)
    assert {job.repo_id for job in created} == {DEFAULT_REPO_ID, OWN_REPO}
    for job in created:
        await await_job(runner, job.id)
    await db.close()


async def test_single_repo_failure_is_isolated(tmp_path, monkeypatch) -> None:
    """单仓探测异常只落该仓 failed 审计，其他仓照常评估与解锁。"""
    force_unlock_conditions(monkeypatch)
    fake = LockProbeRestic(
        locks={DEFAULT_REPO_ID: GOLDEN_LINES, OWN_REPO: GOLDEN_LINES},
        probe_errors=(OWN_REPO,),
    )
    db, runner, audit, jobs, config, _ = await make_unlock_runner(tmp_path, fake)
    await config.set(BEHAVIOR_AUTO_UNLOCK_KEY, "1")
    await config.set(BEHAVIOR_AUTO_UNLOCK_STALE_HOURS_KEY, "1")

    await runner.recover_on_startup()

    assert set(fake.probe_calls) == {DEFAULT_REPO_ID, OWN_REPO}
    rows = {row.target: row for row in await assess_rows(audit)}
    assert rows[OWN_REPO].result == "failed"
    assert detail_of(rows[OWN_REPO])["skip_reason"] == "repo_error"
    assert rows[DEFAULT_REPO_ID].result == "ok"
    created = await unlock_jobs(jobs)
    assert [job.repo_id for job in created] == [DEFAULT_REPO_ID]
    for job in created:
        await await_job(runner, job.id)
    await db.close()


async def test_unconfigured_and_uninitialized_repos_are_skipped(tmp_path, monkeypatch) -> None:
    """仅「已配置且已初始化」仓库进入探测；其余仓各留一条 skip 审计。"""
    force_unlock_conditions(monkeypatch)
    fake = LockProbeRestic(
        locks={DEFAULT_REPO_ID: GOLDEN_LINES},
        not_initialized=(OWN_REPO,),
    )
    db, runner, audit, jobs, config, repos = await make_unlock_runner(
        tmp_path, fake, extra_repos=(THIRD_REPO,)
    )
    await repos.update(THIRD_REPO, url="")  # 第三仓未配置地址
    await config.set(BEHAVIOR_AUTO_UNLOCK_KEY, "1")
    await config.set(BEHAVIOR_AUTO_UNLOCK_STALE_HOURS_KEY, "1")

    await runner.recover_on_startup()

    assert fake.probe_calls == [DEFAULT_REPO_ID]
    rows = {row.target: row for row in await assess_rows(audit)}
    assert len(rows) == 3
    assert detail_of(rows[OWN_REPO])["skip_reason"] == "repo_not_initialized"
    assert detail_of(rows[THIRD_REPO])["skip_reason"] == "repo_not_configured"
    assert rows[DEFAULT_REPO_ID].result == "ok"
    created = await unlock_jobs(jobs)
    assert [job.repo_id for job in created] == [DEFAULT_REPO_ID]
    for job in created:
        await await_job(runner, job.id)
    await db.close()


@pytest.mark.parametrize(
    ("threshold", "expected_decision", "expected_reason"),
    [
        ("1", "unlock", None),  # 8h36m 达标
        # ADR 0006：本机死 PID 锁不受锁龄门槛，72h 阈值下也 unlock
        ("72", "unlock", None),
        ("abc", "unlock", None),  # 坏值 fail-safe 回落默认 4h，仍达标
    ],
)
async def test_threshold_from_config_changes_verdict(
    tmp_path, monkeypatch, threshold: str, expected_decision: str, expected_reason: str | None
) -> None:
    """阈值来自 config key（E07 可设置），改值即改变判据；非法值回落默认 4 小时。"""
    force_unlock_conditions(monkeypatch)
    fake = LockProbeRestic(locks={DEFAULT_REPO_ID: GOLDEN_LINES, OWN_REPO: GOLDEN_LINES})
    db, runner, audit, jobs, config, _ = await make_unlock_runner(tmp_path, fake)
    await config.set(BEHAVIOR_AUTO_UNLOCK_KEY, "1")
    await config.set(BEHAVIOR_AUTO_UNLOCK_STALE_HOURS_KEY, threshold)

    await runner.recover_on_startup()

    rows = await assess_rows(audit)
    assert len(rows) == 2
    # result 只用既有 AuditResult 三值：正常评估（含决定 skip）记 ok，异常记 failed
    assert all(row.result == "ok" for row in rows)
    assert all(detail_of(row)["decision"] == expected_decision for row in rows)
    if expected_reason is not None:
        assert all(detail_of(row)["skip_reason"] == expected_reason for row in rows)
    expected_hours = 4 if threshold == "abc" else int(threshold)
    assert all(detail_of(row)["threshold_hours"] == expected_hours for row in rows)
    created = await unlock_jobs(jobs)
    assert len(created) == (2 if expected_decision == "unlock" else 0)
    for job in created:
        await await_job(runner, job.id)
    await db.close()


# 真机 2026-11-25 复现：容器重启后默认仓库残留 80h 的 localhost 锁，
# 用户只手动解锁了 rclone 仓库；04:00 逐仓校验因此一败一成。
STALE_80H_LINES: list[str] = [
    GOLDEN_LINES[0],
    "lock was created at 2026-11-21 19:53:12 (80h36m51.194021498s ago)",
    *GOLDEN_LINES[2:],
]


async def test_docker_restart_localhost_lock_unlocked_per_repo(tmp_path, monkeypatch) -> None:
    """生产形态（容器名≠localhost）：只清有陈旧锁的那个仓库，另一个仓库不受影响。

    该用例刻意**不**把 socket.gethostname 钉成 localhost（旧用例的测试专用绕法），
    而是模拟 Docker 随机容器名，直接覆盖真机失败路径。
    """
    monkeypatch.setattr(job_runner_mod.socket, "gethostname", lambda: "container-abc")
    monkeypatch.setattr(job_runner_mod, "pid_is_alive", lambda pid: False)  # noqa: ARG005
    fake = LockProbeRestic(locks={DEFAULT_REPO_ID: STALE_80H_LINES})  # rclone 仓无锁
    db, runner, audit, jobs, config, _ = await make_unlock_runner(tmp_path, fake)
    await config.set(BEHAVIOR_AUTO_UNLOCK_KEY, "1")
    await config.set(BEHAVIOR_AUTO_UNLOCK_STALE_HOURS_KEY, "4")

    await runner.recover_on_startup()

    assert set(fake.probe_calls) == {DEFAULT_REPO_ID, OWN_REPO}
    created = await unlock_jobs(jobs)
    assert [job.repo_id for job in created] == [DEFAULT_REPO_ID]
    for job in created:
        await await_job(runner, job.id)
    rows = {row.target: row for row in await assess_rows(audit)}
    assert set(rows) == {DEFAULT_REPO_ID, OWN_REPO}
    assert detail_of(rows[DEFAULT_REPO_ID])["decision"] == "unlock"
    assert detail_of(rows[DEFAULT_REPO_ID])["criteria"]["host_local"] is True
    assert detail_of(rows[OWN_REPO])["skip_reason"] == "no_lock"
    assert detail_of(rows[OWN_REPO])["decision"] == "skip"
    await db.close()
