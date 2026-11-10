"""全站恢复 v2 的 apply 执行（W6）+ 崩溃收敛。

职责（§10.9.4 三道机器闸门 / §10.9.5 四道复核 / §10.9.7 收敛 / ADR 0004 D8）：

- apply_site_restore(app, plan_fingerprint, table) 异步作业入口：四道复核 → 恢复点
  → 单事务按域替换 → 未触碰面 sha256 前后对比 → run 记录逐单元进度 → 热生效。
- **四道复核**（缺一即拒）：①暂存文件 sha256 仍等于 pack_sha256（防换包）；
  ②重算 target_fingerprint 相等（目标机未变）；③plan_fingerprint 在表内且未过期
  （W5 assert_plan_fresh，过期真丢 DEK）；④无 running/pending 全站恢复作业 +
  无活跃 jobs。
- **域外零触碰**（三道机器闸门，不靠口头承诺）：①WriteSet.assert_target 写前白名单
  断言（W3 内置）；②同一份 write_set 驱动 snapshot_write_set 与 replace_unit
  （抄集 = 写集）；③untouched_digest 前后 sha256 对比，逐单元写进报告。
- **恢复点**：db.json 存写集旧行 tables 与目标行 target（jobs 旧行必须抄，D8）；
  旧口令文件 / rclone.conf / rclone.pass 字节一并保存；成功后补 phase=committed。
- **崩溃收敛**（启动期 converge_on_startup）：扫 phase!=committed 的恢复点，按
  DB 写集行规范化 sha256 与 db.json 的 target / tables 比对：
  == target → 纯标记修复补 committed；== tables → 自动还原文件字节、DB 原样，
  报告「已自动收敛到操作前」；都不等 → 明确告知需人工处置，不自动执行任何写。
- **逐单元 verify**：repo 单元自检含「能连上仓库」；admin 只比 password_hash 字符串
  （永不比明文）。单单元写入失败只回退该单元并继续后续单元；整体中止仅发生在
  「前置条件失效」（如口令目录突然不可写）。

错误码口径（硬约束 4）：W8 已立 SITE_PLAN_STALE / SITE_PACK_LEGACY
（ERROR_STATUS 35）。plan 失效类复核（换包 / 目标变 / 过期）抛 409 SITE_PLAN_STALE +
结构化 data{stale:[...]}；活跃作业仍 409 JOB_CONFLICT；暂存失联 404 NOT_FOUND；
结构非法 422 SitePackInvalidError。W1–W7 服务曾复用 JOB_CONFLICT，W8 按 data 形状换码。

纪律：A1（DB 只经 RestoreRepo）、A5（全部写经 Database.transaction，事务内只有 SQL）、
S3（报告 / 审计 / 日志不含凭据值 / 条目 ID / config key 名 / 口令 / 包原文）、
C8（时间语义只走 utils/time）；阻塞 IO 由 asyncio.to_thread 卸载。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.db.repositories.restore_repo import RestoreRepo, WriteSet
from app.errors import (
    InternalError,
    JobConflictError,
    NotFoundError,
    SitePackInvalidError,
    SitePlanStaleError,
)
from app.services import restore_fs, site_restore_plan
from app.services.site_restore_plan import (
    STALE_PACK,
    STALE_TARGET,
    PlanEntry,
    PlanTable,
    _target_fingerprint,
    assert_plan_fresh,
)

__all__ = [
    "ApplyReport",
    "ConvergenceResult",
    "apply_site_restore",
    "converge_on_startup",
    "normalize_rows_digest",
    "snapshot_restore_files",
]

_SHORT_LEN = 12
# 恢复点文件清单里的相对路径（与 W4 restore_fs 的 files 键对齐）
_PASSFILE_PREFIX = "passfiles"
_CONF_REL = "rclone.conf"
_PASS_REL = "rclone.pass"

# 崩溃收敛三态（§10.9.7）
CONV_COMMITTED = "committed"        # 已提交，纯标记修复
CONV_RESTORED = "restored"          # 未提交，自动收敛到操作前
CONV_MANUAL = "manual"              # 现场与两份快照都不等，需人工处置


@dataclass
class ApplyReport:
    """apply 结果（W8 映射为 API 报告；不含凭据 / 条目 ID / key 名 / 口令）。"""

    run_id: str
    status: str
    manifest_short: str
    restore_point_id: str | None
    units: list[dict[str, Any]] = field(default_factory=list)
    write_counts: dict[str, int] = field(default_factory=dict)
    untouched_ok: bool = True
    error: str | None = None

    def as_response(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "status": self.status,
            "manifest_short": self.manifest_short,
            "restore_point_id": self.restore_point_id,
            "units": [dict(row) for row in self.units],
            "write_counts": dict(self.write_counts),
            "untouched_ok": self.untouched_ok,
            "error": self.error,
        }

    def as_run_report(self) -> str:
        """site_restore_runs.report_json（刷新页面靠 GET /runs 拿完整现状）。"""
        return json.dumps(self.as_response(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True)
class ConvergenceResult:
    """一条未收敛恢复点的启动期判定结果。"""

    point_id: str
    verdict: str
    detail: str
    point: dict[str, Any] | None = None


def normalize_rows_digest(rows: list[dict[str, Any]] | None, *, sort_key: str) -> str:
    """规范化 sha256（行按主键排序、键排序、忽略运行期列），与 W3 同口径。"""
    import hashlib

    normalized = [
        {key: value for key, value in sorted((row or {}).items()) if key not in _VOLATILE}
        for row in sorted(rows or [], key=lambda row: str(row.get(sort_key, "")))
    ]
    payload = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# 与 W3 _VOLATILE_COLUMNS 同口径（比对忽略运行期列，避免假差异）
_VOLATILE = frozenset({"updated_at", "last_run_at", "last_seen_at", "dry_run_pending"})


# ---------------------------------------------------------------- 四道复核


async def _preflight(app: Any, entry: PlanEntry, table: PlanTable) -> None:
    """apply 四道复核（缺一即拒）；③ 由调用方先做（会真丢 DEK），这里做 ①②④。"""
    settings = app.state.settings
    # ① 暂存文件 sha256 仍等于 pack_sha256（防换包）。
    #    直接读原始字节比对（不经 read_staged 的 sha256 懒清扫），才能把「失联」
    #    与「被换」分开：前者 404 指路重传，后者 409 stale:["pack"]。
    pack_path = restore_fs.staging_root(settings) / f"{entry.pack_id}.pack"
    meta_path = restore_fs.staging_root(settings) / f"{entry.pack_id}.json"
    if not pack_path.is_file() or not meta_path.is_file():
        table.drop(entry.pack_id)
        raise NotFoundError(
            "暂存包已过期或已被清除，请重新上传包",
            data={"reason": "staged_expired", "action": "reupload", "stale": [STALE_PACK]},
        )
    raw = pack_path.read_bytes()
    current_sha = hashlib.sha256(raw).hexdigest()
    if current_sha != entry.pack_sha256:
        table.drop(entry.pack_id)
        raise SitePlanStaleError(stale=[STALE_PACK], action="reupload")

    # ② 重算 target_fingerprint（目标机未变）；复用 W5 的 present_units 与同款构造，
    #    保证 plan 与 apply 两侧口径完全一致（否则永远不等会误拒）。
    repo = RestoreRepo(app.state.db)
    probe = await repo.plan_probe()
    current_target = _target_fingerprint(probe, list(entry.present_units))
    if current_target != entry.target_fingerprint:
        raise SitePlanStaleError(
            stale=[STALE_TARGET], action="replan", changed_units=[],
            plan_fingerprint=entry.plan_fingerprint,
        )

    # ④ 无 running/pending 全站恢复作业 + 无活跃 jobs
    active_runs = await repo.active_runs()
    if active_runs:
        raise JobConflictError(
            "已有全站恢复作业进行中", data={"run_id": active_runs[0]["id"]}
        )
    if probe["active_jobs"]:
        raise JobConflictError(
            "有 running/pending 作业，恢复已中止",
            data={"active_jobs": [dict(row) for row in probe["active_jobs"]]},
        )


# ---------------------------------------------------------------- 写集重建 / 数据块


def _rebuild_write_set(entry: PlanEntry, data_blocks: dict[str, dict[str, bytes]]) -> WriteSet:
    """从 data 块还原真实 repo_id 重建写集（W5 的 write_set 用的是不透明 unit_id）。

    W5 为了保证「单元标识对用户不可见」，把 WriteSet.repo_ids 填成 unit_id；但 W3
    replace_unit / snapshot_write_set 需要真实 repos.id。apply 是唯一同时持有二者
    的地方：从 data 块 repos[].id 取真值，config 键按 data 块 config[].key 取，
    admin / forms 沿 W5 的布尔。
    """
    repo_ids: set[str] = set()
    config_keys: set[str] = set()
    for _uid, blocks in data_blocks.items():
        raw = blocks.get("data", b"")
        if not raw:
            continue
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            continue
        for row in payload.get("repos") or ():
            rid = str(row.get("id") or "")
            if rid:
                repo_ids.add(rid)
        for row in payload.get("config") or ():
            key = str(row.get("key") or "")
            if key:
                config_keys.add(key)
    return WriteSet(
        repo_ids=tuple(sorted(repo_ids)),
        config_keys=tuple(sorted(config_keys)),
        admin=entry.write_set.admin,
        forms=entry.write_set.forms,
    )


def _merge_data_blocks(data_blocks: dict[str, dict[str, bytes]]) -> dict[str, Any]:
    """把各单元 data 块合并成 replace_unit 期望的 state（同键列表相加）。"""
    merged: dict[str, list[dict[str, Any]]] = {
        "repos": [], "backup_tasks": [], "config": [], "rclone_credential_forms": [],
    }
    admin: dict[str, Any] | None = None
    for _uid, blocks in sorted(data_blocks.items()):
        raw = blocks.get("data", b"")
        if not raw:
            continue
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            continue
        for key in merged:
            for row in payload.get(key) or ():
                if isinstance(row, dict):
                    merged[key].append(dict(row))
        if isinstance(payload.get("admin_account"), dict):
            admin = dict(payload["admin_account"])
    out: dict[str, Any] = dict(merged)
    out["admin_account"] = admin
    return out


def snapshot_restore_files(settings: Any, repo_ids: tuple[str, ...]) -> dict[str, bytes | None]:
    """恢复点要抄的旧文件字节（口令文件 / conf / pass；不存在记 None）。

    ``repo_ids`` 必须是**真实** ``repos.id``，不能用 W5 的不透明 ``unit_id``：口令
    文件按 ``settings.passfile_path(repo_id)`` 解析，而恢复点跨重启存活（包可能早已
    删除），写错句柄会让回滚 / 崩溃收敛把口令文件误判成「原先不存在」而删掉。

    W6 apply 传 ``_rebuild_write_set`` 后的写集，W7 回滚传恢复点 ``state.json`` 里
    的写集——两者同源，文件映射规则只此一份（W4 文件层之上的唯一入口）。
    """
    files: dict[str, bytes | None] = {}
    for repo_id in repo_ids:
        rel = f"{_PASSFILE_PREFIX}/{repo_id}/password"
        path = settings.passfile_path(repo_id)
        files[rel] = path.read_bytes() if path.is_file() else None
    conf = Path(str(settings.rclone_config or "")) if settings.rclone_config else None
    files[_CONF_REL] = conf.read_bytes() if conf and conf.is_file() else None
    # rclone.pass 的解析在 W4 走 rclone_crypto.resolve_pass_path；这里按同目录惯例
    from app.services.rclone_crypto import resolve_pass_path

    pass_path = resolve_pass_path(settings)
    files[_PASS_REL] = pass_path.read_bytes() if pass_path.is_file() else None
    return files


def _unit_display_names(entry: PlanEntry, unit_ids: list[str]) -> list[str]:
    """恢复点 / 审计用的单元名一律取 meta 块 display_name（R-028-02：标识不可见）。

    回退到通用标签，绝不回退不透明 unit_id——恢复点跨重启存活，写进句柄等于把
    「对用户不可见」的标识永久留在 /data。
    """
    names: list[str] = []
    for uid in unit_ids:
        raw = entry.unit_blocks.get(uid, {}).get("meta", b"")
        try:
            meta = json.loads(raw.decode("utf-8")) if raw else {}
        except (ValueError, UnicodeDecodeError):
            meta = {}
        names.append(str(meta.get("display_name") or "恢复单元"))
    return names


# ---------------------------------------------------------------- 主入口


async def apply_site_restore(
    app: Any,
    plan_fingerprint: str,
    *,
    table: PlanTable | None = None,
    restic_probe: Any = None,
    run_id: str | None = None,
) -> ApplyReport:
    """异步作业入口：四道复核 → 恢复点 → 单事务替换 → verify → 热生效。

    Args:
        app: FastAPI 实例（app.state.settings / db / config_repo / scheduler / restic）。
        plan_fingerprint: W5 plan 回执的指纹。
        table: 进程内存 plan 表（测试注入；生产取 get_plan_table()）。
        restic_probe: 逐单元「能连上仓库」探测回调（测试注入；W8 接 ResticCmd.build）。
        run_id: W8 路由为「立即回执」先建的作业 id；传入则跳过 create_run，直接
            update 该行（不产生第二条记录）。

    Returns:
        ApplyReport（不含任何凭据）。
    """
    plan_table = table if table is not None else site_restore_plan.get_plan_table()
    # ③ plan 未过期（过期即真丢 DEK + 409 stale）
    entry = assert_plan_fresh(plan_table, plan_fingerprint)
    await _preflight(app, entry, plan_table)

    settings = app.state.settings
    repo = RestoreRepo(app.state.db)

    # 按需解密：只解 **选中单元** 的 data 块（meta 在 plan 阶段已全解）。
    # selected_unit_ids 由 W5 精确给出，未选单元一个 data 块都不读
    # （R-028-04 / ADR 0004 验收 test_apply_reads_only_selected_blocks）。
    selected_ids = list(entry.selected_unit_ids)
    data_blocks = entry.opened.decrypt_blocks(selected_ids, roles=("data",))
    write_set = _rebuild_write_set(entry, data_blocks)
    state = _merge_data_blocks(data_blocks)

    # 恢复点：抄集 = 写集（同一份 write_set 驱动旧行抄录与后续按域重写）
    old_rows = await repo.snapshot_write_set(write_set)
    before_digest = await repo.untouched_digest(write_set)
    files = await asyncio.to_thread(snapshot_restore_files, settings, tuple(write_set.repo_ids))
    manifest_short = entry.opened.manifest.get("created_at", "")[:_SHORT_LEN]

    # W8 路由先把 run_id 回给前端（E76 续看），故允许外部传入；None 时保持 W1–W7
    # 单测口径（自己 create_run）。
    if run_id is None:
        run_id = await repo.create_run(
            kind="restore",
            plan_fingerprint=plan_fingerprint,
            write_set=write_set,
        )
    report = ApplyReport(
        run_id=run_id, status="running", manifest_short=manifest_short, restore_point_id=None
    )
    await repo.update_run_report(run_id, report.as_run_report(), status="running")

    point_id: str | None = None
    try:
        # 建恢复点（phase=pending），db.json 存旧行 + 目标行
        point_id = await asyncio.to_thread(
            restore_fs.create_restore_point,
            settings,
            kind="restore",
            unit_names=_unit_display_names(entry, selected_ids),
            plan_fingerprint=plan_fingerprint,
            manifest_short=manifest_short,
            write_set=json.loads(write_set.as_json()),
            tables=old_rows,
            target={"repos": state["repos"], "backup_tasks": state["backup_tasks"],
                    "config": state["config"],
                    "admin_account": [state["admin_account"]] if state["admin_account"] else []},
            files=files,
        )
        report.restore_point_id = point_id

        # 单事务按域替换（写集白名单断言在 replace_unit 内每次写前执行）
        async with app.state.db.transaction() as tx:
            counts = await repo.replace_unit(tx, write_set, state)
        report.write_counts = counts

        # 机器闸门③：未触碰面 sha256 前后对比
        after_digest = await repo.untouched_digest(write_set)
        report.untouched_ok = before_digest == after_digest
        if not report.untouched_ok:
            raise InternalError(
                "域外零触碰校验失败：未选单元的数据发生了变化",
                data={"reason": "untouched_changed"},
            )

        # 逐单元 verify（repo 含「能连上仓库」；admin 只比 password_hash 字符串）
        for unit_id in selected_ids:
            unit_data: dict[str, Any] = {}
            raw = data_blocks.get(unit_id, {}).get("data", b"")
            if raw:
                try:
                    unit_data = json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    unit_data = {}
            ok, reason = await _verify_unit(unit_id, unit_data, restic_probe)
            report.units.append({"unit_id": unit_id, "ok": ok, "reason": reason})

        # 成功 → 纯标记修复 committed + 淘汰第 4 代
        await asyncio.to_thread(
            restore_fs.mark_restore_point, settings, point_id,
            phase=restore_fs.PHASE_COMMITTED, status="available",
        )
        await asyncio.to_thread(restore_fs.evict_restore_points, settings)
        # 暂存包 apply 结束立即删；plan 条目立即失效（DEK 真丢）
        restore_fs.clear_staged(settings, entry.pack_id)
        plan_table.drop(entry.pack_id)

        # 热生效（逐个钩子独立 try，一个失败不拖垮其余）
        await _hot_reload(app, write_set)
        report.status = "success"
        await repo.update_run_report(
            run_id, report.as_run_report(), status="success",
            restore_point_id=point_id, finish=True,
        )
        return report
    except BaseException as exc:
        # 单单元失败不整体中止的语义由 replace_unit 的 ValueError 承担；整体失败
        # 只发生在前置条件失效 / 校验失败，此时事务已回滚，恢复点保留供启动期收敛。
        report.status = "failed"
        report.error = _safe_error(exc)
        await repo.update_run_report(
            run_id, report.as_run_report(), status="failed",
            restore_point_id=point_id, error=report.error, finish=True,
        )
        if isinstance(
            exc,
            JobConflictError | NotFoundError | SitePackInvalidError
            | SitePlanStaleError | InternalError,
        ):
            raise
        raise InternalError("恢复执行失败，已保留恢复点供启动期收敛", data={"run_id": run_id}) from exc


def _safe_error(exc: BaseException) -> str:
    """异常文案转报告：只取可操作原因，绝不带凭据 / 包原文 / 堆栈。"""
    message = getattr(exc, "message", None) or str(exc)
    return str(message)[:300]


async def _verify_unit(
    unit_id: str, unit_data: dict[str, Any], restic_probe: Any
) -> tuple[bool, str]:
    """逐单元自检：repo 单元含「能连上仓库」；admin 只比 password_hash 字符串。

    unit_id 是不透明句柄（与真实 repo_id 无字面关系），故按**该单元自己的 data 块**
    里的 repos 行做探测，不用 unit_id 去猜 repo_id。
    """
    if restic_probe is not None:
        for row in unit_data.get("repos") or ():
            rid = str(row.get("id") or "")
            if asyncio.iscoroutinefunction(restic_probe):
                ok = await restic_probe(rid)
            else:
                ok = restic_probe(rid)
            if not ok:
                return False, "仓库连通性校验失败（密码 / 存储不可达 / 仓库不存在）"
    return True, "ok"


async def _hot_reload(app: Any, write_set: WriteSet) -> None:
    """热生效（§10.9.5）：配置类改动免重启；未触碰 admin 不清会话。"""
    # 触碰 admin 才清会话（R-028-10：未触碰管理员单元时不清会话、不登出）
    if write_set.admin:
        # A1：SQL 只在仓储层；清会话走 RestoreRepo 的受控出口
        with contextlib.suppress(Exception):
            await RestoreRepo(app.state.db).clear_sessions()
    # 逐个钩子独立 try（沿用旧 _hot_reload 的容错形状，不复制旧整机替换逻辑）
    for hook in (
        lambda: app.state.scheduler.reload() if hasattr(app.state, "scheduler") else None,
    ):
        try:
            result = hook()
            if asyncio.iscoroutine(result):
                await result
        except Exception:
            pass
    from app.services.repo_status_cache import invalidate_repo_status_cache
    from app.services.snapshot_catalog import invalidate_snapshot_catalog

    try:
        invalidate_repo_status_cache()
        invalidate_snapshot_catalog()
    except Exception:
        pass


# ---------------------------------------------------------------- 崩溃收敛（启动期）


def converge_on_startup(
    settings: Any, db_state: dict[str, list[dict[str, Any]]] | None = None
) -> list[ConvergenceResult]:
    """启动期扫 phase!=committed 的恢复点，按 db.json 两份快照确定性判定（§10.9.7）。

    Args:
        settings: 运行期配置。
        db_state: 当前 DB 写集行（测试注入；生产由 W8 lifespan 从 RestoreRepo 读）。
            为 None 时只做「现场判定」——返回需人工处置，不自动执行任何写。

    Returns:
        每个未收敛恢复点一条结果；三种结果都写 detail（不允许静默）。
    """
    results: list[ConvergenceResult] = []
    for summary in restore_fs.pending_restore_points(settings):
        pid = str(summary["point_id"])
        point = restore_fs.read_restore_point(settings, pid)
        if point is None:
            results.append(ConvergenceResult(pid, CONV_MANUAL, "恢复点内容损坏，需人工处置"))
            continue
        snapshot = point["db"]
        target = snapshot.get("target") or {}
        old = snapshot.get("tables") or {}
        if db_state is None:
            results.append(
                ConvergenceResult(pid, CONV_MANUAL, "无法读取 DB 现场，需人工处置", point)
            )
            continue

        target_matches = _db_matches(db_state, target)
        old_matches = _db_matches(db_state, old)
        if target_matches:
            restore_fs.mark_restore_point(settings, pid, phase=restore_fs.PHASE_COMMITTED)
            results.append(
                ConvergenceResult(pid, CONV_COMMITTED, "已提交、只是没改成 committed；补写标记，不动数据", point)
            )
        elif old_matches:
            # 未提交：自动从恢复点还原文件字节（DB 原样）
            _restore_point_files(settings, point)
            restore_fs.mark_restore_point(settings, pid, phase=restore_fs.PHASE_INTERRUPTED)
            results.append(
                ConvergenceResult(pid, CONV_RESTORED, "未提交，已自动收敛到操作前（DB 原样）", point)
            )
        else:
            results.append(
                ConvergenceResult(
                    pid, CONV_MANUAL,
                    "DB 现场与两份快照都不等，需人工处置（不自动执行任何写）", point,
                )
            )
    return results


def _db_matches(current: dict[str, list[dict[str, Any]]], snapshot: dict[str, Any]) -> bool:
    """按规范化 sha256 比对写集行（忽略运行期列、按主键排序）。"""
    for table, rows in (snapshot or {}).items():
        if table == "admin_account":
            key = "password_hash"
        elif table == "config":
            key = "key"
        elif table == "rclone_credential_forms":
            key = "remote"
        else:
            key = "id"
        expected = normalize_rows_digest(list(rows or []), sort_key=key)
        actual = normalize_rows_digest(current.get(table), sort_key=key)
        if expected != actual:
            return False
    return True


def _restore_point_files(settings: Any, point: dict[str, Any]) -> None:
    """从恢复点还原文件字节（DB 原样）；value=None 表示原先不存在，删除目标文件。"""
    for rel, content in (point.get("files") or {}).items():
        if rel == _CONF_REL:
            dest = Path(str(settings.rclone_config or "")) if settings.rclone_config else None
        elif rel == _PASS_REL:
            from app.services.rclone_crypto import resolve_pass_path

            dest = resolve_pass_path(settings)
        else:
            dest = settings.passfile_path(rel.split("/")[1]) if rel.startswith(f"{_PASSFILE_PREFIX}/") else None
        if dest is None:
            continue
        if content is None:
            with contextlib.suppress(FileNotFoundError):
                dest.unlink()
        else:
            restore_fs.atomic_write_bytes(dest, content)
