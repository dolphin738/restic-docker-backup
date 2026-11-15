"""命令行组件注入守卫（中性工具层）。

进入子进程 argv 的字符串不得以连字符开头（会被解析为 flag）、不得含 NUL 或换行
（会截断或伪造参数）。本模块同时持有「违规原因码 → 文案后缀」的唯一映射：
判定与文案都单点，调用方只补自己的字段名/前缀。

为什么把文案也收在这里：早先只共享判定、让两个调用点各建一份原因→文案表，
新增第三个原因码时两份表都要改、漏一处就是 KeyError → 500 而不是 422。
文案本身不含凭据（S3 面安全），故可与判定同居。
"""

from __future__ import annotations

from collections.abc import Mapping

__all__ = [
    "ARGV_CONTROL_CHAR",
    "ARGV_FLAG_PREFIX",
    "argv_reason_suffix",
    "argv_violation",
]

# 违规原因码
ARGV_FLAG_PREFIX = "flag_prefix"
ARGV_CONTROL_CHAR = "control_char"

# 原因码 → 文案后缀（唯一映射；调用方只拼字段名与前缀）
_REASON_SUFFIX = {
    ARGV_FLAG_PREFIX: "不能以 '-' 开头（禁止注入 flag）",
    ARGV_CONTROL_CHAR: "含非法字符",
}


def argv_violation(value: str) -> str | None:
    """该字符串作为 argv 组件是否违规；违规时返回原因码，合规返回 None。

    Args:
        value: 待检查字符串。

    Returns:
        ``ARGV_FLAG_PREFIX`` 或 ``ARGV_CONTROL_CHAR``，合规为 None。
    """
    if value.startswith("-"):
        return ARGV_FLAG_PREFIX
    if "\x00" in value or "\n" in value or "\r" in value:
        return ARGV_CONTROL_CHAR
    return None


def argv_reason_suffix(reason: str, override: Mapping[str, str] | None = None) -> str:
    """原因码 → 文案后缀（默认映射在本模块，唯一真源）。

    调用方若对某个码有不同措辞（如 dump 侧把 flag 说成「命令行参数」），
    可传 override 只覆盖那一条；未覆盖的码仍走本模块默认表，因此将来新增
    原因码不会因调用方漏键而 KeyError → 500。

    Args:
        reason: argv_violation 返回的原因码。
        override: 可选的逐码覆盖（只写需要不同措辞的项）。

    Returns:
        文案后缀（不含字段名与模块前缀）。

    Raises:
        KeyError: 未知原因码且 override 也未提供（本模块内新增码须补默认表）。
    """
    if override and reason in override:
        return override[reason]
    return _REASON_SUFFIX[reason]
