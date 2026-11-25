"""自动解锁判据层单测：五道 veto、边界、环回判定与 PID 判活 fail-safe。"""

from __future__ import annotations

import pytest
from test_lock_info import GOLDEN_AGE_SECONDS

from app.services import auto_unlock as auto_unlock_mod
from app.services.auto_unlock import (
    SkipReason,
    decide_auto_unlock,
    is_local_host,
    pid_is_alive,
)
from app.services.lock_info import LockInfo

CRITERIA_KEYS = {"age_exceeded", "host_local", "no_active_job", "pid_dead"}


def _lock(**overrides: object) -> LockInfo:
    """构造一份达标的锁元数据（8h36m，本机 localhost，root/2229）。"""
    values: dict[str, object] = {
        "pid": 2229,
        "host": "localhost",
        "user": "root",
        "uid": 0,
        "gid": 0,
        "created_at_raw": "2026-11-21 19:53:12",
        "age_seconds": GOLDEN_AGE_SECONDS,
        "storage_id": "c1bfa579",
    }
    values.update(overrides)
    return LockInfo(**values)  # type: ignore[arg-type]


def _decide(**overrides: object):
    """全通过的基线判据；overrides 用于构造四类负控。"""
    args: dict[str, object] = {
        "lock": _lock(),
        "local_host": "localhost",
        "stale_age_hours": 4,
        "active_job_count": 0,
        "pid_is_alive": False,
    }
    args.update(overrides)
    return decide_auto_unlock(**args)  # type: ignore[arg-type]


def test_all_criteria_pass_unlocks() -> None:
    """五道判据全过才 unlock，且判据四字段齐全。"""
    decision = _decide()
    assert decision.action == "unlock"
    assert decision.skip_reason is None
    assert set(decision.criteria) == CRITERIA_KEYS
    assert all(decision.criteria.values())


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"pid_is_alive": True}, SkipReason.PID_ALIVE),
        ({"stale_age_hours": 72}, SkipReason.AGE_BELOW_THRESHOLD),
        ({"active_job_count": 1}, SkipReason.ACTIVE_JOB),
        # 具名主机的他机锁才触发 REMOTE_HOST；localhost 锁在容器重启后属本机族
        ({"lock": _lock(host="backup-host"), "local_host": "other-machine"}, SkipReason.REMOTE_HOST),
    ],
)
def test_each_veto_skips(overrides: dict[str, object], reason: SkipReason) -> None:
    """四类负控：任一 veto 命中即 skip，且判据字典仍完整可审计。"""
    decision = _decide(**overrides)
    assert decision.action == "skip"
    assert decision.skip_reason is reason
    assert set(decision.criteria) == CRITERIA_KEYS
    assert decision.criteria["age_exceeded"] == (reason is not SkipReason.AGE_BELOW_THRESHOLD)
    assert decision.criteria["no_active_job"] == (reason is not SkipReason.ACTIVE_JOB)
    assert decision.criteria["host_local"] == (reason is not SkipReason.REMOTE_HOST)
    assert decision.criteria["pid_dead"] == (reason is not SkipReason.PID_ALIVE)


def test_missing_lock_parses_failed_with_full_criteria() -> None:
    """锁为空（无锁/解析失败）→ PARSE_FAILED，四判据保持 False 不出现部分字段。"""
    decision = _decide(lock=None)
    assert decision.action == "skip"
    assert decision.skip_reason is SkipReason.PARSE_FAILED
    assert set(decision.criteria) == CRITERIA_KEYS
    assert not any(decision.criteria.values())


def test_age_threshold_boundary_is_inclusive() -> None:
    """锁龄恰好等于阈值（含浮点相等）视为命中；差 1 秒即 veto。"""
    exact = GOLDEN_AGE_SECONDS / 3600
    assert _decide(stale_age_hours=exact).action == "unlock"
    below = _decide(stale_age_hours=exact + 0.0001)
    assert below.action == "skip"
    assert below.skip_reason is SkipReason.AGE_BELOW_THRESHOLD


@pytest.mark.parametrize(
    ("host", "local", "expected"),
    [
        ("localhost", "localhost", True),
        ("LOCALHOST", "localhost", True),
        ("127.0.0.1", "::1", True),
        ("::1", "127.0.0.1", True),
        # Docker 重启场景：锁由旧容器的 localhost 进程留下，新容器 hostname 是随机串。
        ("localhost", "container-abc", True),
        ("127.0.0.1", "container-abc", True),
        ("::1", "container-abc", True),
        ("localhost", "", True),  # 环回锁不依赖本机名；其余四道 veto 仍守着活跃锁
        ("backup-host", "localhost", False),
        ("backup-host", "container-abc", False),
        ("", "localhost", False),
    ],
)
def test_is_local_host(host: str, local: str, expected: bool) -> None:
    """本机名精确匹配或锁主机为环回地址才算本机族；带具名主机的他机锁一律 False。"""
    assert is_local_host(host, local) is expected


def test_pid_is_alive_process_lookup_means_dead(monkeypatch: pytest.MonkeyPatch) -> None:
    """ProcessLookupError = 进程确实不存在 → 允许解锁。"""
    def gone(pid: int, sig: int) -> None:  # noqa: ARG001
        raise ProcessLookupError

    monkeypatch.setattr(auto_unlock_mod.os, "kill", gone)
    assert pid_is_alive(2229) is False


def test_pid_is_alive_permission_and_other_errors_are_fail_safe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """权限不足 / 其他 OSError / 非法 pid 一律视为存活，绝不误清活跃锁。"""
    def denied(pid: int, sig: int) -> None:  # noqa: ARG001
        raise PermissionError

    monkeypatch.setattr(auto_unlock_mod.os, "kill", denied)
    assert pid_is_alive(2229) is True

    def other(pid: int, sig: int) -> None:  # noqa: ARG001
        raise OSError("unexpected")

    monkeypatch.setattr(auto_unlock_mod.os, "kill", other)
    assert pid_is_alive(2229) is True
    assert pid_is_alive(0) is True


def test_pid_is_alive_running_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """kill(pid, 0) 无异常 = 进程存活。"""
    seen: list[tuple[int, int]] = []

    def alive(pid: int, sig: int) -> None:
        seen.append((pid, sig))

    monkeypatch.setattr(auto_unlock_mod.os, "kill", alive)
    assert pid_is_alive(1234) is True
    assert seen == [(1234, 0)]


def test_skip_reason_values_are_stable() -> None:
    """审计 detail.skip_reason 的词表固定，新增原因须显式登记。"""
    assert {item.value for item in SkipReason} == {
        "no_lock",
        "parse_failed",
        "age_below_threshold",
        "pid_alive",
        "active_job",
        "remote_host",
        "probe_failed",
        "repo_not_configured",
        "repo_not_initialized",
        "password_file_missing",
        "repo_error",
    }
