"""全站备份 / 恢复 v2 路由（W8，E69 / E73–E87；设计 §10.9.5 / ADR 0004）。

十四端点，全部 _PROTECTED（require_session + require_bootstrap_done），写方法由
main.CSRFOriginMiddleware 统一做 Origin 同源校验：

- E69 POST /api/site-backup/export            导出 v3 包（附件下载）
- E85 POST /api/site-backup/backup            备份：导出并落盘到服务端目录（只留最新一份）
- E86 GET  /api/site-backup/exports/{name}/download  下载落盘备份包（附件）
- E87 GET  /api/site-backup/last-backup             最近一次备份回执（只读，刷新后恢复下载按钮）
- E73 POST /api/site-backup/packs             上传暂存（不输口令；先判旧包）
- E74 POST /api/site-backup/plan              同步只读预检
- E75 POST /api/site-backup/apply             异步执行（后台任务 + run 记录）
- E76 GET  /api/site-backup/runs/{id}         作业现状（刷新页面唯一真源）
- E77 GET  /api/site-backup/runs/{id}/stream SSE 加速（轮询 run 记录）
- E78 GET  /api/site-backup/restore-points   恢复点列表
- E79 POST /api/site-backup/restore-points/{id}/rollback  成功后回滚
- E80 DELETE /api/site-backup/packs/{id}     立即清除暂存
- E81 GET  /api/site-backup/unit-graph      导出侧依赖图（owner 级 requires，只读）
- E82 POST /api/site-backup/restore-points/{id}/evict-request  待清理打标 / 撤销（M1）

纪律：S3（口令只在请求体、报告/审计/日志/异常零凭据）、S4/S5/S8（全挂鉴权 +
首启门，SSE 与普通 API 同 cookie、无 query token）、A1（路由不碰 DB，作业现状经
RestoreRepo.get_run）、C4（导出封包 / 预检解包整段 ``asyncio.to_thread`` offload；
下载字节复用 ``canonical_json`` 单一口径，路由不再二次序列化）。
W8 边界：旧 A 级端点 E70 inspect / E71 import 随本波下线，代码上不存在第二条
恢复路径；旧服务文件与模型留 W11 物理处置。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import StreamingResponse

from app.constants import (
    AUDIT_SITE_EXPORT,
    AUDIT_SITE_IMPORT,
    REPO_PROBE_TIMEOUT_SECONDS,
    SITE_BACKUP_OUTPUT_DIR_KEY,
)
from app.db.repositories.restore_repo import RUN_TERMINAL, RestoreRepo
from app.errors import JobConflictError, NotFoundError, SitePackLegacyError, ValidationError
from app.routers.repos_shared import PROTECTED
from app.schemas.api_schemas import (
    SiteApplyReport,
    SiteApplyRequest,
    SiteBackupReceipt,
    SiteEvictRequest,
    SitePackClearReport,
    SitePackExportRequest,
    SitePackUploadReport,
    SitePackUploadRequest,
    SitePlanReport,
    SitePlanRequest,
    SiteRestorePointOut,
    SiteRollbackReport,
    SiteRunReport,
    SiteUnitGraphOut,
)
from app.services import (
    restore_fs,
    site_restore,
    site_restore_apply,
    site_restore_plan,
    site_restore_rollback,
)
from app.services.pack_v3 import detect_legacy
from app.services.restic import ResticCmd
from app.services.site_restore import ExportReport

logger = logging.getLogger(__name__)


async def _export_for_payload(app: Any, payload: SitePackExportRequest) -> ExportReport:
    """E69 / E85 共用的导出入口：同一 payload → 同一 ExportReport（短码与审计同值）。"""
    return await site_restore.export_site_pack(
        app, payload.password, units=payload.units,
        include_rclone=payload.include_rclone,
    )

router = APIRouter(prefix="/api", tags=["site-backup"])
_PROTECTED = PROTECTED

# SSE 只是加速（设计 §10.9.5）：site_restore_runs.report_json 才是刷新唯一真源，
# 故轮询 run 记录而非复用 SseChannel 的日志文件底座（A4/A6 不动）。
# 心跳值不裸写（可调阈值单一真源）：取 settings.sse_heartbeat_seconds。
_SSE_POLL_SECONDS = 1.0

# P1-5：apply 进程内互斥锁（设计 §5「进程内锁 + 表内 status='running' 双保险」）。
# 覆盖**整段后台作业**而非只覆盖请求：路由在建 run 之前 acquire，后台任务在
# finally 里 release；请求中途异常则由路由 finally 兜底释放。表内 running 仍是
# 跨进程/跨重启的第二道保险（启动期收敛会中断孤儿 run），两者缺一不可。
_APPLY_LOCK = asyncio.Lock()
# 后台 apply 任务的强引用（事件循环只持弱引用，不留存会在长作业中被 GC）；
# 与 job_runner 的 _tasks 同口径，任务结束时由 done callback 摘除。
_APPLY_TASKS: set[asyncio.Task[None]] = set()


def _plan_table(request: Request) -> site_restore_plan.PlanTable:
    """进程内 plan 表单例（W5 提供；重启即空，符合 DEK 不跨重启）。"""
    return site_restore_plan.get_plan_table()


def _run_repo(request: Request) -> RestoreRepo:
    return RestoreRepo(request.app.state.db)


def _as_plan_response(report: site_restore_plan.PlanReport) -> dict[str, Any]:
    """PlanReport → 契约响应（不含 DEK / 口令 / 包原文）。"""
    return {
        "plan_fingerprint": report.plan_fingerprint,
        "pack_sha256": report.pack_sha256,
        "manifest_short": report.manifest_short,
        "confirm_short": report.confirm_short,
        "target_fingerprint": report.target_fingerprint,
        "ttl_seconds": report.ttl_seconds,
        "expires_at": report.expires_at,
        "selected": [dict(row) for row in report.selected],
        "untouched": [dict(row) for row in report.untouched],
        "recommended": list(report.recommended),
        "edges": [dict(row) for row in report.edges],
        "blockers": [dict(row) for row in report.blockers],
        "confirm_level": report.confirm_level,
        "warning": report.warning(),
    }


def _assert_confirm(payload: SiteApplyRequest, entry: Any) -> None:
    """分级确认服务端复核（R-028-05）：L1 短码 / L2 另勾快照不迁移。"""
    level = str(getattr(entry, "confirm_level", "L0") or "L0")
    if level in ("L1", "L2") and payload.confirm_short != str(getattr(entry, "confirm_short", "") or ""):
        raise ValidationError(
            "请输入包指纹短码后再执行",
            data={"required_level": level, "provided_level": payload.confirm_short,
                  "field": "confirm_short"},
        )
    if level == "L2" and not payload.ack_snapshots:
        raise ValidationError(
            "请确认快照不随包迁移、恢复后不要对仓库执行重建",
            data={"required_level": "L2", "provided_level": "", "field": "ack_snapshots"},
        )


# ---------------------------------------------------------------- 导出 / 上传暂存


@router.post(
    "/site-backup/export",
    response_class=Response,
    summary="E69 全站备份 v3 包导出",
    dependencies=_PROTECTED,
)
async def export_v3_pack(payload: SitePackExportRequest, request: Request) -> Response:
    """导出 v3 包（R-028-01/03）：短码与审计同一值；附件下载。"""
    report = await _export_for_payload(request.app, payload)
    await request.app.state.audit.record(
        AUDIT_SITE_EXPORT,
        target="site",
        detail={
            "manifest_short": report.manifest_short,
            "units": len(report.units),
            "blocks": report.block_count,
        },
        result="ok",
    )
    logger.info("v3 全站包已导出：units=%s blocks=%s", len(report.units), report.block_count)
    # L2：复用导出侧已算好的 canonical_json 字节（pack_sha256 即它的 sha256）。
    # 旧实现在这里 json.dumps(indent=1) 又序列化一遍：下载文件与 pack_sha256 /
    # stage_upload 的暂存字节不是同一份东西，且缩进白白膨胀下载体积。
    return Response(
        content=report.raw,
        media_type="application/json",
        headers={
            "Content-Disposition": (
                f'attachment; filename="restic-web-site-v3-{report.manifest_short}.json"'
            )
        },
    )


# ---------------------------------------------------------------- 备份落盘 / 下载（ADR 0005）


async def _resolve_backup_output(request: Request) -> Path:
    """解析备份输出目录：Q1-B config 键优先（已写侧校验），空则回 settings/env。

    仿 retention._resolve_archive_dir 的异步范式：DB 键读走单写连接，不阻塞事件循环。
    """
    raw = await request.app.state.config_repo.get_value(SITE_BACKUP_OUTPUT_DIR_KEY)
    if raw and str(raw).strip():
        return Path(str(raw).strip())
    return request.app.state.settings.site_backup_output_path


@router.post(
    "/site-backup/backup",
    response_model=SiteBackupReceipt,
    summary="E85 全站备份：导出 v3 包并落盘（只留最新一份）",
    dependencies=_PROTECTED,
)
async def backup_site(payload: SitePackExportRequest, request: Request) -> SiteBackupReceipt:
    """导出 + 写盘 + 清理上一份；审计口径与 E69 相同（site.export）。"""
    report = await _export_for_payload(request.app, payload)
    out = await _resolve_backup_output(request)
    name = await asyncio.to_thread(site_restore.write_backup, request.app.state.settings, report, out)
    await request.app.state.audit.record(
        AUDIT_SITE_EXPORT,
        target="site",
        detail={
            "manifest_short": report.manifest_short,
            "units": len(report.units),
            "blocks": report.block_count,
        },
        result="ok",
    )
    logger.info("v3 全站备份已落盘：units=%s blocks=%s", len(report.units), report.block_count)
    return SiteBackupReceipt(
        backup_filename=name,
        manifest_short=report.manifest_short,
        units=len(report.units),
        blocks=report.block_count,
    )


@router.get(
    "/site-backup/exports/{name}/download",
    response_class=Response,
    summary="E86 下载服务端落盘的全站备份包",
    dependencies=_PROTECTED,
)
async def download_site_backup(name: str, request: Request) -> Response:
    """按服务端生成的基线文件名取包；非该形态一律 404（挡路径穿越）。"""
    out = await _resolve_backup_output(request)
    content = await asyncio.to_thread(site_restore.read_backup, request.app.state.settings, name, out)
    if content is None:
        raise NotFoundError("备份包不存在")
    return Response(
        content=content,
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@router.get(
    "/site-backup/last-backup",
    response_model=SiteBackupReceipt | None,
    summary="E87 最近一次备份回执（只读，刷新后恢复下载按钮）",
    dependencies=_PROTECTED,
)
async def get_last_backup(request: Request) -> SiteBackupReceipt | None:
    """Q2-B：读回执 sidecar；无备份 / 损坏回 None（不凭空造下载按钮）。"""
    out = await _resolve_backup_output(request)
    receipt = await asyncio.to_thread(site_restore.read_last_receipt, request.app.state.settings, out)
    return SiteBackupReceipt(**receipt) if receipt else None


@router.get(
    "/site-backup/unit-graph",
    response_model=SiteUnitGraphOut,
    summary="E81 导出侧依赖图（owner 级 requires 边 + 非阻断提示，只读）",
    dependencies=_PROTECTED,
)
async def get_unit_graph(request: Request) -> SiteUnitGraphOut:
    """批次 4 `S1-4`：让导出侧在**勾选前**就能看到依赖闭包，而非事后才发现。

    与导出请求同为 owner 口径；响应不含 ``unit_id`` / 口令 / config key 名（R-028-02、
    S3）。判定由 ``build_units`` 单一出口给出，本路由不重写 G3/G5。
    """
    return SiteUnitGraphOut(**(await site_restore.describe_unit_graph(request.app)))


@router.post(
    "/site-backup/packs",
    response_model=SitePackUploadReport,
    summary="E73 上传暂存（系统临时目录，不进 /data；不输口令即判旧包）",
    dependencies=_PROTECTED,
)
async def upload_pack(payload: SitePackUploadRequest, request: Request) -> SitePackUploadReport:
    """R-028-02：旧包在**输口令之前**按明文外层结构拒绝（三段式文案）。"""
    legacy = detect_legacy(payload.pack)
    if legacy is not None:
        version = payload.pack.get("version")
        raise SitePackLegacyError(
            pack_version=version if isinstance(version, int) else None,
            legacy_kind=legacy,
        )
    info = await asyncio.to_thread(site_restore.stage_upload, request.app.state.settings, payload.pack)
    return SitePackUploadReport(
        pack_id=info.pack_id, sha256=info.sha256, size_bytes=info.size_bytes,
        ttl_seconds=info.ttl_seconds, expires_at=info.expires_at,
        created_at=info.created_at,
    )


@router.delete(
    "/site-backup/packs/{pack_id}",
    response_model=SitePackClearReport,
    summary="E80 立即清除暂存（引用该包的 plan 立即失效）",
    dependencies=_PROTECTED,
)
async def clear_pack(pack_id: str, request: Request) -> SitePackClearReport:
    cleared = await asyncio.to_thread(restore_fs.clear_staged, request.app.state.settings, pack_id)
    table = _plan_table(request)
    # P0-7：登记「显式清除」——TTL 到期与被用户清除是两种 404 原因（R-028-04〔v1.4〕）。
    table.mark_cleared(pack_id)
    table.drop(pack_id)  # DEK 真丢
    return SitePackClearReport(pack_id=pack_id, cleared=cleared)


# ---------------------------------------------------------------- 预检 / 执行 / 作业


@router.post(
    "/site-backup/plan",
    response_model=SitePlanReport,
    summary="E74 预检（同步只读：三态 / 影响面 / 指纹 / 确认档；不写审计）",
    dependencies=_PROTECTED,
)
async def plan_restore(payload: SitePlanRequest, request: Request) -> SitePlanReport:
    report = await site_restore_plan.plan_site_restore(
        request.app, payload.pack_id, payload.password,
        units=payload.units, table=_plan_table(request),
    )
    return SitePlanReport(**_as_plan_response(report))


def _restic_probe(request: Request):
    """逐单元仓库连通性探测（P0-5）：走 ``ResticCmd.probe("snapshots")``。

    apply 在写完口令文件之后调用本回调；失败按「密码类 / 存储不可达 / 仓库不存在」
    三分类（分类由 ``ResticCmd`` 的 ``failure_kind`` 给，本函数只做文案翻译）。
    """
    restic: ResticCmd = request.app.state.restic

    async def probe(repo_id: str, repo_url: str) -> site_restore_apply.ProbeOutcome:
        if not repo_url:
            return site_restore_apply.ProbeOutcome(False, "仓库地址缺失（包内 url 为空）")
        result = await restic.probe(
            "snapshots",
            repo_url=repo_url,
            repo_id=repo_id,
            timeout_seconds=float(REPO_PROBE_TIMEOUT_SECONDS),
        )
        if result.exit_code == 0:
            return site_restore_apply.ProbeOutcome(True)
        kind = result.kind()
        return site_restore_apply.ProbeOutcome(
            False, site_restore_apply.probe_failure_reason(kind), kind
        )

    return probe


def _safe_run_error(exc: BaseException) -> str:
    """后台作业异常 → run.error（只取可操作原因，不带凭据 / 包原文 / 堆栈）。"""
    return str(getattr(exc, "message", None) or "恢复执行失败")[:300]


def _import_audit_detail(applied: Any) -> dict[str, Any]:
    """site.import 审计 detail（R-028-09 的字段上限口径）。

    记：manifest 短码、单元数、单元**显示名**、每单元计数、确认档、恢复点名、结果。
    不记：任何条目 ID / config key 名 / 凭据值 / 口令 / 包原文（S3）——所以这里用
    ``unit_names``（meta 块的显示名）而不是 ``report.units[].unit_id``。
    """
    return {
        "manifest_short": applied.manifest_short,
        "units": len(applied.units),
        "unit_names": list(applied.unit_names),
        "unit_counts": [dict(row.get("counts") or {}) for row in applied.units],
        "confirm_level": applied.confirm_level,
        "restore_point_id": applied.restore_point_id,
        "result": "success",
    }


async def _finalize_run(
    repo: RestoreRepo, run_id: str, *, status: str, error: str
) -> None:
    """把 run 置终态（P0-2）：任何异常都不许留下幽灵 pending 阻塞后续 apply。"""
    report = json.dumps(
        {"run_id": run_id, "status": status, "error": error},
        ensure_ascii=False,
    )
    with contextlib.suppress(Exception):
        await repo.update_run_report(run_id, report, status=status, error=error, finish=True)


@router.post(
    "/site-backup/apply",
    response_model=SiteApplyReport,
    summary="E75 执行（异步作业；四道复核 + 分级确认 + run 记录）",
    dependencies=_PROTECTED,
)
async def apply_restore(payload: SiteApplyRequest, request: Request) -> SiteApplyReport:
    """异步作业：进程锁 → 分级确认 → 四道复核 → 建 run → 后台 apply → 立即回 run_id。

    **复核必须先于建 run**：先建 pending 再复核会命中自己那行（P0-2），首次恢复即
    409 并留下永远 pending 的幽灵行。

    **P1-5 进程内互斥**：并发第二个请求在建 run **之前**被结构化拒绝（409
    ``JOB_CONFLICT`` + ``data.reason=apply_in_progress``，不新增错误码）。锁覆盖整段
    后台作业：这里 acquire、后台任务 finally release；请求中途任何异常由本层 finally
    兜底释放，绝不留下永久占用的互斥位。
    """
    # locked() 与 acquire() 之间没有 await：未上锁时 acquire 立即返回、不让出事件循环，
    # 故这段「检查 + 获取」在单线程 asyncio 下是原子的（不会两个请求同时拿到锁）。
    if _APPLY_LOCK.locked():
        raise JobConflictError(
            "已有全站恢复作业进行中，请等待当前作业结束后重试",
            data={"reason": "apply_in_progress"},
        )
    await _APPLY_LOCK.acquire()
    handed_off = False
    try:
        table = _plan_table(request)
        entry = site_restore_plan.assert_plan_fresh(table, payload.plan_fingerprint)
        _assert_confirm(payload, entry)
        await site_restore_apply.preflight_restore(request.app, entry, table)

        repo = _run_repo(request)
        run_id = await repo.create_run(
            kind="restore", plan_fingerprint=payload.plan_fingerprint,
            write_set=entry.write_set,
        )
        try:
            await repo.update_run_report(
                run_id, json.dumps({"run_id": run_id, "status": "pending"}, ensure_ascii=False),
                status="pending",
            )
        except Exception as exc:  # run 已建但没被后台任务接手 → 必须落终态（P0-2）
            logger.exception("恢复作业登记失败")
            await _finalize_run(repo, run_id, status="failed", error=_safe_run_error(exc))
            raise

        async def _run() -> None:
            try:
                applied = await site_restore_apply.apply_site_restore(
                    request.app, payload.plan_fingerprint, table=table, run_id=run_id,
                    restic_probe=_restic_probe(request),
                )
                if applied.status == "success":
                    await request.app.state.audit.record(
                        AUDIT_SITE_IMPORT, target="site",
                        detail=_import_audit_detail(applied),
                        result="ok",
                    )
            except asyncio.CancelledError:
                await _finalize_run(repo, run_id, status="interrupted", error="恢复作业被中断")
                raise
            except Exception as exc:
                logger.exception("全站恢复后台作业失败：%s", payload.plan_fingerprint[:12])
                await _finalize_run(repo, run_id, status="failed", error=_safe_run_error(exc))
            finally:
                # 与表内 status='running' 双保险：后台作业一结束就放开进程锁。
                if _APPLY_LOCK.locked():
                    _APPLY_LOCK.release()

        task = asyncio.create_task(_run(), name=f"site-restore-apply-{run_id}")
        _APPLY_TASKS.add(task)
        task.add_done_callback(_APPLY_TASKS.discard)
        handed_off = True
        return SiteApplyReport(
            run_id=run_id, status="pending", manifest_short="", restore_point_id=None,
            units=[], write_counts={}, untouched_ok=True, error=None,
        )
    finally:
        if not handed_off and _APPLY_LOCK.locked():
            _APPLY_LOCK.release()


async def shutdown_apply_tasks() -> None:
    """容器 stop 收尾（P1-A）：取消全部在途 apply 后台任务并等待收口，兜底释放进程锁。

    与 :meth:`JobRunner.on_shutdown` 同构——必须在 lifespan 的 ``close_database()``
    **之前**调用：被取消的任务在 ``except CancelledError`` 里要把 run 落
    ``interrupted`` 终态（_finalize_run 落库），若 DB 已关闭会撞 "Connection closed"
    并留下未收口任务（Task exception was never retrieved）。

    取消后任务自身的 finally 会释放 _APPLY_LOCK；这里在 gather 之后再兜底释放一次，
    覆盖「路由已 acquire 但尚未交给 _APPLY_TASKS」的 pre-handoff 窗口——绝不留
    永久互斥位。无在途任务且无残留锁时是 no-op。
    """
    tasks = list(_APPLY_TASKS)
    for task in tasks:
        if not task.done():
            task.cancel()
    if tasks:
        # return_exceptions=True：吞掉 CancelledError 与收尾期异常，保证全部收口。
        await asyncio.gather(*tasks, return_exceptions=True)
    if _APPLY_LOCK.locked():
        _APPLY_LOCK.release()


@router.get(
    "/site-backup/runs/{run_id}",
    response_model=SiteRunReport,
    summary="E76 作业现状（刷新页面唯一真源）",
    dependencies=_PROTECTED,
)
async def get_run(run_id: str, request: Request) -> SiteRunReport:
    row = await _run_repo(request).get_run(run_id)
    if row is None:
        raise NotFoundError("恢复作业不存在")
    return SiteRunReport(**row)


@router.get(
    "/site-backup/runs/{run_id}/stream",
    summary="E77 SSE 进度加速（轮询 run 记录；SSE 不是唯一真源）",
    dependencies=_PROTECTED,
)
async def stream_run(
    run_id: str, request: Request,
    last_event_id: int = Query(default=0, ge=0),
) -> StreamingResponse:
    headers = {
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
        "Connection": "keep-alive",
    }
    heartbeat = float(request.app.state.settings.sse_heartbeat_seconds)
    return StreamingResponse(
        _run_events(_run_repo(request), run_id, last_event_id, heartbeat),
        media_type="text/event-stream",
        headers=headers,
    )


async def _run_events(repo: RestoreRepo, run_id: str, cursor: int, heartbeat: float):
    """report_json 变化即推一帧；进度变化额外推 ``progress`` 帧；终态收流；心跳保活。

    批次 1（B1-5）：apply 逐单元落库后 report_json 会变化多次，故在通用 ``report``
    帧之外，把 ``progress`` 单独成帧，供批次 3 的「单元 x/y」进度区直接消费。
    """
    last_report = None
    last_progress: Any = None
    event_id = max(0, cursor)
    idle = 0.0
    while True:
        row = await repo.get_run(run_id)
        if row is None:
            yield _sse_frame("error", {"reason": "run_not_found"}, event_id + 1)
            return
        report = row.get("report_json")
        if report != last_report:
            last_report = report
            event_id += 1
            idle = 0.0
            try:
                data = json.loads(report or "{}")
            except (ValueError, TypeError):
                data = {}
            yield _sse_frame("report", data, event_id)
            progress = data.get("progress")
            if isinstance(progress, dict) and progress != last_progress:
                last_progress = progress
                event_id += 1
                yield _sse_frame(
                    "progress",
                    {"progress": progress, "status": row["status"]},
                    event_id,
                )
        if row["status"] in RUN_TERMINAL:
            event_id += 1
            yield _sse_frame(
                "error" if row["status"] in ("failed", "interrupted") else "done",
                {"status": row["status"], "error": row.get("error")},
                event_id,
            )
            return
        if idle >= heartbeat:
            idle = 0.0
            yield ": keep-alive\n\n"
        await asyncio.sleep(_SSE_POLL_SECONDS)
        idle += _SSE_POLL_SECONDS


def _sse_frame(event: str, data: dict[str, Any], event_id: int) -> str:
    return f"id: {event_id}\nevent: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


# ---------------------------------------------------------------- 恢复点 / 回滚


@router.get(
    "/site-backup/restore-points",
    response_model=list[SiteRestorePointOut],
    summary="E78 恢复点列表（时间 / 短码 / 单元显示名 / 状态）",
    dependencies=_PROTECTED,
)
async def list_restore_points(request: Request) -> list[SiteRestorePointOut]:
    # 列表完全由磁盘真值决定：被淘汰的目录不再显示，也不另造「已被淘汰」行。
    rows = await asyncio.to_thread(
        site_restore_rollback.list_points, request.app.state.settings
    )
    return [SiteRestorePointOut(**row) for row in rows]


@router.post(
    "/site-backup/restore-points/{point_id}/rollback",
    response_model=SiteRollbackReport,
    summary="E79 成功后回滚（先留新代 + site.rollback 审计）",
    dependencies=_PROTECTED,
)
async def rollback_restore(point_id: str, request: Request) -> SiteRollbackReport:
    report = await site_restore_rollback.rollback_site_restore(request.app, point_id)
    return SiteRollbackReport(**report.as_response())


@router.post(
    "/site-backup/restore-points/{point_id}/evict-request",
    response_model=SiteRestorePointOut,
    summary="E82 恢复点待清理打标 / 撤销（仅 manual 现场；删除前一直可撤销）",
    dependencies=_PROTECTED,
)
async def request_point_eviction(
    point_id: str,
    payload: SiteEvictRequest,
    request: Request,
) -> SiteRestorePointOut:
    """M1 D-1′：打标本身**不删任何东西**，实际删除只在每日周期复核后执行。

    只允许 ``phase=manual``（事故现场）打标；``pending`` / ``interrupted`` 与它
    同为 ``unavailable``，故后端按 phase 判定而不信前端状态码。撤销直接删标记键，
    目录不存在 / state.json 损坏 → 404（不伪造点、不建目录）。
    """
    settings = request.app.state.settings
    summaries = await asyncio.to_thread(restore_fs.list_restore_points, settings)
    target = next((row for row in summaries if str(row["point_id"]) == point_id), None)
    if target is None:
        raise NotFoundError(
            "恢复点不存在或已损坏，请刷新列表后重试",
            data={"reason": "point_unavailable", "point_id": point_id},
        )
    if str(target.get("phase") or "") != restore_fs.PHASE_MANUAL:
        raise ValidationError(
            "只有需人工处置的现场可以标记清理",
            data={"reason": "phase_not_manual", "point_id": point_id},
        )
    written = await asyncio.to_thread(
        restore_fs.set_evict_request, settings, point_id, requested=payload.requested
    )
    if not written:
        raise NotFoundError(
            "恢复点状态不可读，请刷新列表后重试",
            data={"reason": "point_state_unreadable", "point_id": point_id},
        )
    rows = await asyncio.to_thread(site_restore_rollback.list_points, settings)
    row = next((item for item in rows if item["point_id"] == point_id), None)
    if row is None:  # 打标成功却读不回来：不静默返回空行
        raise NotFoundError(
            "恢复点状态不可读，请刷新列表后重试",
            data={"reason": "point_state_unreadable", "point_id": point_id},
        )
    return SiteRestorePointOut(**row)


__all__ = ["router"]
