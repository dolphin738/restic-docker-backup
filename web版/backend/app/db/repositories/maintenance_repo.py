"""M3「存储与清理」总览的只读计数出口（设计 v1.4 §4.5.3）。

A1：SQL 只在仓储层。``count_rows`` 的表名来自本模块的**固定白名单**，
不接受任何外部输入；只做 ``SELECT COUNT(*)``，无 DELETE / UPDATE 面。
"""

from __future__ import annotations

from typing import Any

__all__ = ["ALLOWED_USAGE_TABLES", "MaintenanceRepo"]

# 与 migrations 0001–0012 的表名一一对应；新增清理项若要展示 DB 占用，须在此登记。
ALLOWED_USAGE_TABLES: frozenset[str] = frozenset(
    {
        "jobs",
        "audit_logs",
        "repos",
        "repo_tombstones",
        "rclone_config_archives",
        "site_restore_runs",
        "sessions",
    }
)


class MaintenanceRepo:
    """总览只读统计（与清理动作完全解耦，绝不触碰删除路径）。"""

    def __init__(self, db: Any) -> None:
        self._db = db

    async def count_rows(self, table: str) -> int:
        """返回一张白名单表的行数；未知表名直接拒绝（防 SQL 注入）。"""
        if table not in ALLOWED_USAGE_TABLES:
            raise ValueError(f"未登记的统计表：{table}")
        row = await self._db.fetch_one(f"SELECT COUNT(*) AS total FROM {table}")
        return int(row["total"]) if row else 0
