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
  「前置条件失效」（如口令目录突然不可写）。任一单元自检失败 → run 记 ``failed``，
  恢复点仍 ``committed``/``available``（R-028-08：run failed 但恢复点可回滚）。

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
import base64
import binascii
import contextlib
import hashlib
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.constants import (
    FAILURE_KIND_CREDENTIALS,
    FAILURE_KIND_LOCKED,
    FAILURE_KIND_NETWORK,
    FAILURE_KIND_NOT_INITIALIZED,
    FAILURE_KIND_PASSWORD,
    FAILURE_KIND_TIMEOUT,
    FAILURE_KIND_UNKNOWN,
)
from app.db.repositories.restore_repo import RestoreRepo, WriteSet
from app.errors import (
    CredentialDecryptError,
    CredentialKeyUnavailableError,
    InternalError,
    JobConflictError,
    NotFoundError,
    SitePackInvalidError,
    SitePassfileIncompleteError,
    SitePlanStaleError,
)
from app.services import restore_fs, site_restore_plan
from app.services.pack_v3 import manifest_sha256
from app.services.site_restore_plan import (
    STALE_PACK,
    STALE_TARGET,
    PlanEntry,
    PlanTable,
    _target_fingerprint,
    assert_plan_fresh,
)

logger = logging.getLogger(__name__)

__all__ = [
    "ApplyReport",
    "ConvergenceResult",
    "ProbeOutcome",
    "apply_site_restore",
    "converge_on_startup",
    "converge_on_startup_async",
    "normalize_rows_digest",
    "preflight_restore",
    "probe_failure_reason",
    "snapshot_restore_files",
    "write_restored_files",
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
    """apply 结果（W8 映射为 API 报告；不含凭据 / 条目 ID / key 名 / 口令）。

    批次 1（B1-4/5/6 + §5 P1-9）新增的对外字段：``logged_out``（会话是否真的被清）、
    ``progress``（逐单元进度 x/y）、``unit_names`` / ``confirm_level``（报告表格原料）。
    ``units`` 在**内存里**保留 ``unit_id`` 作内部关联键，但 ``as_response()`` 会剥掉它、
    只回 ``name`` 显示名（R-028-02：标识对用户不可见）。
    """

    run_id: str
    status: str
    manifest_short: str
    restore_point_id: str | None
    units: list[dict[str, Any]] = field(default_factory=list)
    write_counts: dict[str, int] = field(default_factory=dict)
    untouched_ok: bool = True
    error: str | None = None
    # R-028-09 审计 detail 的原料（只含显示名 / 计数 / 确认档，不含任何 id 与凭据）：
    # 在 plan 条目 drop 之前采集好，路由层的 site.import 审计直接取用。
    unit_names: list[str] = field(default_factory=list)
    confirm_level: str = ""
    # B1-5：每个选中单元开始/结束时各落库一次的中间态（SSE / 刷新续看的数据源）。
    progress: dict[str, Any] = field(default_factory=dict)
    # B1-4：只有 _hot_reload 真的清了会话才置 True（不因「选中了 admin」就谎报登出）。
    logged_out: bool = False

    def public_units(self) -> list[dict[str, Any]]:
        """报告行对外形态：显示名 + 自检三态，剥掉内部关联键 ``unit_id``。"""
        return [
            {key: value for key, value in row.items() if key != "unit_id"}
            for row in self.units
        ]

    def as_response(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "status": self.status,
            "manifest_short": self.manifest_short,
            "restore_point_id": self.restore_point_id,
            "units": self.public_units(),
            "write_counts": dict(self.write_counts),
            "untouched_ok": self.untouched_ok,
            "error": self.error,
            "unit_names": list(self.unit_names),
            "confirm_level": self.confirm_level,
            "progress": dict(self.progress),
            "logged_out": self.logged_out,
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


@dataclass(frozen=True)
class ProbeOutcome:
    """逐单元连通性探测结果（P0-5）。

    路由注入的实现把 ``ResticCmd.probe`` 的 ``ProbeResult`` 翻成本类型；测试可以
    直接注入 bool（真值即通过），故 :func:`_normalize_outcome` 兼容两种形状。
    """

    ok: bool
    reason: str = "ok"
    detail: str = ""


# 失败三分类（密码类 / 存储不可达 / 仓库不存在）的展示文案——分类本身由
# restic.failure_kind 给（不在这里重写关键字匹配，避免第二份判定）。
_FAILURE_REASON: dict[str, str] = {
    FAILURE_KIND_PASSWORD: "仓库口令错误（密码文件与仓库不匹配）",
    FAILURE_KIND_CREDENTIALS: "仓库凭据缺失或无效（对象存储凭据不可用）",
    FAILURE_KIND_NOT_INITIALIZED: "仓库不存在或未初始化",
    FAILURE_KIND_NETWORK: "存储不可达（网络或端点地址错误）",
    FAILURE_KIND_TIMEOUT: "存储不可达（探测超时）",
    FAILURE_KIND_LOCKED: "仓库锁残留，需先解锁",
    FAILURE_KIND_UNKNOWN: "仓库连通性校验失败",
}


def probe_failure_reason(kind: str) -> str:
    """把 restic 失败分类翻成「密码类 / 存储不可达 / 仓库不存在」口径的用户文案。"""
    return _FAILURE_REASON.get(kind, _FAILURE_REASON[FAILURE_KIND_UNKNOWN])


def _normalize_outcome(outcome: Any) -> tuple[bool, str]:
    """探测回调结果的统一解读（ProbeOutcome 或 bool 两种形状）。"""
    if isinstance(outcome, ProbeOutcome):
        return outcome.ok, ("ok" if outcome.ok else (outcome.reason or "仓库连通性校验失败"))
    if outcome:
        return True, "ok"
    return False, probe_failure_reason(FAILURE_KIND_UNKNOWN)


def normalize_rows_digest(
    rows: list[dict[str, Any]] | None, *, sort_key: str | tuple[str, ...]
) -> str:
    """规范化 sha256（行按给定主键排序、键排序、忽略运行期列），与 W3 同口径。

    Args:
        rows: 待摘要的行（可为 None）。
        sort_key: 排序键；复合唯一键（如 forms 的 ``("remote", "field")``）必须全给，
            只按首列排序会让同 remote 的多行顺序不定，产生假「不相等」。
    """
    import hashlib

    keys = (sort_key,) if isinstance(sort_key, str) else tuple(sort_key)
    normalized = [
        {key: value for key, value in sorted((row or {}).items()) if key not in _VOLATILE}
        for row in sorted(
            rows or [],
            key=lambda row: tuple(str((row or {}).get(key, "")) for key in keys),
        )
    ]
    payload = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# 与 W3 _VOLATILE_COLUMNS 同口径（比对忽略运行期列，避免假差异）
_VOLATILE = frozenset({"updated_at", "last_run_at", "last_seen_at", "dry_run_pending"})


# ---------------------------------------------------------------- 四道复核


def _recompute_present_units(entry: PlanEntry, probe: dict[str, Any]) -> list[dict[str, Any]]:
    """复核②的重探测：用**当前** probe 重算 present_units（不复用 plan 时快照）。

    present_units 由 owner 指纹与目标机已有指纹集合比对得出（P0-3），故 apply 侧能
    在不解 data 块的前提下重算。meta 已丢（plan 过期 / 已被 drop_dek）时退回快照，
    避免把「取不到」误判成「目标机变了」。
    """
    opened = entry.opened
    if opened is None or not entry.unit_blocks:
        return list(entry.present_units)
    catalog = site_restore_plan.unit_catalog(
        list(opened.manifest.get("units") or ()), entry.unit_blocks
    )
    salt = entry.pack_salt or str(opened.manifest.get("salt") or "")
    return site_restore_plan.unit_present_rows(catalog, probe, salt)


async def _preflight(
    app: Any,
    entry: PlanEntry,
    table: PlanTable,
    *,
    exclude_run_id: str | None = None,
) -> None:
    """apply 四道复核（缺一即拒）；③ 由调用方先做（会真丢 DEK），这里做 ①②④。

    Args:
        exclude_run_id: 本次执行的 run id（E75 先建 run 再执行，复核活跃作业时
            必须排除自己，否则每次 apply 都命中自身 → 409 + 幽灵 pending，P0-2）。
    """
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

    # ② 重算 target_fingerprint（目标机未变）：**用当前探测结果重算 present_units**。
    #    旧实现复用 plan 时的 entry.present_units → 复核②退化成「和上一次自己比」，
    #    目标机中间被改也不会被拦下（P1-3）。
    repo = RestoreRepo(app.state.db)
    probe = await repo.plan_probe()
    current_target = _target_fingerprint(probe, _recompute_present_units(entry, probe))
    if current_target != entry.target_fingerprint:
        raise SitePlanStaleError(
            stale=[STALE_TARGET], action="replan", changed_units=[],
            plan_fingerprint=entry.plan_fingerprint,
        )

    # ④ 无 running/pending 全站恢复作业 + 无活跃 jobs
    active_runs = await repo.active_runs(exclude_run_id=exclude_run_id)
    if active_runs:
        raise JobConflictError(
            "已有全站恢复作业进行中", data={"run_id": active_runs[0]["id"]}
        )
    if probe["active_jobs"]:
        raise JobConflictError(
            "有 running/pending 作业，恢复已中止",
            data={"active_jobs": [dict(row) for row in probe["active_jobs"]]},
        )


async def preflight_restore(app: Any, entry: PlanEntry, table: PlanTable) -> None:
    """E75 **建 run 之前**的四道复核（P0-2：自冲突根因是「先建 run 再复核」）。

    路由先调本函数通过后再 create_run；apply 内部仍会带着 ``exclude_run_id`` 复核
    一遍——两次之间目标机可能变化，且直接调 apply 的调用方（测试 / 未来内部调用）
    必须同样被保护。
    """
    await _preflight(app, entry, table)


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


def _load_block(blocks: dict[str, bytes]) -> dict[str, Any]:
    """把单元 data 块解成 dict（坏块按空处理，由 verify 兜住）。"""


def _unit_counts_from_meta(entry: PlanEntry, unit_id: str) -> dict[str, int]:
    """从单元 meta 块读条目计数（R-028-09「每单元计数」的原料；坏块按空处理）。"""
    raw = (entry.unit_blocks.get(unit_id) or {}).get("meta", b"") or b""
    try:
        meta = json.loads(raw.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        return {}
    counts = meta.get("counts") if isinstance(meta, dict) else None
    if not isinstance(counts, dict):
        return {}
    return {
        str(key): int(value)
        for key, value in counts.items()
        if isinstance(value, int | float) and not isinstance(value, bool)
    }


def _encode_config_rows_for_storage(
    app_state: Any, rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """整批把 config 行转成**存储形态**（阻塞 IO：调用方必须 ``asyncio.to_thread``）。

    D8：这是 W11 删旧面时丢掉的 ``_encode_config_rows``——唯一入口是
    ``ConfigRepo.encode_for_storage``（与 ``decode_for_compare`` 同一套编解码真源），
    绝不在这里另写 ``enc:`` 拼装或加密判定。非敏感键 ``encode_for_storage`` 原样返回
    （不搞一刀切全表加密）。

    Raises:
        SitePassfileIncompleteError: 口令文件不可用导致无法加密——在任何写之前
            fail-closed（沿用既有错误码，不新增），文案给可操作原因。
        InternalError: 装配缺失（没有 ConfigRepo / 没有 encode 入口）——宁可拒绝
            也不把明文凭据静默写进库。
    """
    config_repo = getattr(app_state, "config_repo", None)
    encode = getattr(config_repo, "encode_for_storage", None)
    if not callable(encode):
        raise InternalError(
            "服务端装配缺少凭据加密组件（ConfigRepo.encode_for_storage），"
            "拒绝把包内凭据以明文写库",
            data={"reason": "config_encoder_missing"},
        )
    encoded: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        key = str(item.get("key") or "")
        if not key:
            encoded.append(item)
            continue
        try:
            item["value"] = encode(key, item.get("value"))
        except (CredentialDecryptError, CredentialKeyUnavailableError) as exc:
            raise SitePassfileIncompleteError(
                message=(
                    "该凭据所属仓库的密码文件不可用，无法把包内凭据加密落库；"
                    "恢复已中止（未写入任何数据）"
                )
            ) from exc
        encoded.append(item)
    return encoded


def _load_block(blocks: dict[str, bytes]) -> dict[str, Any]:
    """把单元 data 块解成 dict（坏块按空处理，由 verify 兜住）。"""
    raw = blocks.get("data", b"")
    if not raw:
        return {}
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _repo_passfiles(
    entry: PlanEntry, data_blocks: dict[str, dict[str, bytes]]
) -> dict[str, bytes]:
    """``unit_id → 仓库口令字节`` 还原成 ``repo_id → 字节``（P0-1 的落盘前提）。

    envelope 的 ``repo_passphrases`` 用不透明 ``unit_id`` 作键（R-028-02：标识对用户
    不可见），而口令文件必须落到 ``settings.passfile_path(repo_id)``。真实 ``repo_id``
    只在该单元自己的 data 块 ``repos[].id`` 里——一个仓库单元恰含一个仓库。

    **fail-closed**：以下三种情况一律 422 而不是静默跳过——静默跳过就是
    「有仓库行、无密码文件」，正是 P0-1 的后果（仓库全连不上）：
    ① 选中的 repo 单元在 envelope 里没有口令；② 其 data 块解不出恰好一个 repo_id；
    ③ 两个单元映射到同一个 repo_id（口令归属自相矛盾）。
    """
    kinds = {
        str(unit.get("unit_id")): str(unit.get("kind") or "")
        for unit in (entry.opened.manifest.get("units") or ())
    }
    resolved: dict[str, bytes] = {}
    for unit_id in entry.selected_unit_ids:
        if kinds.get(unit_id) != "repo":
            continue
        secret = entry.repo_passphrases.get(unit_id)
        if not secret:
            raise SitePackInvalidError(
                "备份包缺少该仓库的口令，恢复后仓库不可读；请重新导出包",
                data={"reason": "repo_passphrase_missing"},
            )
        repo_ids = [
            str(row.get("id") or "")
            for row in (_load_block(data_blocks.get(unit_id, {})).get("repos") or ())
            if str(row.get("id") or "")
        ]
        if len(repo_ids) != 1:
            raise SitePackInvalidError(
                "备份包仓库单元结构与口令映射不一致，恢复已中止（未写入任何数据）",
                data={"reason": "repo_passphrase_unmapped", "count": len(repo_ids)},
            )
        repo_id = repo_ids[0]
        if repo_id in resolved and resolved[repo_id] != secret:
            raise SitePackInvalidError(
                "备份包内两个单元指向同一仓库但口令不一致，恢复已中止",
                data={"reason": "repo_passphrase_conflict"},
            )
        resolved[repo_id] = secret
    return resolved


def _global_conf_bytes(data_blocks: dict[str, dict[str, bytes]]) -> bytes | None:
    """global 单元的 rclone.conf 字节（None = 包内未携带，目标侧不动）。

    只有 global 单元的 data 块带 ``rclone_conf_b64``（配置不是口令，可以在 data 块）；
    ``rclone.pass`` 不在这里取（§13.1 裁决：口令只走 envelope）。
    """
    for _unit_id, blocks in sorted(data_blocks.items()):
        blob = _load_block(blocks).get("rclone_conf_b64")
        if not isinstance(blob, str) or not blob:
            continue
        try:
            return base64.b64decode(blob)
        except (binascii.Error, ValueError):
            logger.warning("恢复包的 rclone.conf 块无法解码，跳过 conf 落盘")
            return None
    return None


def write_restored_files(
    settings: Any, entry: PlanEntry, data_blocks: dict[str, dict[str, bytes]]
) -> dict[str, int]:
    """把恢复出的凭据落盘（P0-1）：口令文件 / rclone.conf / rclone.pass。

    没有这一步，恢复结果是「有仓库行、无密码文件」——仓库全连不上，verify 也永远
    失败，所以本函数必须在 verify 之前、DB 事务提交之后执行（事务回滚时文件不该先
    动）。全部走 :func:`restore_fs.atomic_write_bytes`（0600，目录 0700）。

    Returns:
        各类落盘计数（只含数量，不含任何凭据值，可直接进日志 / 报告）。
    """
    written = {"passfiles": 0, "conf": 0, "rclone_pass": 0}
    for repo_id, secret in sorted(_repo_passfiles(entry, data_blocks).items()):
        restore_fs.atomic_write_bytes(settings.passfile_path(repo_id), secret)
        written["passfiles"] += 1
    conf = _global_conf_bytes(data_blocks)
    if conf is not None and settings.rclone_config:
        restore_fs.atomic_write_bytes(Path(str(settings.rclone_config)), conf)
        written["conf"] = 1
    if entry.rclone_pass is not None:
        from app.services.rclone_crypto import resolve_pass_path

        restore_fs.atomic_write_bytes(resolve_pass_path(settings), entry.rclone_pass)
        written["rclone_pass"] = 1
    return written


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
    """异步作业入口：四道复核 → 恢复点 → 单事务替换 → verify → 热生效 → run 终态。

    **run 终态口径**（R-028-08）：任一单元 ``ok=false`` → run 记 ``failed``，但恢复点
    仍 ``phase=committed`` / ``status=available``——即「run failed 但恢复点可回滚」：
    失败说明这台机器恢复后未必能用（仓库连不上 / 管理员哈希不一致），而写入本身已按
    单元原子完成，整体回滚只损失一次恢复点操作。``report.units[]`` 保留逐单元明细与
    分类文案（不含哈希 / 凭据 / 口令），取消仍记 ``interrupted`` 并原样抛
    ``CancelledError``。

    Args:
        app: FastAPI 实例（app.state.settings / db / config_repo / scheduler / restic）。
        plan_fingerprint: W5 plan 回执的指纹。
        table: 进程内存 plan 表（测试注入；生产取 get_plan_table()）。
        restic_probe: 逐单元「能连上仓库」探测回调
            ``(repo_id, repo_url) -> ProbeOutcome | bool``（E75 由路由注入
            ``ResticCmd.probe("snapshots", ...)``；测试可直接注入 bool）。
        run_id: W8 路由为「立即回执」先建的作业 id；传入则跳过 create_run，直接
            update 该行（不产生第二条记录）。

    Returns:
        ApplyReport（不含任何凭据）。
    """
    plan_table = table if table is not None else site_restore_plan.get_plan_table()
    # ③ plan 未过期（过期即真丢 DEK + 409 stale）
    entry = assert_plan_fresh(plan_table, plan_fingerprint)
    # ①②④；E75 传入的 run_id 必须排除（否则命中自己建的那行 pending，P0-2）
    await _preflight(app, entry, plan_table, exclude_run_id=run_id)

    settings = app.state.settings
    repo = RestoreRepo(app.state.db)

    # 按需解密：只解 **选中单元** 的 data 块（meta 在 plan 阶段已全解）。
    # selected_unit_ids 由 W5 精确给出，未选单元一个 data 块都不读
    # （R-028-04 / ADR 0004 验收 test_apply_reads_only_selected_blocks）。
    selected_ids = list(entry.selected_unit_ids)
    data_blocks = entry.opened.decrypt_blocks(selected_ids, roles=("data",))
    write_set = _rebuild_write_set(entry, data_blocks)
    state = _merge_data_blocks(data_blocks)
    # D8（W11 删旧面时丢掉的步骤）：包内 config 是**明文**，而 ``replace_unit`` 收到什么
    # 就写什么——不做这一步，``cred.<repo_id>.*`` 等敏感值会以明文落盘，直到下次启动
    # 迁移才补加密。写库前必须在**事务外**整批转成存储形态（encode 要读仓库口令文件 =
    # 阻塞 IO，C4：绝不放进 BEGIN IMMEDIATE）；入口只允许 ``ConfigRepo.encode_for_storage``
    # （与收敛比对的 ``decode_for_compare`` 是同一套编解码真源，不许出现第二份判定）。
    # 编码失败（口令文件不可用）在任何写之前 fail-closed。
    plain_config = [dict(row) for row in state["config"]]
    state["config"] = await asyncio.to_thread(
        _encode_config_rows_for_storage, app.state, plain_config
    )


    # 恢复点：抄集 = 写集（同一份 write_set 驱动旧行抄录与后续按域重写）
    old_rows = await repo.snapshot_write_set(write_set)
    before_digest = await repo.untouched_digest(write_set)
    files = await asyncio.to_thread(snapshot_restore_files, settings, tuple(write_set.repo_ids))
    # 短码五处同源（P0-8）：导出 / plan / 恢复点 / 报告 / 审计一律取 manifest 的
    # sha256 前 12 位；不能用 created_at（那会得到 "2026-11-11T0" 这种非指纹前缀）。
    manifest_short = manifest_sha256(entry.opened.manifest)[:_SHORT_LEN]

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
    # R-028-09：审计要单元**显示名**与确认档——必须在 plan 条目 drop 之前采集
    unit_names = _unit_display_names(entry, selected_ids)
    report.unit_names = unit_names
    report.confirm_level = str(entry.confirm_level or "")

    point_id: str | None = None
    try:
        # run 置 running 也在 try 内：否则这一步失败会留下永远 pending 的幽灵行（P0-2）
        await repo.update_run_report(run_id, report.as_run_report(), status="running")
        # 建恢复点（phase=pending），db.json 存旧行 + 目标行
        point_id = await asyncio.to_thread(
            restore_fs.create_restore_point,
            settings,
            kind="restore",
            unit_names=unit_names,
            plan_fingerprint=plan_fingerprint,
            manifest_short=manifest_short,
            write_set=json.loads(write_set.as_json()),
            tables=old_rows,
            target={"repos": state["repos"], "backup_tasks": state["backup_tasks"],
                    "config": plain_config,
                    "admin_account": [state["admin_account"]] if state["admin_account"] else []},
            files=files,
        )
        report.restore_point_id = point_id
        # D4：建完恢复点**立刻**把连线写进 run 行（不是等到终态）。崩在下一步时，
        # 启动期收敛要靠这条连线把结论落回这条 run；否则它只剩「未留下恢复点」的
        # 兜底文案，而事实是恢复点存在且已判定。
        await repo.update_run_report(
            run_id, report.as_run_report(), restore_point_id=point_id
        )

        # 单事务按域替换（写集白名单断言在 replace_unit 内每次写前执行）
        async with app.state.db.transaction() as tx:
            counts = await repo.replace_unit(tx, write_set, state)
        report.write_counts = counts

        # P0-1：凭据文件落盘。必须在 verify 之前——verify 靠 RESTIC_PASSWORD_FILE
        # 连仓库，而「有仓库行、无口令文件」正是本缺陷的后果。
        written = await asyncio.to_thread(write_restored_files, settings, entry, data_blocks)
        logger.info(
            "恢复凭据已落盘：passfiles=%s conf=%s rclone_pass=%s",
            written["passfiles"], written["conf"], written["rclone_pass"],
        )

        # 机器闸门③：未触碰面 sha256 前后对比
        after_digest = await repo.untouched_digest(write_set)
        report.untouched_ok = before_digest == after_digest
        if not report.untouched_ok:
            raise InternalError(
                "域外零触碰校验失败：未选单元的数据发生了变化",
                data={"reason": "untouched_changed"},
            )

        # 逐单元 verify（repo 含「能连上仓库」；admin 只比 password_hash 字符串）
        # B1-5：开始/结束各落库一次 report_json，让 E77 SSE / 刷新续看能读到中间态。
        # **必须在事务窗口外**（D9）：本循环位于 `async with db.transaction()` 之后；
        # 把写塞回事务里会被 WriteBusyError 拦住或复活 write×transaction 竞态。
        admin_hash = await repo.admin_password_hash() if write_set.admin else None
        names = dict(zip(selected_ids, unit_names, strict=False))
        total = len(selected_ids)
        completed: list[str] = []
        for index, unit_id in enumerate(selected_ids, start=1):
            name = str(names.get(unit_id) or "恢复单元")
            report.progress = {
                "current": index,
                "total": total,
                "label": f"单元 {index}/{total}",
                "current_unit": name,
                "completed": list(completed),
                "phase": "running",
            }
            await repo.update_run_report(run_id, report.as_run_report())
            unit_data = _load_block(data_blocks.get(unit_id, {}))
            status, reason = await _verify_unit(
                unit_id, unit_data, restic_probe, admin_hash=admin_hash
            )
            report.units.append(
                {
                    "unit_id": unit_id,        # 内部关联键；as_response() 不回显
                    "name": name,              # §5 P1-9：报告行用显示名（R-028-02）
                    "status": status,
                    # 一版兼容字段：语义改为 status == "ok"（skipped 不再被写成成功）
                    "ok": status == _VERIFY_OK,
                    "reason": reason,
                    # R-028-09：每单元计数（来自 meta 块，导出时写好的用户可见口径）
                    "counts": _unit_counts_from_meta(entry, unit_id),
                }
            )
            completed.append(name)
            report.progress = {
                "current": index,
                "total": total,
                "label": f"单元 {index}/{total}",
                "current_unit": name,
                "completed": list(completed),
                "phase": "done",
            }
            await repo.update_run_report(run_id, report.as_run_report())

        # 成功 → 纯标记修复 committed + 淘汰第 4 代
        await asyncio.to_thread(
            restore_fs.mark_restore_point, settings, point_id,
            phase=restore_fs.PHASE_COMMITTED, status="available",
        )
        await asyncio.to_thread(restore_fs.evict_restore_points, settings)
        # 暂存包 apply 结束立即删；plan 条目立即失效（DEK 真丢）
        restore_fs.clear_staged(settings, entry.pack_id)
        plan_table.drop(entry.pack_id)

        # 热生效（逐个钩子独立 try，一个失败不拖垮其余）；B1-4：真清了会话才回 logged_out
        report.logged_out = await _hot_reload(app, write_set)

        # run 终态按**逐单元自检结果**判定（R-028-08）：任一单元 ok=false 即 failed。
        # 数据已按单元写入、恢复点已 committed（可整体回滚），所以「run failed 但恢复点
        # 可回滚」是自洽的：失败的是「这台机器能不能用起来」，不是「写了半截」。
        # 文案只写分类结果与计数，绝不带哈希 / 凭据 / 口令（S3）。
        failed_units = [unit for unit in report.units if unit["status"] == _VERIFY_FAILED]
        if failed_units:
            report.status = "failed"
            report.error = _verify_failed_error(failed_units, len(report.units))
            await repo.update_run_report(
                run_id, report.as_run_report(), status="failed",
                restore_point_id=point_id, error=report.error, finish=True,
            )
            logger.warning(
                "全站恢复已写入但自检未通过：failed_units=%s/%s point=%s",
                len(failed_units), len(report.units), point_id,
            )
            return report

        report.status = "success"
        await repo.update_run_report(
            run_id, report.as_run_report(), status="success",
            restore_point_id=point_id, finish=True,
        )
        return report
    except asyncio.CancelledError:
        # 取消不是「失败」：落 interrupted 后**原样抛出**，让取消语义继续向上传播
        # （旧实现把 CancelledError 包成 InternalError，取消被吞掉且状态记成 failed）。
        report.status = "interrupted"
        report.error = "恢复作业被中断"
        with contextlib.suppress(Exception):
            await repo.update_run_report(
                run_id, report.as_run_report(), status="interrupted",
                restore_point_id=point_id, error=report.error, finish=True,
            )
        raise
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


def _verify_failed_error(failed: list[dict[str, Any]], total: int) -> str:
    """自检失败时 run.error 的文案（R-028-08）：分类 + 计数 + 可回滚指引。

    只拼 ``_verify_unit`` 给出的**分类文案**（如「仓库口令错误（密码文件与仓库不匹配）」）
    与计数，绝不带哈希值 / 凭据值 / 口令 / 包原文（S3）。
    """
    reasons: list[str] = []
    for unit in failed:
        reason = str(unit.get("reason") or "自检未通过")
        if reason not in reasons:
            reasons.append(reason)
    text = f"{len(failed)}/{total} 个恢复单元自检未通过：{'；'.join(reasons[:3])}"
    if len(reasons) > 3:
        text += "（其余单元失败原因同类）"
    return f"{text}。数据已写入且恢复点可用，可整体回滚到恢复前。"[:300]


# 逐单元自检三态（R-028-07）：成功 / 跳过 / 失败——跳过必须能与成功区分
_VERIFY_OK = "ok"
_VERIFY_SKIPPED = "skipped"
_VERIFY_FAILED = "failed"


async def _verify_unit(
    unit_id: str,
    unit_data: dict[str, Any],
    restic_probe: Any,
    *,
    admin_hash: str | None = None,
) -> tuple[str, str]:
    """逐单元自检：返回 ``(status, reason)``，status ∈ {ok, skipped, failed}（R-028-07）。

    **第三态是必须的**（D7）：global 单元既无仓库行也无管理员行，没有可比对象——把它
    记成 ``ok:true`` 等于「把跳过写成成功」，报告读者会以为它被验证过。

    - ``ok``：确实比过且都对（仓库能连上 / admin 哈希一致）；
    - ``skipped``：没有可比对象，或调用方没提供探测能力（如实说明原因，不算失败）；
    - ``failed``：比了且不对（口令 / 凭据 / 仓库不存在 / 超时 / 管理员哈希不一致）。

    unit_id 是不透明句柄（与真实 repo_id 无字面关系），故按**该单元自己的 data 块**
    里的 repos 行（id + url）做探测，不用 unit_id 去猜 repo_id。

    Args:
        restic_probe: ``(repo_id, repo_url) -> ProbeOutcome | bool``；None 表示调用方
            没有提供探测能力（此时仓库单元落 skipped，不谎报成功）。
        admin_hash: 恢复后从 DB 读回的管理员口令哈希；包内行与它不等即判失败
            （恢复出「登录不了的管理员」比失败更糟）。永不比对明文。
    """
    checked = 0
    skipped_reason = ""
    repos = [row for row in (unit_data.get("repos") or ()) if isinstance(row, dict)]
    for row in repos:
        rid = str(row.get("id") or "")
        if not rid:
            continue
        if restic_probe is None:
            skipped_reason = "调用方未提供仓库连通性探测，本单元未做连通性自检"
            continue
        url = str(row.get("url") or "")
        if asyncio.iscoroutinefunction(restic_probe):
            outcome = await restic_probe(rid, url)
        else:
            outcome = restic_probe(rid, url)
        ok, reason = _normalize_outcome(outcome)
        if not ok:
            return _VERIFY_FAILED, reason
        checked += 1

    admin_row = unit_data.get("admin_account")
    if isinstance(admin_row, dict) and admin_row.get("password_hash"):
        if admin_hash is None:
            return _VERIFY_FAILED, "管理员账号未落库（恢复后无法登录）"
        if str(admin_row["password_hash"]) != str(admin_hash):
            return _VERIFY_FAILED, "管理员口令哈希与包内不一致"
        checked += 1

    if checked == 0:
        return _VERIFY_SKIPPED, skipped_reason or "该单元没有可自检的对象（例如全局配置单元）"
    return _VERIFY_OK, "ok"


async def _hot_reload(app: Any, write_set: WriteSet) -> bool:
    """热生效（§10.9.5）：配置类改动免重启；未触碰 admin 不清会话。

    Returns:
        本次是否**真的清掉了会话**（B1-4 的 ``logged_out`` 真值来源）。只有 admin 单元
        被触碰且 ``clear_sessions()`` 成功才为 True——清库失败时不谎报用户已登出。
        回滚路径也调用本函数，忽略返回值即可。
    """
    sessions_cleared = False
    if write_set.admin:
        # A1：SQL 只在仓储层；清会话走 RestoreRepo 的受控出口
        try:
            await RestoreRepo(app.state.db).clear_sessions()
            sessions_cleared = True
        except Exception:  # noqa: BLE001 - 热生效钩子逐个独立容错（沿用原形状）
            logger.debug("恢复后清理会话失败，logged_out 保持 False")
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
    return sessions_cleared


# ---------------------------------------------------------------- 崩溃收敛（启动期）


class SnapshotUndecodable(Exception):
    """快照 / 现场里有解不开的 config 值（密钥源失效、缺解密组件）。

    收敛**必须**把它当「判不了」而不是「不等」：判不了就落 manual 并说明原因，
    既不自动写回、也不谎称已收敛。
    """


# 各表的比对排序键（复合键要全给，否则同前缀多行的顺序不定 → 假「不相等」）
_SNAPSHOT_SORT_KEYS: dict[str, tuple[str, ...]] = {
    "repos": ("id",),
    "backup_tasks": ("id",),
    "config": ("key",),
    "admin_account": ("password_hash",),
    "rclone_credential_forms": ("remote", "field"),
    "jobs": ("id",),
}

# 只比这些列的表（admin 只比 hash：明文禁令不变，旁证列不参与判定）
_COMPARE_COLUMNS: dict[str, tuple[str, ...]] = {
    "admin_account": ("password_hash",),
}


def converge_on_startup(
    settings: Any,
    db_state: dict[str, list[dict[str, Any]]] | None = None,
    *,
    decode: Any = None,
) -> list[ConvergenceResult]:
    """启动期扫未收敛的恢复点，按 db.json 两份快照确定性判定（§10.9.7）。

    Args:
        settings: 运行期配置。
        db_state: 当前 DB 写集行（测试注入；生产走 :func:`converge_on_startup_async`，
            由它按**每个恢复点自己的 write_set** 从 RestoreRepo 读）。
            为 None 时只做「现场判定」——返回需人工处置，不自动执行任何写。
        decode: config 值解码入口 ``(key, value) -> plaintext``（生产注入
            ``ConfigRepo.decode_for_compare``）；缺省按明文直读、遇密文报「解不开」。

    Returns:
        每个未收敛恢复点一条结果；三种结果都写 detail（不允许静默）。
    """
    results: list[ConvergenceResult] = []
    for summary in restore_fs.pending_restore_points(settings):
        pid = str(summary["point_id"])
        point = restore_fs.read_restore_point(settings, pid)
        if point is None:
            results.append(
                ConvergenceResult(pid, CONV_MANUAL, "恢复点内容损坏，需人工处置")
            )
            continue
        results.append(_decide_convergence(settings, pid, point, db_state, decode=decode))
    return results


def _decide_convergence(
    settings: Any,
    point_id: str,
    point: dict[str, Any],
    db_state: dict[str, list[dict[str, Any]]] | None,
    *,
    decode: Any = None,
) -> ConvergenceResult:
    """单条恢复点的三态判定 + 落盘动作（纯决策，读 DB 的事由调用方负责）。

    三种结论都会把 ``phase`` 写死成对应常量（D3）：``committed`` / ``interrupted`` /
    ``manual``。**manual 以前只 return 不落盘**，导致恢复点永远停在 ``pending``：
    UI 只能说「不可回滚」而说不出「需人工处置」，而且每次启动都重复判定。
    """
    snapshot = point["db"]
    target = snapshot.get("target") or {}
    old = snapshot.get("tables") or {}
    if db_state is None:
        return _mark_manual(
            settings, point_id, point, "无法读取 DB 现场（数据库当前不可用），需人工处置"
        )

    try:
        if _db_matches(db_state, target, decode=decode):
            restore_fs.mark_restore_point(settings, point_id, phase=restore_fs.PHASE_COMMITTED)
            return ConvergenceResult(
                point_id, CONV_COMMITTED,
                "已提交、只是没改成 committed；补写标记，不动数据", point,
            )
        if _db_matches(db_state, old, decode=decode):
            # 未提交：自动从恢复点还原文件字节（DB 原样）
            _restore_point_files(settings, point)
            restore_fs.mark_restore_point(settings, point_id, phase=restore_fs.PHASE_INTERRUPTED)
            return ConvergenceResult(
                point_id, CONV_RESTORED,
                "未提交，已自动收敛到操作前（DB 原样、文件字节已还原）", point,
            )
    except SnapshotUndecodable as exc:
        return _mark_manual(settings, point_id, point, f"{exc}，无法判定现场，需人工处置")

    return _mark_manual(
        settings, point_id, point,
        "DB 现场与两份快照都不等，需人工处置（不自动执行任何写）",
    )


def _mark_manual(
    settings: Any, point_id: str, point: dict[str, Any], detail: str
) -> ConvergenceResult:
    """把恢复点写成人工处置态（幂等：同 phase 重写是幂等的，且不再被启动期重扫）。"""
    restore_fs.mark_restore_point(
        settings, point_id, phase=restore_fs.PHASE_MANUAL, status="manual"
    )
    return ConvergenceResult(point_id, CONV_MANUAL, detail, point)


# 收敛结论 → run 终态 / run.error 文案（D4②：文案必须与事实一致，不能含糊）
_CONV_RUN_STATUS: dict[str, str] = {
    CONV_COMMITTED: "success",
    CONV_RESTORED: "interrupted",
    CONV_MANUAL: "failed",
}
_CONV_RUN_ERROR: dict[str, str] = {
    CONV_RESTORED: "启动期收敛：未提交，已自动收敛到操作前（DB 原样、文件字节已还原）",
    CONV_MANUAL: "启动期收敛：DB 现场与恢复点快照不等，需人工处置",
}
_ORPHAN_RUN_ERROR = "启动期收敛：上次进程已退出，该作业没有留下恢复点（未执行任何写）"


def _config_decoder(app: Any) -> Any:
    """取 config 值的解码入口（生产 = ``ConfigRepo.decode_for_compare``）。

    收敛要按语义比 config（D2），而唯一允许的编解码入口是 ConfigRepo；拿不到组件时
    退回「密文即解不开」的保守解码——绝不退回「比字节」。
    """
    repo = getattr(getattr(app, "state", None), "config_repo", None)
    decoder = getattr(repo, "decode_for_compare", None)
    return decoder if callable(decoder) else _plaintext_decode


def _write_set_of(point: dict[str, Any]) -> WriteSet:
    """恢复点 state.json 里的写集（apply 落盘时写的是**真实** repo_id 口径）。"""
    raw = (point.get("state") or {}).get("write_set") or {}
    return WriteSet(
        repo_ids=tuple(str(item) for item in raw.get("repo_ids") or ()),
        config_keys=tuple(str(item) for item in raw.get("config_keys") or ()),
        admin=bool(raw.get("admin")),
        forms=bool(raw.get("forms")),
    )


async def _settle_run(
    repo: RestoreRepo,
    point_id: str,
    verdict: str,
    detail: str,
    plan_fingerprint: str = "",
) -> None:
    """把该恢复点对应的 run 落终态（写失败不阻断启动：只记日志，不静默吞掉结论）。

    D4②：``committed`` → success；自动收敛 → interrupted 且文案写明「已自动收敛到操作前」；
    manual → failed 且文案写明「需人工处置」。三类都带上判定 detail，运维不必猜。

    关联两级（D4）：主关联是 ``restore_point_id``；崩溃若发生在「建点之后、连线回写
    之前」，run 行还没绑上 point——此时按 ``plan_fingerprint`` 二级关联接管（run 行与
    恢复点 ``state.json`` 都有该列），并顺带补上连线。两级都落空才是孤儿（由
    ``interrupt_stale_runs`` 兜底，其「未留下恢复点」文案只对真无恢复点的 run 成立）。
    """
    status = _CONV_RUN_STATUS.get(verdict, "failed")
    error = None if status == "success" else f"{_CONV_RUN_ERROR.get(verdict, '')}（{detail}）"
    report = json.dumps(
        {"run_id": None, "status": status, "converged": verdict, "detail": detail},
        ensure_ascii=False,
    )
    with contextlib.suppress(Exception):
        settled = await repo.finish_run_for_point(
            point_id, status=status, report_json=report, error=error
        )
        if not settled and plan_fingerprint:
            await repo.finish_runs_for_fingerprint(
                plan_fingerprint,
                status=status,
                report_json=report,
                error=error,
                restore_point_id=point_id,
            )


async def converge_on_startup_async(app: Any) -> list[ConvergenceResult]:
    """生产侧启动期收敛（P0-6）：逐恢复点按**它自己的 write_set** 读 DB 现状再判定。

    旧接线给 :func:`converge_on_startup` 传 ``db_state=None``，三分支只有 manual
    可达——「确定性收敛」形同虚设。这里补齐读侧：写集行由
    :meth:`RestoreRepo.read_point_state` 读（SQL 只在仓储层），判定结果同时落 run
    终态；读不到就保持 manual 并**明确记录**原因（不静默）。

    另外兜底：崩溃发生在「建 run 之后、建恢复点之前」时，那条 run 没有任何恢复点可
    对应，启动期一律置 interrupted，否则它会永久占住互斥位（P0-2 的同源后果）。
    **兜底 SQL 只动 ``restore_point_id`` 为空的 run**（D4）：有连线的 run 由
    :func:`_settle_run` 按恢复点的判决落终态，不能再被「未留下恢复点」的文案覆盖——
    否则「恢复点确实存在且已判定」会被写成「未执行任何写」，运维照着这句话处置会搞错。

    Args:
        app: FastAPI 实例（app.state.settings / db / config_repo）。

    Returns:
        每个未收敛恢复点一条结果（三种判决都带 detail）。
    """
    settings = app.state.settings
    repo = RestoreRepo(app.state.db)
    decode = _config_decoder(app)
    results: list[ConvergenceResult] = []
    for summary in restore_fs.pending_restore_points(settings):
        pid = str(summary["point_id"])
        point = await asyncio.to_thread(restore_fs.read_restore_point, settings, pid)
        if point is None:
            result = ConvergenceResult(pid, CONV_MANUAL, "恢复点内容损坏，需人工处置")
            await _settle_run(repo, pid, result.verdict, result.detail)
            results.append(result)
            continue
        try:
            db_state: dict[str, list[dict[str, Any]]] | None = await repo.read_point_state(
                _write_set_of(point)
            )
        except Exception as exc:
            logger.warning(
                "恢复点 %s 读不到 DB 写集现状（%s），转人工处置", pid, type(exc).__name__
            )
            db_state = None
        result = _decide_convergence(settings, pid, point, db_state, decode=decode)
        plan_fp = str((point.get("state") or {}).get("plan_fingerprint") or "")
        await _settle_run(repo, pid, result.verdict, result.detail, plan_fp)
        results.append(result)
    with contextlib.suppress(Exception):
        await repo.interrupt_stale_runs(
            report_json=json.dumps(
                {"status": "interrupted", "error": _ORPHAN_RUN_ERROR}, ensure_ascii=False
            ),
            error=_ORPHAN_RUN_ERROR,
        )
    return results


def _db_matches(
    current: dict[str, list[dict[str, Any]]],
    snapshot: dict[str, Any],
    *,
    decode: Any = None,
) -> bool:
    """比对写集行与快照（**语义**比对，D2）。

    三方形态不同，字节比对注定失效：
    ``db.json.tables`` 是**旧密文**、``target`` 是包内**明文**、DB 现场是回写时换了
    nonce 的**新密文**。所以 config 表两侧都先经 ``ConfigRepo.decode_for_compare``
    归一到明文（与写入侧同一个编解码入口，不另写一份判定），再按 key 摘要比。

    Raises:
        SnapshotUndecodable: 有 config 值解不开（密钥源失效 / 缺解密组件）。调用方必须
            落 manual 并说明原因——绝不把「解不开」当成「不等」或「相等」静默处理。
    """
    decode = decode or _plaintext_decode
    for table, rows in (snapshot or {}).items():
        sort_key = _SNAPSHOT_SORT_KEYS.get(table, ("id",))
        expected_rows = list(rows or ())
        actual_rows = list(current.get(table) or ())
        if table == "config":
            expected_rows = _config_rows_in_plaintext(expected_rows, decode)
            actual_rows = _config_rows_in_plaintext(actual_rows, decode)
        columns = _COMPARE_COLUMNS.get(table)
        if columns is not None:  # admin 只比 password_hash（明文永不入比对）
            expected_rows = [_project(row, columns) for row in expected_rows]
            actual_rows = [_project(row, columns) for row in actual_rows]
        expected = normalize_rows_digest(expected_rows, sort_key=sort_key)
        actual = normalize_rows_digest(actual_rows, sort_key=sort_key)
        if expected != actual:
            return False
    return True


def _project(row: dict[str, Any], columns: tuple[str, ...]) -> dict[str, Any]:
    """只保留参与比对的列（admin 只比 hash，不掺 must_change 等旁证）。"""
    return {key: value for key, value in (row or {}).items() if key in columns}


def _config_rows_in_plaintext(rows: list[dict[str, Any]], decode: Any) -> list[dict[str, Any]]:
    """把 config 行统一成明文形态；解不开就抛 SnapshotUndecodable（不静默）。

    ``decode`` 是 ``ConfigRepo.decode_for_compare``：密钥源失效时它会抛
    ``CredentialDecryptError`` / ``CredentialKeyUnavailableError``——这里统一翻成
    「判不了」，让上层落 manual 并给原因，**绝不**降级成「不相等」。
    """
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row or {})
        if "value" in item:
            try:
                item["value"] = decode(str(item.get("key") or ""), item.get("value"))
            except SnapshotUndecodable:
                raise
            except Exception as exc:  # 解密失败 / 密钥源失效（S3：不带键名与密文）
                raise SnapshotUndecodable(
                    "有配置值无法解密（密钥源口令文件可能已被更换），无法按语义判定现场"
                ) from exc
        out.append(item)
    return out


def _plaintext_decode(key: str, value: str | None) -> str | None:
    """缺解密组件时的默认解码：密文一律报「解不开」，绝不假装相等。"""
    from app.services.crypto import CredentialCrypto

    if value is None:
        return None
    if CredentialCrypto.is_encrypted(value):
        raise SnapshotUndecodable(
            "配置值仍是密文，但当前进程没有可用的解密组件（无法判断是否已恢复）"
        )
    return value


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
