"""E83/E84 存储与清理总览（M3 / 设计 v1.4 §4.5）。

- 两个端点都挂 ``protected``（``require_session`` + ``require_bootstrap_done``）；
  写方法的 Origin 同源由全局中间件统一校验，SSE / API 同 cookie 口径不变；
- ``GET /items`` 纯只读：占用快照、当前生效保留期、上次维护时间、恢复点汇总；
- ``POST /cleanup`` 单项清理：``dry_run=true`` 只预览（零删除 / 零写 / 零审计），
  ``false`` 才真删且走 ``MaintenanceService.run(names=...)`` 留一条汇总审计；
- 不新增错误码：未知项 404 ``NotFoundError``，请求体非法 422，跨站 403，未登录 401。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from app.auth.dependencies import require_bootstrap_done, require_session
from app.auth.session import SessionContext
from app.errors import NotFoundError
from app.schemas.api_schemas import (
    MaintenanceCleanupRequest,
    MaintenanceCleanupResponse,
    MaintenanceItemsResponse,
)

router = APIRouter(prefix="/api/maintenance", tags=["maintenance"])

_PROTECTED = [Depends(require_session), Depends(require_bootstrap_done)]


@router.get(
    "/items",
    response_model=MaintenanceItemsResponse,
    summary="E83 存储与清理总览（只读快照）",
    dependencies=_PROTECTED,
)
async def list_maintenance_items(
    request: Request,
    session: SessionContext = Depends(require_session),
) -> MaintenanceItemsResponse:
    """9 项清理清单 + 占用 + 保留期 + 上次维护时间 + 恢复点计数。"""
    del session
    view = request.app.state.maintenance_view
    return MaintenanceItemsResponse(**(await view.snapshot()))


@router.post(
    "/cleanup",
    response_model=MaintenanceCleanupResponse,
    summary="E84 单项清理（dry-run 预览 / 真删）",
    dependencies=_PROTECTED,
)
async def run_maintenance_cleanup(
    body: MaintenanceCleanupRequest,
    request: Request,
    session: SessionContext = Depends(require_session),
) -> MaintenanceCleanupResponse:
    """预览与真删共用同一份筛选逻辑；预览绝不产生删除、写入或审计。"""
    del session
    service = request.app.state.maintenance
    if body.name not in {item.name for item in service.items()}:
        raise NotFoundError("未知维护项")

    report = await service.run(
        names=[body.name], dry_run=body.dry_run, audit_summary=not body.dry_run
    )
    result = report.items[0].report
    return MaintenanceCleanupResponse(
        dry_run=body.dry_run,
        name=body.name,
        scanned=result.scanned,
        deleted=result.deleted,
        freed_bytes=result.freed_bytes,
        estimated_deleted=result.scanned if body.dry_run else 0,
        estimated_bytes=result.freed_bytes if body.dry_run else 0,
        skipped_reason=result.skipped_reason,
        failures=list(report.failures),
    )
