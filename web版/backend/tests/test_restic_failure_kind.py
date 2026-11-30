"""restic 失败分类：超时被杀时的网络故障细分（实测缺口回归）。

背景（ADR 0004 实测，restic 0.19.1）：端点拒绝连接时 restic **自己无限重试、
永不退出**，我们只能在超时后 SIGKILL，退出码因此只剩 ``-1``。原实现见到 ``-1``
直接判 ``timeout``，把「端点不通」误导成「探测超时」，排查方向会歪到凭据/容器。

断言点：

- ``-1`` + 明确网络错误 → ``network``（本次修复的核心）；
- ``-1`` + 空输出 / 仅 ``i/o timeout`` → 仍是 ``timeout``（不把慢后端误报成不通）；
- 非 ``-1`` 的既有分类不受影响；
- 文案同步细分，且保留「被超时终止」这一事实。
"""

from __future__ import annotations

from app.constants import (
    FAILURE_KIND_LOCK_DENIED,
    FAILURE_KIND_LOCKED,
    FAILURE_KIND_NETWORK,
    FAILURE_KIND_PASSWORD,
    FAILURE_KIND_TIMEOUT,
    FAILURE_KIND_UNKNOWN,
)
from app.services.restic import ProbeResult, failure_kind, failure_reason

REFUSED = [
    'Fatal: unable to open repository at "rest:http://10.0.0.9:8000/": '
    "dial tcp 10.0.0.9:8000: connect: connection refused"
]


def test_timeout_with_network_error_is_network() -> None:
    """端点拒连 → restic 重试到被杀 → 必须归 network，不是 timeout。"""
    assert failure_kind(-1, REFUSED) == FAILURE_KIND_NETWORK


def test_timeout_with_empty_output_stays_timeout() -> None:
    """没有任何输出时无法细分，保持 timeout。"""
    assert failure_kind(-1, []) == FAILURE_KIND_TIMEOUT
    assert failure_kind(-1, ["", "  "]) == FAILURE_KIND_TIMEOUT


def test_timeout_with_io_timeout_only_stays_timeout() -> None:
    """``i/o timeout`` 本身即超时语义，不得借此归为 network。"""
    assert failure_kind(-1, ["read tcp 10.0.0.9:5432: i/o timeout"]) == FAILURE_KIND_TIMEOUT


def test_timeout_dns_and_route_hints_are_network() -> None:
    """DNS 解析失败 / 无路由同属网络层，超时前出现即可定性。"""
    assert failure_kind(-1, ["dial tcp: lookup s3.example.com: no such host"]) == (
        FAILURE_KIND_NETWORK
    )
    assert failure_kind(-1, ["connect: network is unreachable"]) == FAILURE_KIND_NETWORK


def test_non_timeout_classification_unchanged() -> None:
    """非 -1 路径不受本次改动影响（守住既有三分类）。"""
    assert failure_kind(12, ["Fatal: wrong password or no key found"]) == FAILURE_KIND_PASSWORD
    assert failure_kind(1, ["something odd"]) == FAILURE_KIND_UNKNOWN


def test_probe_result_kind_uses_same_rule() -> None:
    """ProbeResult.kind() 与模块函数同源，不能各写一份判定。"""
    assert ProbeResult(exit_code=-1, lines=REFUSED).kind() == FAILURE_KIND_NETWORK
    assert ProbeResult(exit_code=-1, lines=[]).kind() == FAILURE_KIND_TIMEOUT


def test_reason_names_network_and_keeps_timeout_fact() -> None:
    """文案要说清「端点拒连 + 被超时终止」，而不是只报探测超时。"""
    text = failure_reason(-1, REFUSED, timeout_seconds=30)
    assert "网络不可达" in text
    assert "30s" in text
    assert "超时" in text


def test_reason_without_network_error_is_plain_timeout() -> None:
    """无网络信号时文案维持原样（避免文案漂移）。"""
    assert failure_reason(-1, [], timeout_seconds=15) == "restic 探测超时（超过 15s）"
    assert failure_reason(-1, []) == "restic 探测超时"


# ---- #13：建锁失败与真锁拆分（真机取证 2026-12-01，restic 0.19.1 / WSL ext4）----

# 真机黄金样本（test_lock_info.py 同源）：真锁时同一行含两个短语，LOCKED 优先级在前，
# 必须仍归 LOCKED——拆分不得劫持真锁判定。
GOLDEN_LOCKED_LINE = (
    "unable to create lock in backend: repository is already locked by PID 2229 "
    "on localhost by root (UID 0, GID 0)"
)

# 真机取证（#13 场景 B）：只读存储上 restic 打建锁失败警告并**无锁继续**（exit 0）。
WRITE_DENIED_LINES = [
    "Save(<lock/db3d5b6e80>) failed: open /repo/locks/db3d-tmp-1184510701: permission denied",
    "unable to create lock in backend: open /repo/locks/db3d-tmp-1184510701: permission denied",
]


def test_true_lock_with_combined_line_stays_locked() -> None:
    """真锁黄金行（unable to create lock + already locked 同行）必须归 LOCKED。"""
    assert failure_kind(11, [GOLDEN_LOCKED_LINE]) == FAILURE_KIND_LOCKED
    assert ProbeResult(exit_code=11, lines=[GOLDEN_LOCKED_LINE]).kind() == FAILURE_KIND_LOCKED


def test_write_denied_lock_create_failure_is_lock_denied() -> None:
    """建锁失败（无 already locked 字样）归 lock_denied，不再假阳 locked（#13 核心）。"""
    assert failure_kind(0, WRITE_DENIED_LINES) == FAILURE_KIND_LOCK_DENIED
    assert failure_kind(1, WRITE_DENIED_LINES) == FAILURE_KIND_LOCK_DENIED
    assert ProbeResult(exit_code=0, lines=WRITE_DENIED_LINES).kind() == FAILURE_KIND_LOCK_DENIED


def test_write_denied_reason_points_at_permissions() -> None:
    """文案指明权限方向，而不是误导用户去解锁。"""
    text = failure_reason(0, WRITE_DENIED_LINES)
    assert "只读" in text
    assert "建锁失败" in text
