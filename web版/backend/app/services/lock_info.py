"""restic 锁元数据解析（纯函数：零 I/O、零时钟、零网络、零 DB）。

真机黄金样本（restic 0.19.1，仓库残留锁占用时 ``snapshots`` 的原文）::

    unable to create lock in backend: repository is already locked by PID 2229 on localhost by root (UID 0, GID 0)
    lock was created at 2026-11-21 19:53:12 (8h36m50.872441438s ago)
    storage ID c1bfa579
    the `unlock` command can be used to remove stale locks

锁目录可能位于 rclone/S3 等远端后端，无法直接读取 ``locks/`` 文件，因此锁元数据
**只能**从 restic 原文解析。本模块刻意不访问时钟：锁龄由 restic 自己给出的相对
时长文本解析，避免机器时钟偏差影响解锁判据。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# 只认 restic 0.19.1 的锁占用首行；大小写严格匹配（与 restic 原文一致）。
_LOCK_MARKER = "already locked by PID"
_LOCK_HEADER_RE = re.compile(
    r"already locked by PID\s+(\d+)\s+on\s+(\S+)\s+by\s+(\S+)\s*"
    r"\(UID\s+(\d+),\s*GID\s+(\d+)\)"
)
_CREATED_RE = re.compile(r"lock was created at\s+([^\n]+?)\s+\(([^()]*?)\)\s*")
_STORAGE_RE = re.compile(r"storage ID\s+([A-Za-z0-9]+)")

# restic 相对时长（internal/data/duration.go 同形态的子集）：数字 + 单字母单位，顺接累加。
_AGE_PART_RE = re.compile(r"(\d+(?:\.\d+)?)([smhdwy])")
_UNIT_SECONDS: dict[str, float] = {
    "s": 1.0,
    "m": 60.0,
    "h": 3600.0,
    "d": 86400.0,
    "w": 604800.0,
    "y": 365 * 86400.0,
}


@dataclass(frozen=True)
class LockInfo:
    """一条 restic 锁的完整元数据（所有字段必须同时可解析，不接受部分字段）。

    Attributes:
        pid: 持锁进程号。
        host: 持锁主机名（restic 原文 ``on <host>``）。
        user: 持锁用户名（restic 原文 ``by <user>``）。
        uid: 持锁用户 UID。
        gid: 持锁用户 GID。
        created_at_raw: restic 原文给出的锁创建时刻文本（本模块不解析时区）。
        age_seconds: restic 原文给出的相对锁龄（秒）。
        storage_id: restic 锁的存储 ID（短十六进制串）。
    """

    pid: int
    host: str
    user: str
    uid: int
    gid: int
    created_at_raw: str
    age_seconds: float
    storage_id: str


def parse_age_seconds(text: str | None) -> float | None:
    """把 restic 相对时长（如 ``8h36m50.872441438s``）换算为秒。

    只接受全部由 ``<数字><单位>`` 片段构成的文本；末尾的 ``ago`` 由调用方或本函数
    剥离。任一无法归类的残留字符（如 ``8hxx`` / ``abc`` / 空串）一律返回 ``None``，
    绝不把畸形文本截断成「部分可信」的时长。

    Args:
        text: 时长文本；``None`` / 空串返回 ``None``。

    Returns:
        累计秒数；畸形态返回 ``None``。本函数不抛异常。
    """
    if not text or not isinstance(text, str):
        return None
    try:
        cleaned = text.strip()
        if cleaned.endswith("ago"):
            cleaned = cleaned[:-3].strip()
        if not cleaned:
            return None
        parts = list(_AGE_PART_RE.finditer(cleaned))
        if not parts:
            return None
        # 完整性守卫：剔除所有合法片段后只剩空白才算全量可解析。
        if _AGE_PART_RE.sub("", cleaned).strip():
            return None
        total = 0.0
        for part in parts:
            total += float(part.group(1)) * _UNIT_SECONDS[part.group(2)]
        return total
    except (TypeError, ValueError, OverflowError):
        return None


def parse_lock_info(lines: list[str] | None) -> LockInfo | None:
    """从 restic 输出行还原完整锁元数据。

    契约：只认含 ``already locked by PID`` 的文本；pid 或锁龄缺失/不可解析即返回
    ``None``；其余字段缺失同样返回 ``None``（不返回部分字段）；任何输入都不抛异常。

    Args:
        lines: restic 输出行（通常来自 ``ProbeResult.lines``）。

    Returns:
        完整的 :class:`LockInfo`，或 ``None``（无锁 / 解析失败 / 文本畸形）。
    """
    if not lines:
        return None
    try:
        text = "\n".join(str(line) for line in lines)
        if _LOCK_MARKER not in text:
            return None
        header = _LOCK_HEADER_RE.search(text)
        created = _CREATED_RE.search(text)
        storage = _STORAGE_RE.search(text)
        if header is None or created is None or storage is None:
            return None
        pid = int(header.group(1))
        uid = int(header.group(4))
        gid = int(header.group(5))
        if pid <= 0:
            return None
        age_seconds = parse_age_seconds(created.group(2))
        if age_seconds is None:
            return None
        created_at_raw = created.group(1).strip()
        host = header.group(2).strip()
        user = header.group(3).strip()
        storage_id = storage.group(1)
        if not created_at_raw or not host or not user or not storage_id:
            return None
        return LockInfo(
            pid=pid,
            host=host,
            user=user,
            uid=uid,
            gid=gid,
            created_at_raw=created_at_raw,
            age_seconds=age_seconds,
            storage_id=storage_id,
        )
    except (TypeError, ValueError, IndexError, AttributeError, OverflowError):
        return None
