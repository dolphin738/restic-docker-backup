"""M0 统一清理框架（设计 v1.1 §4；owner 2026-11-12 21:49 改判获批）。

目标不是「再写一套清理」，而是把此前分散在 5 套机制里的清理收成
**一个清单 + 一个入口 + 一条汇总审计**。本模块**不重写清理逻辑**：每个
:class:`CleanupItem` 的 ``cleanup`` 只是把既有仓储 / 服务方法包装成统一签名
（:class:`ItemReport`），保留期判定、活跃对象保护、``<=0`` fail-safe 一律不改。

纪律：
- A1：删除仍只经各仓储层的受控出口，本模块不拼 SQL；
- S3：汇总审计 detail 只含项名 / 计数 / 失败项数，零凭据、零包原文；单项原有的
  审计口径（含 target）原样保留，不改判；
- S6：``maintenance.cleanup`` 是调度层**汇总留痕**，不是新的删除能力——删除动作
  本身仍由 ``retention.cleanup`` / ``audit.cleanup`` / ``dump.cleanup`` /
  ``restore_point.purge`` 各自埋点，故危险清单仍 32 项；
- C8：时间语义只走 ``app/utils/time.py``；
- M3（2026-11-12 22:27 获批）：``items()`` 是总览清单唯一数据源；``run(..., dry_run=True)``
  以**同一份筛选逻辑、零写**输出候选（``ItemReport.scanned``，``deleted`` 恒 0），
  供总览「立即清理」预览。本模块自身仍不新增 HTTP 端点（端点在 ``routers/maintenance.py``）。

迁移原则（§4.3）：``RetentionService`` 的四段与 M1 两项以 ``*_scope`` 公开方法暴露，
``cleanup_once`` 与注册表的 item 调用**同一批方法**，不存在第二份清理实现。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.constants import (
    AUDIT_DUMP_CLEANUP,
    AUDIT_MAINTENANCE_CLEANUP,
    DUMP_RETENTION_DAYS_DEFAULT,
    DUMP_RETENTION_DAYS_KEY,
    RETENTION_AUDIT_ARCHIVE_DAYS_DEFAULT,
    RETENTION_AUDIT_ARCHIVE_DAYS_KEY,
    RETENTION_AUDIT_DAYS_DEFAULT,
    RETENTION_AUDIT_DAYS_KEY,
    RETENTION_JOBS_DAYS_DEFAULT,
    RETENTION_JOBS_DAYS_KEY,
    RETENTION_REPO_ARCHIVE_DAYS_DEFAULT,
    RETENTION_REPO_ARCHIVE_DAYS_KEY,
    RETENTION_SITE_RESTORE_POINTS_DAYS_DEFAULT,
    RETENTION_SITE_RESTORE_POINTS_DAYS_KEY,
    RETENTION_SITE_RESTORE_RUNS_DAYS_DEFAULT,
    RETENTION_SITE_RESTORE_RUNS_DAYS_KEY,
)
from app.services import restore_fs
from app.services.dump import DumpService
from app.utils.time import now_utc

__all__ = [
    "CleanupItem",
    "ItemReport",
    "ItemResult",
    "MaintenanceReport",
    "MaintenanceService",
    "build_items",
    "dump_cleanup",
    "resolve_days",
]

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------- 数据结构（§4.2）


@dataclass(frozen=True)
class ItemReport:
    """单项清理结果（供汇总审计与 M3 总览消费）。

    ``scanned`` 在 M0 曾是占位；M3 dry-run 时启用为**预计删除条数**（此时
    ``deleted`` 恒 0、``freed_bytes`` 为预计释放字节）。非预览时 ``scanned`` 为 0，
    ``deleted`` / ``freed_bytes`` 为实际删除计数。
    """

    scanned: int = 0
    deleted: int = 0
    freed_bytes: int = 0
    skipped_reason: str | None = None


@dataclass(frozen=True)
class CleanupItem:
    """注册表一项。

    ``in_daily_run=False`` 表示该项由**独立触发器**执行（dump：保留期与其余不同，
    且已有 ``maintenance-dump-cleanup`` cron），不进入每日 ``run()`` 默认集合，
    避免同一天被清两次。``items()`` 仍返回全部，清单完整。
    """

    name: str
    scope: str                       # 'db' | 'disk' | 'both'
    config_key: str | None
    default_days: int                # <=0 = 不启用（fail-safe）
    active_guard: str | None
    # M3：第二参数 = dry_run。各 scope 共用同一份筛选判定，只在非预览时执行删除。
    cleanup: Callable[[datetime, bool], Awaitable[ItemReport]]
    in_daily_run: bool = True


@dataclass(frozen=True)
class ItemResult:
    name: str
    report: ItemReport


@dataclass
class MaintenanceReport:
    """一轮统一清理的结果（异常隔离：单项失败不影响其余项）。"""

    items: list[ItemResult] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    dry_run: bool = False

    @property
    def deleted(self) -> int:
        return sum(item.report.deleted for item in self.items)

    @property
    def freed_bytes(self) -> int:
        return sum(item.report.freed_bytes for item in self.items)


# ---------------------------------------------------------------- 编排器


class MaintenanceService:
    """统一入口：遍历注册表、逐项异常隔离、汇总记一条审计。

    ``audit`` 为 None 时只跳过汇总埋点（测试基座降级），不影响任何清理逻辑。
    """

    def __init__(
        self,
        *,
        audit: Any | None = None,
        items: Sequence[CleanupItem] = (),
    ) -> None:
        self._audit = audit
        self._items: dict[str, CleanupItem] = {}
        for item in items:
            self.register(item)

    def register(self, item: CleanupItem) -> None:
        """注册一项；重名即报错（清单不允许两份同名实现）。"""
        if item.name in self._items:
            raise ValueError(f"维护项重名：{item.name}")
        self._items[item.name] = item

    def items(self) -> tuple[CleanupItem, ...]:
        """完整清单（含独立触发项）——M3 总览页的唯一数据源。"""
        return tuple(self._items.values())

    @staticmethod
    def _normalize(result: ItemReport, *, dry_run: bool) -> ItemReport:
        """预览时把回调的「候选数」改记到 ``scanned``，``deleted`` 归零。

        回调自身只负责「共用筛选」；语义转换只在编排层做一次，避免 9 个 scope
        各写一份 dry-run 分支（§4.3 无第二份实现）。
        """
        if not dry_run:
            return result
        return ItemReport(
            scanned=result.deleted,
            deleted=0,
            freed_bytes=result.freed_bytes,
            skipped_reason=result.skipped_reason,
        )

    async def run(
        self,
        *,
        now: datetime | None = None,
        names: Sequence[str] | None = None,
        audit_summary: bool = True,
        dry_run: bool = False,
    ) -> MaintenanceReport:
        """跑一轮清理。``names`` 省略时执行所有 ``in_daily_run=True`` 的项。

        逐项 ``try/except`` 隔离：单项抛错只记日志与 ``failures``，其余项照跑
        （与 ``scheduler._fire_*`` 既有口径一致）。汇总审计失败同样隔离，绝不让
        埋点问题反向阻断已经完成的清理。``dry_run=True`` 时**不记汇总审计**
        （预览不是维护事实），且各 scope 跳过全部删除 / 写入 / 埋点。
        """
        moment = now or now_utc()
        selected = (
            [self._items[name] for name in names]
            if names is not None
            else [item for item in self._items.values() if item.in_daily_run]
        )
        report = MaintenanceReport(dry_run=dry_run)
        for item in selected:
            try:
                result = await item.cleanup(moment, dry_run)
                report.items.append(ItemResult(item.name, self._normalize(result, dry_run=dry_run)))
            except Exception:  # noqa: BLE001 - 单项失败必须隔离，不拖垮整轮维护
                logger.exception("维护项 %s 清理失败（已隔离，不影响其余项）", item.name)
                report.failures.append(item.name)
                report.items.append(
                    ItemResult(item.name, ItemReport(skipped_reason="error"))
                )
        if audit_summary and not dry_run and self._audit is not None:
            try:
                await self._audit.record(
                    AUDIT_MAINTENANCE_CLEANUP,
                    target="maintenance",
                    detail={
                        "items": len(report.items),
                        "deleted": report.deleted,
                        "freed_bytes": report.freed_bytes,
                        "failures": len(report.failures),
                        "names": [item.name for item in report.items],
                    },
                    result="failed" if report.failures else "ok",
                )
            except Exception:  # noqa: BLE001 - 汇总埋点失败不得反向阻断清理
                logger.exception("维护汇总审计写入失败（清理已完成，不回滚）")
        return report

    async def run_item(
        self, name: str, *, now: datetime | None = None, dry_run: bool = False
    ) -> ItemReport:
        """单项执行（dump 独立触发器 / M3 预览可复用），**不记汇总审计**。

        M3 总览的真删走 ``run(names=[name])``，以便留一条汇总审计。
        """
        moment = now or now_utc()
        if name not in self._items:
            raise KeyError(f"未知维护项：{name}")
        result = await self._items[name].cleanup(moment, dry_run)
        return self._normalize(result, dry_run=dry_run)


# ---------------------------------------------------------------- 单项实现（逻辑原样搬）


async def resolve_days(config: Any, key: str, default: int) -> int:
    """读取一个保留期配置键（M3 总览与 dump 单项共用；``<=0`` 原样返回 = 不启用）。"""
    raw = await config.get_value(key)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return int(str(raw).strip())
    except ValueError:
        logger.warning("%s 配置非法：%r，回退缺省 %s 天", key, raw, default)
        return default


async def _resolve_dump_days(config: Any) -> int:
    """读取 ``dump.retention_days``（与旧 ``scheduler._dump_retention_days`` 同口径）。"""
    return await resolve_days(config, DUMP_RETENTION_DAYS_KEY, DUMP_RETENTION_DAYS_DEFAULT)


async def dump_cleanup(
    config: Any, settings: Any, audit: Any | None, now: datetime, *, dry_run: bool = False
) -> ItemReport:
    """dump 产物清理单项（原 ``scheduler._fire_dump_cleanup`` 的实现，原样搬）。

    独立触发器与注册表的 ``dump`` item 共用本函数，不存在第二份实现。
    M3 dry-run：``DumpService.cleanup`` 共用 mtime 判定、只跳过删除，本函数同时
    跳过 ``dump.cleanup`` 埋点（预览不产生审计事实）。
    """
    days = await _resolve_dump_days(config)
    if days <= 0:
        return ItemReport(skipped_reason="disabled")
    service = DumpService(config, settings)
    deleted, freed = await asyncio.to_thread(service.cleanup, days, now=now, dry_run=dry_run)
    if deleted and not dry_run:
        logger.info("维护项 dump 清理完成：deleted=%s freed_bytes=%s", deleted, freed)
    if not dry_run and audit is not None and (deleted or freed):
        await audit.record(
            AUDIT_DUMP_CLEANUP,
            target=str(settings.dump_dir),
            detail={"deleted": deleted, "freed_bytes": freed, "keep_days": days},
            result="ok",
        )
    return ItemReport(deleted=deleted, freed_bytes=freed)


def build_items(
    *,
    retention: Any,
    settings: Any,
    sessions: Any,
    config: Any,
    audit: Any | None,
) -> tuple[CleanupItem, ...]:
    """组装 M0 的 9 项清单（设计 §4.3；不改判任何清理语义）。

    ``retention`` 提供 6 个 ``*_scope`` 方法（与 ``cleanup_once`` 同源）；
    ``staged`` / ``sessions`` / ``dump`` 由本模块包装既有服务方法。
    """

    # M3：每个闭包把 ``dry_run`` 透传到对应 scope / 底层删除函数；筛选共用、
    # 删除与埋点由底层统一跳过，编排层再把「候选数」转成 ``ItemReport.scanned``。

    async def jobs(moment: datetime, dry_run: bool) -> ItemReport:
        result = await retention.cleanup_jobs_scope(moment, dry_run=dry_run)
        return ItemReport(
            deleted=result.jobs_deleted,
            freed_bytes=result.log_bytes_freed,
            skipped_reason="disabled" if result.jobs_days <= 0 else None,
        )

    async def audit_archive(moment: datetime, dry_run: bool) -> ItemReport:
        result = await retention.archive_audit_scope(moment, dry_run=dry_run)
        return ItemReport(
            deleted=result.purged_rows,
            freed_bytes=result.archived_bytes,
            skipped_reason="disabled" if result.audit_days <= 0 else None,
        )

    async def audit_archives(moment: datetime, dry_run: bool) -> ItemReport:
        deleted, freed = await retention.old_archives_scope(moment, dry_run=dry_run)
        return ItemReport(deleted=deleted, freed_bytes=freed)

    async def archives(moment: datetime, dry_run: bool) -> ItemReport:
        result = await retention.archive_lifecycle_scope(moment, dry_run=dry_run)
        deleted = (
            len(result.repos_expired)
            + len(result.tombstones_deleted)
            + len(result.rclone_archives_expired)
            + len(result.passfiles_reaped)
        )
        return ItemReport(deleted=deleted)

    async def staged(moment: datetime, dry_run: bool) -> ItemReport:
        removed = await asyncio.to_thread(
            restore_fs.purge_expired_staged, settings, dry_run=dry_run
        )
        return ItemReport(deleted=removed)

    async def restore_points(moment: datetime, dry_run: bool) -> ItemReport:
        removed = await retention.restore_points_scope(moment, dry_run=dry_run)
        return ItemReport(deleted=len(removed))

    async def site_restore_runs(moment: datetime, dry_run: bool) -> ItemReport:
        removed = await retention.site_restore_runs_scope(moment, dry_run=dry_run)
        return ItemReport(deleted=removed)

    async def session_rows(moment: datetime, dry_run: bool) -> ItemReport:
        purged = await sessions.purge_expired(dry_run=dry_run)
        return ItemReport(deleted=purged)

    async def dump(moment: datetime, dry_run: bool) -> ItemReport:
        return await dump_cleanup(config, settings, audit, moment, dry_run=dry_run)

    return (
        CleanupItem("jobs", "both", RETENTION_JOBS_DAYS_KEY, RETENTION_JOBS_DAYS_DEFAULT,
                    "status IN ('running','pending') 永不删", jobs),
        CleanupItem("audit", "both", RETENTION_AUDIT_DAYS_KEY, RETENTION_AUDIT_DAYS_DEFAULT,
                    "归档成功才 purge（fail-safe）", audit_archive),
        CleanupItem("audit_archives", "disk", RETENTION_AUDIT_ARCHIVE_DAYS_KEY,
                    RETENTION_AUDIT_ARCHIVE_DAYS_DEFAULT, None, audit_archives),
        CleanupItem("archives", "both", RETENTION_REPO_ARCHIVE_DAYS_KEY,
                    RETENTION_REPO_ARCHIVE_DAYS_DEFAULT, "归档期内可一键恢复", archives),
        CleanupItem("staged", "disk", None, 0, "TTL 由暂存元数据判定", staged),
        CleanupItem("restore_points", "both", RETENTION_SITE_RESTORE_POINTS_DAYS_KEY,
                    RETENTION_SITE_RESTORE_POINTS_DAYS_DEFAULT,
                    "phase=manual 双豁免 / marked 周期复核", restore_points),
        CleanupItem("site_restore_runs", "db", RETENTION_SITE_RESTORE_RUNS_DAYS_KEY,
                    RETENTION_SITE_RESTORE_RUNS_DAYS_DEFAULT,
                    "status IN ('running','pending') 永不删", site_restore_runs),
        CleanupItem("sessions", "db", None, 0, "expires_at 校验", session_rows),
        CleanupItem("dump", "disk", DUMP_RETENTION_DAYS_KEY, DUMP_RETENTION_DAYS_DEFAULT,
                    None, dump, in_daily_run=False),
    )
