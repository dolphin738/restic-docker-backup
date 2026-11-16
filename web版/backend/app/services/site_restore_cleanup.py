"""M1 存储清理编排层：把「文件面淘汰」与「审计埋点」收成一条路径。

``restore_fs`` 的模块纪律是只做 IO、不碰 DB，故埋点必须由调用方补上。
本模块是**唯一**把 :func:`restore_fs.evict_restore_points` 的结果落成审计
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

from app.constants import (
    AUDIT_RESTORE_POINT_PURGE,
    RETENTION_SITE_RESTORE_KEEP_COUNT_DEFAULT,
    RETENTION_SITE_RESTORE_KEEP_COUNT_KEY,
    RETENTION_SITE_RESTORE_KEEP_COUNT_MAX,
)
from app.services import restore_fs

__all__ = ["evict_points", "resolve_keep_count", "assert_untouched", "evict_after_write"]

logger = logging.getLogger(__name__)


async def resolve_keep_count(config: Any | None, settings: Any) -> int:
    """当前生效的恢复点保留代数（R-028-18 唯一读取点）。

    优先级：``retention.site_restore_keep_count`` 配置键 → ``settings``（含 env
    覆盖的部署级默认）。缺键 / 非整数 / 越界一律 WARNING + 回落缺省，**绝不抛错**
    （配置坏值不能让 apply / 回滚 / 每日维护崩掉）。``0`` 合法 = 不按代数淘汰。
    """
    fallback = int(
        getattr(settings, "site_restore_keep_count", RETENTION_SITE_RESTORE_KEEP_COUNT_DEFAULT)
    )
    if config is None:
        return fallback
    try:
        raw = await config.get_value(RETENTION_SITE_RESTORE_KEEP_COUNT_KEY)
    except Exception:  # noqa: BLE001 - 配置读取失败按部署缺省回落
        logger.warning("%s 读取失败，回退缺省 %s 代", RETENTION_SITE_RESTORE_KEEP_COUNT_KEY, fallback)
        return fallback
    if raw is None or str(raw).strip() == "":
        return fallback
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        logger.warning("%s 配置非法：%r，回退缺省 %s 代", RETENTION_SITE_RESTORE_KEEP_COUNT_KEY, raw, fallback)
        return fallback
    if not 0 <= value <= RETENTION_SITE_RESTORE_KEEP_COUNT_MAX:
        logger.warning("%s 越界：%s，回退缺省 %s 代", RETENTION_SITE_RESTORE_KEEP_COUNT_KEY, value, fallback)
        return fallback
    return value


async def assert_untouched(repo: Any, write_set: Any, before_digest: dict[str, str]) -> None:
    """机器闸门③：对比未触碰面 sha256 前后值，漂移即抛 500（apply / 回滚共用）。

    调用方只需在写入前取一次 ``before = await repo.untouched_digest(write_set)``，
    写入后调本函数；失败异常口径统一为 ``reason=untouched_changed``，避免两处
    各写一份断言与错误消息（审查清单 P2-16）。
    """
    from app.errors import InternalError

    after = await repo.untouched_digest(write_set)
    if before_digest != after:
        raise InternalError(
            "域外零触碰校验失败：未选单元的数据发生了变化",
            data={"reason": "untouched_changed"},
        )


async def evict_after_write(app: Any) -> list[str]:
    """apply / 回滚成功后的非周期恢复点淘汰（同一拼参出口，埋点由 evict_points 负责）。"""
    return await evict_points(
        settings=app.state.settings,
        audit=getattr(app.state, "audit", None),
        config=getattr(app.state, "config_repo", None),
        periodic=False,
    )


async def evict_points(
    *,
    settings: Any,
    audit: Any | None = None,
    config: Any | None = None,
    periodic: bool,
    points_days: int = 0,
    now: datetime | None = None,
    dry_run: bool = False,
) -> list[str]:
    """执行一次恢复点淘汰并埋审计，返回被删的 point_id 列表。

    Args:
        settings: 运行期配置（代数上限的部署级缺省由它读）。
        audit: 审计仓储；``None`` 时只删目录不埋点（测试基座降级，生产恒有）。
        config: 配置仓储；给定时由 :func:`resolve_keep_count` 读
            ``retention.site_restore_keep_count`` 覆盖代数上限（R-028-18）。
        periodic: ``True`` = 每日维护周期（并集保留 + marked 复核删除）；
            ``False`` = apply / 回滚后的代数淘汰（跳过 manual 与 marked）。
        points_days: ``retention.site_restore_points_days`` 解析值；``<=0`` 时
            周期路径整段零删除（fail-safe）。
        now: 计时基线（测试注入；生产由 ``RetentionService.cleanup_once`` 传入）。
        dry_run: M3 总览预览——共用 ``evict_restore_points`` 的筛选判定，但**不删目录、
            不埋审计**，只返回候选 point_id。

    Returns:
        被删除（dry-run 时为候选）的 point_id（新→旧）；零删除返回空列表。
    """
    keep_count = await resolve_keep_count(config, settings)
    evictions = await asyncio.to_thread(
        restore_fs.evict_restore_points,
        settings,
        keep=keep_count,
        points_days=points_days,
        now=now,
        periodic=periodic,
        dry_run=dry_run,
    )
    if not evictions:
        return []
    if dry_run:
        return [item.point_id for item in evictions]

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
