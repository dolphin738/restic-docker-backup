"""rclone 远端地址 `rclone:<remote>:<path>` 的解析/拼装（纯函数，单一实现点）。

全项目原有三份宽松解析（routers.repos_shared.rclone_remote_of、utils.restore_units._remote_name、
routers.repos_rclone 的 repoint 自拼）对大小写、尾冒号/path、空 remote 的边界口径各异且无一致性测试。
本模块把「宽松取 remote」收敛为唯一实现，并提供 compose 让"筛引用"与"改指向"用同一份切分语义。

口径（沿用 rclone_remote_of 既有语义，有 test_remote_of_parses_prefix_exactly 锁定）：
- 前缀 `rclone:` **大小写不敏感**；整串先 strip；
- 必须以冒号分隔出 remote 段（`rclone:foo` → None），remote 非空（`rclone::p` → None）；
- path 可为空（`rclone:foo:` → remote=`foo`、path=``）——宽松扫描历史脏值故不强制 path；
- `parse` 的 `path` 为首个冒号之后的**全部原文**（含其中冒号），compose 可无损还原。

**严格校验门** validate_rclone_url_syntax（写路径 422、要求非空 path、禁止空白）刻意不在此模块——
它的 fail-closed 职责与宽松扫描不同，各留一份；仓储层 SQL LIKE 'rclone:%' 按纪律只做前缀过滤，亦不在此。

前端 TS 无法共享代码，`frontend/src/utils/repoUrl.ts` 的 parse/compose 须与本模块口径对齐，
对齐靠 `repoUrl.spec.ts` 的共享边界向量守护（见该文件测试）。
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ["RcloneUrlParts", "compose", "parse", "remote_of"]

_PREFIX = "rclone:"


@dataclass(frozen=True)
class RcloneUrlParts:
    """一段宽松解析结果：remote 名 + path 原文（path 可为空）。"""

    remote: str
    path: str


def parse(url: str) -> RcloneUrlParts | None:
    """宽松解析 `rclone:<remote>:<path>`；非 rclone 或结构不符返回 None（不抛异常）。"""
    text = (url or "").strip()
    if not text.lower().startswith(_PREFIX):
        return None
    remote, sep, path = text[len(_PREFIX) :].partition(":")
    if not sep or not remote:
        return None
    return RcloneUrlParts(remote=remote, path=path)


def remote_of(url: str) -> str | None:
    """只取 remote 名（parse 的投影）；非 rclone / 结构不符 → None。"""
    parts = parse(url)
    return parts.remote if parts is not None else None


def compose(remote: str, path: str) -> str:
    """拼回 `rclone:<remote>:<path>`（path 原文保全，含其中冒号）。"""
    return f"{_PREFIX}{remote}:{path}"
