"""启动期自动解锁的纯判据层（零 restic / 零 DB / 零配置读）。

设计要点：
- **五道 veto 全满足才 unlock**：解析成功、锁龄达阈值、无活跃 job、主机本地、PID 已死；
  任一不满足即 skip，不做 OR / 加权（owner 裁决）。
- 判据顺序固定：解析非空 → 锁龄 → 活跃 job → 主机 → PID；判据字典始终包含全部四项，
  供审计 detail 直接落库（缺字段会破坏审计可追溯性）。
- 阈值边界 ``>=`` 视为命中（恰好等于阈值时允许解锁）。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from enum import Enum

from app.services.lock_info import LockInfo

# 环回地址族：restic 真实输出里 ``on localhost`` / ``on 127.0.0.1`` / ``on ::1``
# 都表示「本机持锁」，而容器主机名往往是随机串，不能只靠 gethostname() 精确匹配。
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})


class SkipReason(str, Enum):  # noqa: UP042 - 架构契约显式要求 (str, Enum)，与 StrEnum 等价但锁定词表
    """自动解锁评估的跳过原因（审计 detail.skip_reason 的唯一词表）。"""

    NO_LOCK = "no_lock"
    PARSE_FAILED = "parse_failed"
    AGE_BELOW_THRESHOLD = "age_below_threshold"
    PID_ALIVE = "pid_alive"
    ACTIVE_JOB = "active_job"
    REMOTE_HOST = "remote_host"
    PROBE_FAILED = "probe_failed"
    REPO_NOT_CONFIGURED = "repo_not_configured"
    REPO_NOT_INITIALIZED = "repo_not_initialized"
    PASSWORD_FILE_MISSING = "password_file_missing"
    REPO_ERROR = "repo_error"


@dataclass(frozen=True)
class AutoUnlockDecision:
    """单个仓库的一次解锁判定结果。

    Attributes:
        action: ``"unlock"`` 或 ``"skip"``。
        skip_reason: ``skip`` 时的原因；``unlock`` 时为 ``None``。
        criteria: 四项判据的实际布尔值（age_exceeded / host_local / no_active_job / pid_dead）。
    """

    action: str
    skip_reason: SkipReason | None
    criteria: dict[str, bool]


def is_local_host(host: str | None, local_host: str | None) -> bool:
    """判断锁元数据里的主机是否就是本机。

    双方精确匹配（大小写不敏感），或**双方均为环回地址**时视为本机。空值一律 False。
    """
    if not host or not local_host:
        return False
    left = host.strip().lower()
    right = local_host.strip().lower()
    if not left or not right:
        return False
    if left == right:
        return True
    return left in _LOOPBACK_HOSTS and right in _LOOPBACK_HOSTS


def pid_is_alive(pid: int) -> bool:
    """用 ``os.kill(pid, 0)`` 判活；异常一律 fail-safe 视为存活（不解锁）。

    ``ProcessLookupError`` = 进程确实不存在 → False；权限不足与其他 OSError 都说明
    「无法确认已死」→ True（宁可跳过解锁，也不能误清活跃锁）。非法 pid（<=0）同样
    视为存活，避免向进程组发信号。
    """
    if pid <= 0:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True
    return True


def decide_auto_unlock(
    *,
    lock: LockInfo | None,
    local_host: str,
    stale_age_hours: float,
    active_job_count: int,
    pid_is_alive: bool,
) -> AutoUnlockDecision:
    """按固定 veto 顺序决定单个仓库是否解锁。

    Args:
        lock: 解析出的锁元数据；``None`` 表示无锁或解析失败。
        local_host: 本机主机名（由编排层取 ``socket.gethostname()``）。
        stale_age_hours: 可配置的锁龄阈值（小时）。
        active_job_count: 该仓库当前 running/pending 任务数。
        pid_is_alive: 持锁进程是否仍存活（由 :func:`pid_is_alive` 判定后传入）。

    Returns:
        :class:`AutoUnlockDecision`；五道判据全过才 ``unlock``。
    """
    criteria: dict[str, bool] = {
        "age_exceeded": False,
        "host_local": False,
        "no_active_job": False,
        "pid_dead": False,
    }
    if lock is None:
        return AutoUnlockDecision(
            action="skip", skip_reason=SkipReason.PARSE_FAILED, criteria=criteria
        )

    criteria["age_exceeded"] = lock.age_seconds >= stale_age_hours * 3600
    criteria["no_active_job"] = active_job_count <= 0
    criteria["host_local"] = is_local_host(lock.host, local_host)
    criteria["pid_dead"] = not pid_is_alive

    for key, reason in (
        ("age_exceeded", SkipReason.AGE_BELOW_THRESHOLD),
        ("no_active_job", SkipReason.ACTIVE_JOB),
        ("host_local", SkipReason.REMOTE_HOST),
        ("pid_dead", SkipReason.PID_ALIVE),
    ):
        if not criteria[key]:
            return AutoUnlockDecision(action="skip", skip_reason=reason, criteria=criteria)
    return AutoUnlockDecision(action="unlock", skip_reason=None, criteria=criteria)
