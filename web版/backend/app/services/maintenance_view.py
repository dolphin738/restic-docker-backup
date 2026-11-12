"""M3「存储与清理」总览的只读快照（设计 v1.4 §4.5.3）。

纪律：
- **只读**：本模块绝不调用任何删除 / 清理路径，只经仓储层做行数计数与目录遍历；
- S1：目录一律由 ``settings`` / ``restore_fs`` 派生，不拼路径字面量；符号链接不跟随；
- S3：响应只含计数与字节，不含路径、文件名、凭据或包原文；
- 上次清理时间取最新一条 ``maintenance.cleanup`` 汇总审计（全站统一口径），
  **不新增表 / 不引入第二套清理语义**（§4.6 硬约束 2）。
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from app.constants import (
    AUDIT_MAINTENANCE_CLEANUP,
    RETENTION_AUDIT_ARCHIVE_DIR_KEY,
    RETENTION_SITE_RESTORE_KEEP_COUNT_MAX,
)
from app.db.repositories.maintenance_repo import MaintenanceRepo
from app.services import restore_fs
from app.services.maintenance import MaintenanceService, resolve_days
from app.services.site_restore_cleanup import resolve_keep_count
from app.utils.time import now_utc, utc_iso

__all__ = ["MaintenanceViewService"]

logger = logging.getLogger(__name__)

# 每项对应的 DB 占用表（表名再由 MaintenanceRepo 二次白名单校验）。
_TABLES: dict[str, tuple[str, ...]] = {
    "jobs": ("jobs",),
    "audit": ("audit_logs",),
    "archives": ("repos", "repo_tombstones", "rclone_config_archives"),
    "site_restore_runs": ("site_restore_runs",),
    "sessions": ("sessions",),
}

# 目录遍历的软上限：超出即截断并标记，避免大目录拖垮设置页（只读，不影响清理）。
_MAX_ENTRIES = 20_000


def _dir_usage_sync(root: Path) -> dict[str, Any]:
    """同步统计一个目录的文件数与字节数（不跟随符号链接、不递归进链接目录）。"""
    items = 0
    size = 0
    truncated = False
    if not root.is_dir():
        return {"items_count": 0, "size_bytes": 0, "truncated": False}
    try:
        for entry in root.rglob("*"):
            try:
                if entry.is_symlink():
                    continue
                if not entry.is_file():
                    continue
                size += entry.stat().st_size
                items += 1
                if items >= _MAX_ENTRIES:
                    truncated = True
                    break
            except OSError:
                continue  # 单文件失败不中断整轮统计
    except OSError:
        truncated = True
    return {"items_count": items, "size_bytes": size, "truncated": truncated}


class MaintenanceViewService:
    """总览快照服务（生产由 ``main.py`` 注入，挂 ``app.state.maintenance_view``）。"""

    def __init__(
        self,
        *,
        maintenance: MaintenanceService,
        usage: MaintenanceRepo,
        config: Any,
        audit: Any,
        settings: Any,
        restore_repo: Any | None = None,
    ) -> None:
        self._maintenance = maintenance
        self._usage = usage
        self._config = config
        self._audit = audit
        self._settings = settings
        self._restore_repo = restore_repo

    async def _archive_dir(self) -> Path:
        """审计归档目录：与 ``RetentionService`` 同口径（DB 键优先，缺省回落 settings）。"""
        raw = await self._config.get_value(RETENTION_AUDIT_ARCHIVE_DIR_KEY)
        if raw and str(raw).strip():
            return Path(str(raw).strip())
        return self._settings.audit_archive_dir

    async def _last_run_at(self) -> str | None:
        rows, _total = await self._audit.query(action=AUDIT_MAINTENANCE_CLEANUP, limit=1)
        return rows[0].ts if rows else None

    async def _dirs(self) -> dict[str, Path]:
        return {
            "jobs": self._settings.jobs_dir,
            "audit_archives": await self._archive_dir(),
            "staged": restore_fs.staging_root(self._settings),
            "restore_points": restore_fs.points_root(self._settings),
            "dump": self._settings.dump_dir,
        }

    async def _restore_points_summary(self) -> dict[str, int]:
        points = await asyncio.to_thread(restore_fs.list_restore_points, self._settings)
        evicted = 0
        if self._restore_repo is not None:
            evicted = len(await self._restore_repo.list_point_evictions())
        return {
            "total": len(points),
            "manual": sum(1 for p in points if p.get("phase") == restore_fs.PHASE_MANUAL),
            "marked": sum(1 for p in points if bool(p.get("evict_requested_at"))),
            "evicted": evicted,
            # 批次 9 / R-028-18：当前生效的代数上限（配置键优先，缺键回落部署缺省）
            "keep_count": await resolve_keep_count(self._config, self._settings),
            "keep_count_max": RETENTION_SITE_RESTORE_KEEP_COUNT_MAX,
        }

    async def snapshot(self) -> dict[str, Any]:
        """返回总览页唯一数据源；任何单项统计失败只降级为 ``None``，不拖垮整页。"""
        last_run_at = await self._last_run_at()

        rows_by_item: dict[str, int | None] = {}
        for name, tables in _TABLES.items():
            try:
                rows_by_item[name] = sum(
                    [await self._usage.count_rows(table) for table in tables]
                )
            except Exception:  # noqa: BLE001 - 只读统计失败不等于清理面故障
                logger.exception("维护项 %s 的 DB 占用统计失败（降级为空）", name)
                rows_by_item[name] = None

        dir_usage: dict[str, dict[str, Any]] = {}
        for name, root in (await self._dirs()).items():
            dir_usage[name] = await asyncio.to_thread(_dir_usage_sync, root)

        items: list[dict[str, Any]] = []
        for item in self._maintenance.items():
            days = item.default_days
            if item.config_key:
                days = await resolve_days(self._config, item.config_key, item.default_days)
            usage = dir_usage.get(item.name, {})
            items.append(
                {
                    "name": item.name,
                    "scope": item.scope,
                    "config_key": item.config_key,
                    "retention_days": days,
                    "default_days": item.default_days,
                    "in_daily_run": item.in_daily_run,
                    "usage_rows": rows_by_item.get(item.name),
                    "usage_files": usage.get("items_count"),
                    "usage_bytes": usage.get("size_bytes"),
                    "usage_truncated": usage.get("truncated", False),
                    "last_run_at": last_run_at,
                }
            )

        return {
            "items": items,
            "last_run_at": last_run_at,
            "restore_points_summary": await self._restore_points_summary(),
            "server_time": utc_iso(now_utc()),
        }
