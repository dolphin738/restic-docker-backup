"""forget 保留规则「是否生效」的判定（预览端点 G3 门的唯一口径）。

只回答「某个保留规则值算不算启用」这一个问题，不涉及错误码、日志、请求或
数据库形态。本模块由预览端点调用；作业执行编排与调度器自动裁剪因输入形态与
防御性包络不同（前者经上游归一后只认 None，后者针对 DB 存量 int/str 且
把非 str 值视为有效规则），**保持各自原有判定表达式不动**——2026-11-15
code-review 实测确认强行统一会改变 G3 兜底行为，故按「以事实定范围」回退。

13 个 keep_* 字段的清单不在此定义：Pydantic 契约模型、任务仓储列、白名单 argv
映射各有自己的层职责，本次收敛不触碰它们。
"""

from __future__ import annotations

from typing import Any

__all__ = ["keep_rule_active"]


def keep_rule_active(value: Any) -> bool:
    """单个保留规则值是否生效：None / 空串 / 空容器 / 0 / False = 未启用。

    计数档 int 的 0 口径由调用侧（job_runner 的 _as_keep_rule 等）预先归一为
    None，此处仍防御性处理；时长档空串、tag 档空列表同样视为未启用。
    除上述情形外（正计数 / 非空时长 / 非空 tag 清单 / 布尔 True / 其他对象）
    一律视为启用——与拆分前预览端点的最宽口径逐字一致。
    """
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list | tuple):
        return bool(value)
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value > 0
    return True
