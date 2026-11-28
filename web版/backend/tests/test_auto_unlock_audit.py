"""自动解锁审计契约：每仓一条 assess、detail 零凭据、既有危险操作埋点不变。"""

from __future__ import annotations

import json
from pathlib import Path

from test_auto_unlock_multirepo import (
    OWN_REPO,
    THIRD_REPO,
    LockProbeRestic,
    assess_rows,
    detail_of,
    force_unlock_conditions,
    make_unlock_runner,
    unlock_jobs,
)
from test_lock_info import GOLDEN_LINES
from test_state_machine import await_job

from app.constants import (
    AUDIT_AUTO_UNLOCK_ASSESS,
    AUDIT_JOB_FINISHED,
    AUDIT_JOB_SUBMIT,
    BEHAVIOR_AUTO_UNLOCK_KEY,
    BEHAVIOR_AUTO_UNLOCK_STALE_HOURS_KEY,
    DEFAULT_REPO_ID,
)
from app.schemas.enums import AuditResult
from app.services import job_runner as job_runner_mod
from app.services.env_sync import passfile_path

APP = Path(__file__).resolve().parents[1] / "app"
SECRET = "TOP_SECRET_VALUE_SHOULD_NEVER_APPEAR"
REPO_URL_DEFAULT = "/repo/default"

ASSESS_DETAIL_KEYS = {
    "repo_id",
    "decision",
    "skip_reason",
    "criteria",
    "lock",
    "threshold_hours",
    "job_id",
}
CRITERIA_KEYS = {"age_exceeded", "host_local", "no_active_job", "pid_dead"}
LOCK_KEYS = {"pid", "host", "user", "uid", "gid", "created_at", "age_seconds", "storage_id"}


async def test_one_assess_per_repo_with_full_detail_schema(tmp_path, monkeypatch) -> None:
    """每仓恰好一条 assess；detail 的字段集合与嵌套结构固定可审计。"""
    force_unlock_conditions(monkeypatch)
    fake = LockProbeRestic(locks={DEFAULT_REPO_ID: GOLDEN_LINES, OWN_REPO: GOLDEN_LINES})
    db, runner, audit, jobs, config, _ = await make_unlock_runner(tmp_path, fake)
    await config.set(BEHAVIOR_AUTO_UNLOCK_KEY, "1")
    await config.set(BEHAVIOR_AUTO_UNLOCK_STALE_HOURS_KEY, "1")

    await runner.recover_on_startup()

    rows = await assess_rows(audit)
    assert len(rows) == 2  # 恰好每仓一条
    assert {row.action for row in rows} == {AUDIT_AUTO_UNLOCK_ASSESS}
    assert {row.result for row in rows} <= {item.value for item in AuditResult}
    for row in rows:
        detail = detail_of(row)
        assert set(detail) == ASSESS_DETAIL_KEYS
        assert detail["repo_id"] == row.target
        assert detail["decision"] == "unlock"
        assert detail["skip_reason"] is None
        assert set(detail["criteria"]) == CRITERIA_KEYS
        assert all(detail["criteria"].values())
        assert set(detail["lock"]) == LOCK_KEYS
        assert detail["threshold_hours"] == 1
        assert detail["job_id"]
    created = await unlock_jobs(jobs)
    for job in created:
        await await_job(runner, job.id)
    await db.close()


async def test_assess_detail_never_leaks_credentials_or_paths(tmp_path, monkeypatch) -> None:
    """detail 绝不含仓库地址、密码文件路径或任何凭据值（S3）。"""
    force_unlock_conditions(monkeypatch)
    fake = LockProbeRestic(locks={DEFAULT_REPO_ID: GOLDEN_LINES, OWN_REPO: GOLDEN_LINES})
    db, runner, audit, jobs, config, _ = await make_unlock_runner(tmp_path, fake)
    await config.set(BEHAVIOR_AUTO_UNLOCK_KEY, "1")
    await config.set(BEHAVIOR_AUTO_UNLOCK_STALE_HOURS_KEY, "1")
    await config.set("cred.default.aws_secret_access_key", SECRET)

    await runner.recover_on_startup()

    rows = await assess_rows(audit)
    raw = json.dumps([detail_of(row) for row in rows], ensure_ascii=False)
    assert SECRET not in raw
    assert REPO_URL_DEFAULT not in raw
    assert str(passfile_path(runner._settings, DEFAULT_REPO_ID)) not in raw  # noqa: SLF001
    assert "creds" not in raw
    created = await unlock_jobs(jobs)
    for job in created:
        await await_job(runner, job.id)
    await db.close()


async def test_skip_reasons_are_recorded_in_audit(tmp_path, monkeypatch) -> None:
    """各类跳过原因落到 detail.skip_reason，result=ok（评估正常完成），不产生 unlock 任务。

    ADR 0006 后本机死 PID 锁不受锁龄门槛，故 DEFAULT_REPO_ID 用活 PID 走锁龄兜底，
    保留 age_below_threshold 的审计覆盖。
    """
    force_unlock_conditions(monkeypatch)
    monkeypatch.setattr(job_runner_mod, "pid_is_alive", lambda _pid: True)  # 活 PID → 锁龄兜底
    fake = LockProbeRestic(locks={DEFAULT_REPO_ID: GOLDEN_LINES}, not_initialized=(OWN_REPO,))
    db, runner, audit, jobs, config, _ = await make_unlock_runner(
        tmp_path, fake, extra_repos=(THIRD_REPO,)
    )
    await config.set(BEHAVIOR_AUTO_UNLOCK_KEY, "1")
    await config.set(BEHAVIOR_AUTO_UNLOCK_STALE_HOURS_KEY, "72")  # 8h36m 锁龄不达标

    await runner.recover_on_startup()

    rows = {row.target: row for row in await assess_rows(audit)}
    assert len(rows) == 3
    assert detail_of(rows[DEFAULT_REPO_ID])["skip_reason"] == "age_below_threshold"
    assert detail_of(rows[OWN_REPO])["skip_reason"] == "repo_not_initialized"
    assert detail_of(rows[THIRD_REPO])["skip_reason"] == "no_lock"
    # result 保持在 AuditResult 三值内；skip 语义落在 detail.decision / skip_reason
    assert all(row.result == "ok" for row in rows.values())
    assert all(detail_of(row)["decision"] == "skip" for row in rows.values())
    assert await unlock_jobs(jobs) == []
    await db.close()


async def test_existing_dangerous_action_markers_unchanged(tmp_path, monkeypatch) -> None:
    """S6 只增不改：unlock 仍走既有 job.submit / job.finished 埋点。"""
    force_unlock_conditions(monkeypatch)
    fake = LockProbeRestic(locks={DEFAULT_REPO_ID: GOLDEN_LINES, OWN_REPO: GOLDEN_LINES})
    db, runner, audit, jobs, config, _ = await make_unlock_runner(tmp_path, fake)
    await config.set(BEHAVIOR_AUTO_UNLOCK_KEY, "1")
    await config.set(BEHAVIOR_AUTO_UNLOCK_STALE_HOURS_KEY, "1")

    await runner.recover_on_startup()
    created = await unlock_jobs(jobs)
    for job in created:
        await await_job(runner, job.id)

    submitted, total = await audit.query(action=AUDIT_JOB_SUBMIT)
    assert total >= 2
    unlock_submits = [row for row in submitted if json.loads(row.detail or "{}").get("type") == "unlock"]
    assert {row.target for row in unlock_submits} == {job.id for job in created}
    for row in unlock_submits:
        assert json.loads(row.detail or "{}")["trigger"] == "scheduled"
        assert json.loads(row.detail or "{}")["repo_id"] in {DEFAULT_REPO_ID, OWN_REPO}
    finished, _ = await audit.query(action=AUDIT_JOB_FINISHED)
    finished_ids = {row.target for row in finished}
    assert {job.id for job in created} <= finished_ids
    await db.close()


def test_audit_source_markers_are_intact() -> None:
    """源码层守护：两个危险动作常量仍在 job_runner 中使用，assess 是新增事件。"""
    source = (APP / "services" / "job_runner.py").read_text(encoding="utf-8")
    assert "AUDIT_JOB_SUBMIT" in source
    assert "AUDIT_JOB_FINISHED" in source
    assert "AUDIT_AUTO_UNLOCK_ASSESS" in source
