"""全站恢复 v2 的回滚引擎 + 恢复点列表（W7，纯新增、未接线）。

职责（设计 §10.9.6 / ADR 0004 决策 5 / PRD R-028-07 / US-028-06）：

- :func:`list_points` —— 恢复点列表（时间 / manifest 短码 / 涉及单元**显示名** /
  机读状态码 `status_code`：available / used / unavailable；文案由前端 i18n 决定）。
  R-028-02 的「单元标识对用户不可见」在此
  收口：列表只回 state.json 的 `unit_names`（W6 已改为 meta 的 display_name）。
- :func:`rollback_site_restore` —— 成功后也可回滚：①前置（点存在 / 可回滚 /
  无活跃作业 / 无其它在跑的恢复）②**先留新的一代**（回滚前现场，滚错了还能滚
  回来）③单事务把写集恢复成 db.json.tables 的旧行（jobs 旧行必须回写，D8）
  ④旧文件字节还原 ⑤未触碰面 sha256 前后对比 ⑥被用掉的那一代转「已被使用」
  ⑦新代 committed + 淘汰第 4 代 + 写审计 `site.rollback`。

「回滚本身也是一次 apply」在本模块的含义：复用 W3 的 `WriteSet` / `replace_unit` /
`untouched_digest` / `restore_jobs` 与 W6 的 `snapshot_restore_files` /
`_restore_point_files` / `_hot_reload`，**不写第二套写入路径**；唯一差别是
`state` 来自恢复点 db.json.tables 而不是解密包。

错误码口径（硬约束 4）：本波 ERROR_STATUS 仍 34，复用 404 `NOT_FOUND` /
409 `JOB_CONFLICT` / 422 `SitePackInvalidError` / 500 `InternalError`；
`SITE_PLAN_STALE` / `SITE_PACK_LEGACY` 留 W8。

纪律：A1（DB 只经 RestoreRepo，jobs 回写走其受控出口）、A5（全部写经
Database.transaction）、S3（报告 / 审计 / 日志不含凭据值 / 条目 ID / config key
名 / 口令 / 包原文）、C8（时间语义只走 utils/time）；阻塞 IO 由 asyncio.to_thread
卸载。审计 detail 只含短码 / 单元**显示名** / 恢复点名 / 结果（§10.9.8）。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from app.constants import AUDIT_SITE_ROLLBACK, ERROR_STATUS
from app.db.repositories.restore_repo import RestoreRepo, WriteSet
from app.errors import InternalError, JobConflictError, NotFoundError, SitePackInvalidError
from app.services import restore_fs, site_restore_apply, site_restore_cleanup

__all__ = [
    "RollbackReport",
    "list_points",
    "rollback_site_restore",
]

STATUS_AVAILABLE = "available"   # 可回滚
STATUS_USED = "used"             # 已被使用（回滚用掉的一代）

# E78 列表的机读状态码（打磨 #10 / P2-8 收口）：前端一律按 status_code 判定，
# 展示文案只由 i18n 的 pointStatus.* 决定，后端不再产中文字面量当协议值。
POINT_AVAILABLE = "available"
POINT_USED = "used"
POINT_UNAVAILABLE = "unavailable"
POINT_MARKED = "marked"      # M1：manual 点已人工打标，待每日周期复核删除
POINT_EVICTED = "evicted"    # M1：目录已淘汰（由墓碑表派生，不再是「点开就 404」）


@dataclass
class RollbackReport:
    """回滚结果（W8 映射为 API 报告；不含凭据 / 条目 ID / key 名 / 口令）。"""

    point_id: str
    new_point_id: str
    status: str
    manifest_short: str
    unit_names: list[str] = field(default_factory=list)
    write_counts: dict[str, int] = field(default_factory=dict)
    untouched_ok: bool = True
    evicted: list[str] = field(default_factory=list)
    error: str | None = None

    def as_response(self) -> dict[str, Any]:
        return {
            "point_id": self.point_id,
            "new_point_id": self.new_point_id,
            "status": self.status,
            "manifest_short": self.manifest_short,
            "unit_names": list(self.unit_names),
            "write_counts": dict(self.write_counts),
            "untouched_ok": self.untouched_ok,
            "evicted": list(self.evicted),
            "error": self.error,
        }

    def as_audit_detail(self) -> dict[str, Any]:
        """site.rollback 审计 detail（§10.9.8 上限：短码 + 单元名 + 恢复点名 + result）。"""
        return {
            "manifest_short": self.manifest_short,
            "point_id": self.point_id,
            "new_point_id": self.new_point_id,
            "units": len(self.unit_names),
            "unit_names": list(self.unit_names),
            "result": self.status,
        }


def _write_set_from_state(state: dict[str, Any]) -> WriteSet:
    """从恢复点 state.json 的写集还原 WriteSet（W6 存的是真实 repo_id 的 dict）。"""
    payload = dict(state.get("write_set") or {})
    return WriteSet(
        repo_ids=tuple(str(rid) for rid in payload.get("repo_ids") or ()),
        config_keys=tuple(str(key) for key in payload.get("config_keys") or ()),
        admin=bool(payload.get("admin")),
        forms=bool(payload.get("forms")),
    )


def _state_from_tables(tables: dict[str, Any]) -> dict[str, Any]:
    """db.json.tables（旧行）→ replace_unit 期望的 state；admin 取单行或 None。"""
    admin_rows = list(tables.get("admin_account") or ())
    return {
        "repos": list(tables.get("repos") or ()),
        "backup_tasks": list(tables.get("backup_tasks") or ()),
        "config": list(tables.get("config") or ()),
        "rclone_credential_forms": list(tables.get("rclone_credential_forms") or ()),
        "admin_account": dict(admin_rows[0]) if admin_rows else None,
    }


def _point_state(settings: Any, point_id: str) -> dict[str, Any] | None:
    """读恢复点；目录不存在 / 坏 json / 已被用掉 / 非 committed 一概拒（fail-closed）。"""
    point = restore_fs.read_restore_point(settings, point_id)
    if point is None:
        return None
    state = point["state"]
    if state.get("phase") != restore_fs.PHASE_COMMITTED:
        return None  # pending / interrupted / manual / rolled_back 都不允许回滚
    if state.get("status", STATUS_AVAILABLE) != STATUS_AVAILABLE:
        return None
    return point


def list_points(
    settings: Any,
    *,
    evictions: Sequence[Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """恢复点列表（R-028-07）：时间 / 短码 / 涉及单元**显示名** / 状态。

    状态映射：`phase=committed` + `status=available` → `available`；`status=used`
    → `used`（目录保留、`phase` 仍为 committed，避免启动期误判为未收敛点）；
    `phase=manual` 且已打标 → `marked`（第 5 个机读码，不新增 phase）。

    M1：被淘汰的目录已不存在，改由**墓碑表**（迁移 0012）派生 `evicted` 行，
    不再靠前端「曾见过但已不在列表」臆测。墓碑行只有短码与淘汰时间，其余
    显示字段一律置空 / 中性，不伪造单元名或指纹。``evictions`` 由路由从
    ``RestoreRepo.list_point_evictions()`` 注入，本函数保持纯同步、不碰 DB。
    """
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in restore_fs.list_restore_points(settings):
        phase = str(row.get("phase") or "")
        status = str(row.get("status") or STATUS_AVAILABLE)
        requested_at = row.get("evict_requested_at")
        # 打标入口只对「事故现场」开放：pending / interrupted 与 manual 同为
        # unavailable，前端无法区分，故由后端派生唯一判据（不暴露 phase 原文）。
        can_evict = phase == restore_fs.PHASE_MANUAL and status != STATUS_USED
        if can_evict and requested_at:
            ui_code = POINT_MARKED
        elif status == STATUS_USED:
            ui_code = POINT_USED
        elif phase == restore_fs.PHASE_COMMITTED:
            ui_code = POINT_AVAILABLE
        else:
            ui_code = POINT_UNAVAILABLE  # pending / interrupted / manual：启动期未收敛
        pid = str(row["point_id"])
        seen.add(pid)
        out.append(
            {
                "point_id": pid,
                "created_at": row.get("created_at"),
                "manifest_short": row.get("manifest_short"),
                "unit_names": list(row.get("unit_names") or ()),
                "status_code": ui_code,
                "kind": row.get("kind"),
                "evict_requested_at": str(requested_at) if requested_at else None,
                "can_request_evict": can_evict,
            }
        )
    for row in evictions or ():
        pid = str(row["point_id"])
        if pid in seen:
            continue  # 目录仍在（例如手工重建同名目录）：磁盘真值优先
        out.append(
            {
                "point_id": pid,
                "created_at": str(row.get("evicted_at") or "") or None,
                "manifest_short": None,
                "unit_names": [],
                "status_code": POINT_EVICTED,
                "kind": None,
                "evict_requested_at": None,
                "can_request_evict": False,
            }
        )
    return out


async def rollback_site_restore(app: Any, point_id: str) -> RollbackReport:
    """成功后回滚：先留新代 → 恢复写集旧行 + 旧文件 → 标记被用代 → 审计。

    Args:
        app: FastAPI 实例（app.state.settings / db / audit / scheduler）。
        point_id: 恢复点目录名（W4 `list_restore_points` 的 `point_id`）。

    Returns:
        RollbackReport（不含任何凭据 / 条目 ID / 口令）。

    Raises:
        NotFoundError: 恢复点不存在 / 内容损坏 / 已被用掉 / 未 committed。
        JobConflictError: 活跃作业 / 已有全站恢复在跑（互斥双保险）。
        SitePackInvalidError: 恢复点 db.json 内容损坏（写集越界亦归此，422）。
        InternalError: 未触碰面校验失败 / 事务异常（恢复点保留，启动期可收敛）。
    """
    settings = app.state.settings
    point = await asyncio.to_thread(_point_state, settings, point_id)
    if point is None:
        raise NotFoundError(
            "恢复点不存在或已不可回滚，请在列表中刷新后重试",
            data={"reason": "point_unavailable", "point_id": point_id},
        )

    state = point["state"]
    # tables = 本次 apply 之前的旧行（回滚要恢复到的状态）；target = apply 之后的状态。
    tables = dict(point["db"].get("tables") or {})
    write_set = _write_set_from_state(state)
    if not write_set.repo_ids and not write_set.config_keys and not write_set.admin and not write_set.forms:
        raise SitePackInvalidError(
            "恢复点写集为空，无法回滚",
            data={"reason": "empty_write_set", "point_id": point_id},
        )

    repo = RestoreRepo(app.state.db)
    # 互斥：无 running/pending 全站恢复作业 + 无活跃 jobs（与 apply 第④道同口径）
    active_runs = await repo.active_runs()
    if active_runs:
        raise JobConflictError("已有全站恢复作业进行中", data={"run_id": active_runs[0]["id"]})
    probe = await repo.plan_probe()
    if probe["active_jobs"]:
        raise JobConflictError(
            "有 running/pending 作业，回滚已中止",
            data={"active_jobs": [dict(row) for row in probe["active_jobs"]]},
        )

    manifest_short = str(state.get("manifest_short") or "")
    unit_names = [str(name) for name in state.get("unit_names") or ()]
    report = RollbackReport(
        point_id=point_id, new_point_id="", status="running",
        manifest_short=manifest_short, unit_names=unit_names,
    )

    # ① 先留新的一代（回滚前现场）：滚错了还能滚回来。抄集 = 写集，
    #    与 W6 apply 用同一份 snapshot_restore_files（真实 repo_id，不透明句柄不入场）。
    #    before_rows / files 是**当前现场**（apply 已写入后的状态），只作新代的 tables；
    #    真正要写回 DB 的是被用掉那一代的 db.json.tables（apply 之前的现场）。
    before_digest = await repo.untouched_digest(write_set)
    before_rows = await repo.snapshot_write_set(write_set)
    # P1-6：新代必须继承被用代的「文件面写集」，否则「滚错了再滚回来」会把未选
    # global 的 conf / rclone.pass 也抄进来、下次还原时写域外文件（R-028-06）。
    # 老恢复点没有该键 → None = 兼容全量抄录。
    faces = state.get("file_faces")
    files = await asyncio.to_thread(
        site_restore_apply.snapshot_restore_files, settings, tuple(write_set.repo_ids),
        file_faces=faces,
    )
    new_snapshot = _state_from_tables(tables)
    # 新代的 db.json：tables = 回滚前现场（before_rows，供「滚错了再滚回来」），
    # target = 回滚完成后的 DB 状态 = 被用代的旧行（tables 字段）。两者顺序与 W6
    # apply 的「旧行 → 目标行」一致，启动期收敛才能把「DB 已等于回滚后状态」判成
    # 纯标记修复，而不是误报人工处置。
    new_target = {
        "repos": list(tables.get("repos") or ()),
        "backup_tasks": list(tables.get("backup_tasks") or ()),
        "config": list(tables.get("config") or ()),
        "admin_account": list(tables.get("admin_account") or ()),
    }
    plan_fp = str(state.get("plan_fingerprint") or "")
    new_point_id = await asyncio.to_thread(
        restore_fs.create_restore_point,
        settings,
        kind="rollback",
        unit_names=unit_names,
        plan_fingerprint=plan_fp,
        manifest_short=manifest_short,
        write_set=json.loads(write_set.as_json()),
        tables=before_rows,
        target=new_target,
        files=files,
        file_faces=faces,
    )
    report.new_point_id = new_point_id

    try:
        # ② 单事务：把写集恢复成被用代的旧行（jobs 旧行必须回写，D8），再对账未触碰面。
        async with app.state.db.transaction() as tx:
            counts = await repo.replace_unit(tx, write_set, new_snapshot)
            counts["jobs"] = await repo.restore_jobs(tx, write_set, list(tables.get("jobs") or ()))
        report.write_counts = counts

        after_digest = await repo.untouched_digest(write_set)
        report.untouched_ok = before_digest == after_digest
        if not report.untouched_ok:
            raise InternalError(
                "域外零触碰校验失败：未选单元的数据发生了变化",
                data={"reason": "untouched_changed"},
            )

        # ③ 旧文件字节还原（value=None 表示原先不存在，删除目标文件）。
        await asyncio.to_thread(site_restore_apply._restore_point_files, settings, point)

        # ④ 被用掉的那一代转「已被使用」；新代 committed + 淘汰第 4 代。
        # 保持 phase=committed：改别的 phase 会被 W6 pending_restore_points 当成
        # 「未收敛点」在启动期误判；能否再回滚由 status 判定（_point_state 已拦）。
        await asyncio.to_thread(
            restore_fs.mark_restore_point, settings, point_id,
            phase=restore_fs.PHASE_COMMITTED, status=STATUS_USED,
        )
        await asyncio.to_thread(
            restore_fs.mark_restore_point, settings, new_point_id,
            phase=restore_fs.PHASE_COMMITTED, status=STATUS_AVAILABLE,
        )
        # M1：走编排层补墓碑 + restore_point.purge 审计（非周期路径跳过 manual / marked）。
        report.evicted = await site_restore_cleanup.evict_points(
            repo=RestoreRepo(app.state.db),
            settings=settings,
            audit=getattr(app.state, "audit", None),
            config=getattr(app.state, "config_repo", None),
            periodic=False,
        )

        # ⑤ 热生效（逐个钩子独立 try；未触碰 admin 不清会话、不登出）。
        await site_restore_apply._hot_reload(app, write_set)
        report.status = "success"
    except BaseException as exc:
        report.status = "failed"
        report.error = str(getattr(exc, "message", None) or str(exc))[:300]
        # 新代保持 pending → 启动期收敛可判定；被用代保持 available 可重试。
        if isinstance(exc, JobConflictError | NotFoundError | SitePackInvalidError | InternalError):
            raise
        raise InternalError(
            "回滚执行失败，已保留恢复点供启动期收敛",
            data={"point_id": point_id, "new_point_id": new_point_id},
        ) from exc

    # ⑥ 审计 site.rollback（S6 30 → 31；detail 只含短码 / 单元名 / 恢复点名 / result）。
    audit = getattr(app.state, "audit", None)
    if audit is not None:
        # 审计写入失败不推翻已完成的回滚（与旧导入埋点同款容错，不静默吞其他异常）。
        with contextlib.suppress(Exception):
            await audit.record(AUDIT_SITE_ROLLBACK, detail=report.as_audit_detail())
    return report


# W8 已把 ERROR_STATUS 34 → 35（+SITE_PACK_LEGACY / +SITE_PLAN_STALE /
# −SITE_TARGET_NOT_EMPTY）；本断言只防误加第 36 个码，不钉死历史数字。
assert len(ERROR_STATUS) == 35
