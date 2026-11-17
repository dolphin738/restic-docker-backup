"""镜像仓 id 列表归一化（单一实现点，A5 深化 2026-11-17）。

写侧（TaskService）与运行期（JobRunner）原本逐行拷贝了同一段 strip/丢空/保序去重
逻辑，但边界策略有意分叉：写侧形态/超限 fail-fast 422，运行期 warn + 截断防脏数据。
本模块用一个 strict 参数把策略显式化，归一循环只留一份；两处不再各自维护。

不属于本模块（不同阶段/职责，扫描 A5 另三处属误判）：
- task_repo._load_list：4 列通用 JSON 文本反序列化，无 mirror 语义；
- restore_units._mirror_ids：恢复前 G3 依赖校验的保守解析；
- repo_repo.list_mirror_refs：SQL json_each 查引用（A1 红线 + SQL 无法调 Python）。
"""

from __future__ import annotations

import json
import logging
from typing import Any

from app.constants import MIRROR_REPO_IDS_MAX

__all__ = ["MirrorIdsError", "normalize_mirror_ids"]

logger = logging.getLogger(__name__)


class MirrorIdsError(ValueError):
    """strict 模式下的形态/超限错误；调用方映射为 API ValidationError。

    message / data 与旧写侧逐字节一致，迁移不改变 422 错误面。
    """

    def __init__(self, message: str, data: dict[str, Any]) -> None:
        super().__init__(message)
        self.message = message
        self.data = data


def normalize_mirror_ids(value: Any, *, strict: bool) -> tuple[str, ...]:
    """把 payload / DB 文本 / API list 归一为保序去重的镜像仓 id 元组。

    strict=True（写侧）：坏形态 / 非 list / 超限 → MirrorIdsError（调用方转 422）。
    strict=False（运行期）：坏 JSON → warn + 空；超限 → 静默截断到上限（防脏数据）。
    """
    if value is None:
        return ()
    if isinstance(value, str):
        try:
            loaded = json.loads(value)
        except (TypeError, ValueError) as exc:
            if strict:
                raise MirrorIdsError(
                    "mirror_repo_ids 须为字符串数组", data={"field": "mirror_repo_ids"}
                ) from exc
            logger.warning("mirror_repo_ids 非合法 JSON，按未配置处理")
            return ()
        if not isinstance(loaded, list):
            if strict:
                raise MirrorIdsError(
                    "mirror_repo_ids 须为字符串数组", data={"field": "mirror_repo_ids"}
                )
            return ()
        value = loaded
    if not isinstance(value, list | tuple):
        if strict:
            raise MirrorIdsError(
                "mirror_repo_ids 须为字符串数组", data={"field": "mirror_repo_ids"}
            )
        return ()
    result: list[str] = []
    for raw in value:
        item = str(raw).strip()
        if item and item not in result:
            result.append(item)
    if len(result) > MIRROR_REPO_IDS_MAX:
        if strict:
            # 静默截掉第 4 个镜像仓会让用户以为异地副本在跑、实际没收到数据 → 必须报错。
            raise MirrorIdsError(
                f"镜像仓数量超过上限（最多 {MIRROR_REPO_IDS_MAX} 个）",
                data={"field": "mirror_repo_ids", "count": len(result)},
            )
        result = result[:MIRROR_REPO_IDS_MAX]
    return tuple(result)
