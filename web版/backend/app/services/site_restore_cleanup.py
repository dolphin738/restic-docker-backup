"""M1 存储清理编排层：把「文件面淘汰」与「DB 墓碑 + 审计」收成一条路径。

``restore_fs`` 的模块纪律是只做 IO、不碰 DB，故墓碑与埋点必须由调用方补上。
本模块是**唯一**把 :func:`restore_fs.evict_restore_points` 的结果落成墓碑与审计
的地方——apply / 回滚的非周期淘汰、每日 ``maintenance-retention`` 的周期淘汰
都经此函数，避免出现「目录删了却没留痕」的第二条路径（设计 v1.1 §3.2.3 约束 3）。

S3：日志与审计 detail 只含计数 / reason 分布 / 是否周期，绝不记目录路径、文件
内容、口令或包原文。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any

from app.constants import AUDIT_RESTORE_POINT_PURGE
from app.db.repositories.restore_repo import RestoreRepo
from app.services import restore_fs
from app.utils.time import now_utc, utc_iso

__all__ = ["evict_points"]

logger = logging.getLogger(__name__)


async def evict_points(
    *,
    repo: RestoreRepo,
    settings: Any,
    audit: Any | None = None,
    periodic: bool,
    points_days: int = 0,
    now: datetime | None = None,
    dry_run: bool = False,
) -> list[str]:
    """执行一次恢复点淘汰并落墓碑 / 审计，返回被删的 point_id 列表。

    Args:
        repo: 恢复点仓储（墓碑写入的唯一受控出口）。
        settings: 运行期配置（代数上限 ``site_restore_keep_count`` 由它读）。
        audit: 审计仓储；``None`` 时只写墓碑不埋点（测试基座降级，生产恒有）。
        periodic: ``True`` = 每日维护周期（并集保留 + marked 复核删除）；
            ``False`` = apply / 回滚后的代数淘汰（跳过 manual 与 marked）。
        points_days: ``retention.site_restore_points_days`` 解析值；``<=0`` 时
            周期路径整段零删除（fail-safe）。
        now: 计时基线（测试注入；生产由 ``RetentionService.cleanup_once`` 传入）。
        dry_run: M3 总览预览——共用 ``evict_restore_points`` 的筛选判定，但**不删目录、
            不写墓碑、不埋审计**，只返回候选 point_id。

    Returns:
        被删除（dry-run 时为候选）的 point_id（新→旧）；零删除返回空列表。
    """
    evictions = await asyncio.to_thread(
        restore_fs.evict_restore_points,
        settings,
        points_days=points_days,
        now=now,
        periodic=periodic,
        dry_run=dry_run,
    )
    if not evictions:
        return []
    if dry_run:
        return [item.point_id for item in evictions]

    moment = now or now_utc()
    await repo.record_point_evictions(
        [
            {
                "point_id": item.point_id,
                "evicted_at": utc_iso(moment),
                "reason": item.reason,
                "phase_at_evict": item.phase_at_evict,
            }
            for item in evictions
        ]
    )

    reasons: dict[str, int] = {}
    for item in evictions:
        reasons[item.reason] = reasons.get(item.reason, 0) + 1
    if audit is not None:
        await audit.record(
            AUDIT_RESTORE_POINT_PURGE,
            target="restore-points",
            detail={"count": len(evictions), "reasons": reasons, "periodic": periodic},
            result="ok",
        )
    logger.info(
        "恢复点清理完成：淘汰 %s 代（periodic=%s，reasons=%s）",
        len(evictions), periodic, reasons,
    )
    return [item.point_id for item in evictions]
