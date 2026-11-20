"""全站恢复 v2 的预检 plan（W5，同步只读 + 进程内存 plan 表 + DEK 到期真丢）。

职责（§10.9.5 / ADR 0004 决策 4 / PRD R-028-04·05·12）：

- plan_site_restore(app, pack_id, password, units=None, ...) 同步只读：
  读暂存包 → 解 envelope 拿 DEK → **解全部 meta 块**（显示名 / 任务名 / 依赖边 /
  计数；未选单元也要进「不会被动到」正面清单）→ 算三态（新增/覆盖/不触碰）、
  影响面、阻碍项、依赖闭包、四道指纹、L0/L1/L2 确认档、PlanReport。
- **零业务写入**：plan 自身不写任何业务表 / 业务文件 / 审计（site.plan 不记），
  也不改任何单元；只往进程内存 plan 表登记一条（W8 接线 main.py 生命周期）。
- **DEK 生命期 ≡ plan TTL**：DEK 只存在进程内存 plan 表里，到期主动丢弃（不是
  打过期标记）——「plan 之后长时间不 apply」的威胁窗口恰好等于 TTL。过期后
  重新预检必须重新输入包口令（口令不落前端、不留服务端）。
- apply 四道复核的第③道（plan_fingerprint 在表内且未过期）由本模块的
  assert_plan_fresh() 提供；第④道（无活跃作业）由 confirm_level 的 blockers 承担。

错误码口径（硬约束 4）：SITE_PLAN_STALE / SITE_PACK_LEGACY 在 W8 才落，本波
ERROR_STATUS 仍 34。故 plan 过期复用 409 JOB_CONFLICT + data{stale:["expired"]}、
暂存失联复用 404 NOT_FOUND + data{reason,action:"reupload"}、活跃作业复用
409 JOB_CONFLICT + data{active_jobs}；W8 立码时按 data 形状对齐替换即可。

纪律：A1（DB 只读经 RestoreRepo.plan_probe）、S3（报告不含凭据值 / 条目 ID /
config key 名 / 口令 / 包原文）、C8（时间语义只走 utils/time）、**C4**：读暂存包 +
Argon2id KDF + AES-GCM 解 meta 块整段收在 :func:`_open_staged_and_meta` 里，由
:func:`plan_site_restore` 用 ``asyncio.to_thread`` 卸载——与导出侧
``site_restore.export_site_pack`` 的 ``to_thread(build_v3_pack)`` 是同一把 KDF、
同一条纪律（2026-11-13 L1：此前留在事件循环里，每次预检白卡 133.8 ms）。
文件面探测（``_passfile_presence`` / ``_fs_blocker_inputs``）同样由本模块 offload。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

from app.constants import DEFAULT_REPO_ID, SITE_PLAN_WARN_REMAINING_SECONDS
from app.db.repositories.restore_repo import RestoreRepo, WriteSet
from app.errors import (
    JobConflictError,
    NotFoundError,
    SitePackInvalidError,
    SitePlanStaleError,
)
from app.services import restore_fs
from app.services.crypto import cred_owner_counts
from app.services.pack_v3 import (
    KDF_M_KIB,
    KDF_P,
    KDF_T,
    canonical_json,
    manifest_sha256,
    open_pack,
    owner_fingerprint,
)
from app.services.rclone import conf_encrypted, resolve_conf_path
from app.utils.restore_units import (
    ADMIN_OWNER_ID,
    GLOBAL_OWNER_ID,
    KIND_ADMIN,
    KIND_GLOBAL,
    KIND_REPO,
)
from app.utils.time import now_utc, utc_iso

__all__ = [
    "CONFIRM_L0",
    "CONFIRM_L1",
    "CONFIRM_L2",
    "STALE_EXPIRED",
    "STATE_ADDED",
    "STATE_OVERWRITTEN",
    "STATE_UNTOUCHED",
    "PlanEntry",
    "PlanReport",
    "PlanTable",
    "assert_plan_fresh",
    "confirm_level",
    "plan_site_restore",
    "unit_catalog",
    "unit_present_rows",
]

# 分级确认档（§10.9.5）
CONFIRM_L0 = "L0"   # 全为新增 → 单击确认
CONFIRM_L1 = "L1"   # 存在覆盖 → 输入包指纹短码
CONFIRM_L2 = "L2"   # 含 admin 或「实际有凭据值」的单元 → L1 + 快照不迁移勾选

# 三态的机读码（打磨 #10）：接口只回码，中文/英文文案由前端 i18n 决定。
# 之前直接回「新增 / 覆盖 / 不触碰」中文字面量，前端拿它做字符串比较——
# 改一个字后端内部确认档与前端配色会一起静默失效（覆盖项可能被当纯新增单击确认）。
STATE_ADDED = "added"
STATE_OVERWRITTEN = "overwritten"
STATE_UNTOUCHED = "untouched"

# data.stale 的取值（W8 立 SITE_PLAN_STALE 时按此对齐）
STALE_EXPIRED = "expired"
STALE_TARGET = "target"
STALE_PACK = "pack"

_SHORT_LEN = 12          # 导出/审计短码（§0.2-P5 五处同一短码）
_CONFIRM_SHORT_LEN = 8   # L1 输入用 manifest_sha256 前 8 位（§10.9.5）

# 覆盖项的「将被替换的现有对象」文案骨架（不含任何凭据值 / 条目 ID / key 名）
_OVERWRITE_HINT = "将整体替换该单元内的现有对象"


@dataclass(frozen=True)
class PlanReport:
    """plan 同步只读回执（R-028-04 输出面；不含凭据 / 条目 ID / config key 名）。"""

    plan_fingerprint: str
    pack_sha256: str
    manifest_sha256: str
    manifest_short: str        # 前 12 位：导出/导入/审计同一短码
    confirm_short: str         # 前 8 位：L1 输入
    target_fingerprint: str
    ttl_seconds: int
    expires_at: str            # UTC ISO
    selected: tuple[dict[str, Any], ...]     # {unit_id, name, state, counts, existing}
    untouched: tuple[dict[str, Any], ...]   # 正面清单（不是「其余」）
    recommended: tuple[str, ...]
    edges: tuple[dict[str, str], ...]
    blockers: tuple[dict[str, str], ...]
    confirm_level: str
    write_set_digest: str
    warn_remaining_seconds: int = SITE_PLAN_WARN_REMAINING_SECONDS

    def as_response(self) -> dict[str, Any]:
        """W8 路由层的响应体形状（供契约重生；不含 DEK / 口令 / 包原文）。"""
        return {
            "plan_fingerprint": self.plan_fingerprint,
            "pack_sha256": self.pack_sha256,
            "manifest_short": self.manifest_short,
            "confirm_short": self.confirm_short,
            "target_fingerprint": self.target_fingerprint,
            "ttl_seconds": self.ttl_seconds,
            "expires_at": self.expires_at,
            "selected": [dict(row) for row in self.selected],
            "untouched": [dict(row) for row in self.untouched],
            "recommended": list(self.recommended),
            "edges": [dict(row) for row in self.edges],
            "blockers": [dict(row) for row in self.blockers],
            "confirm_level": self.confirm_level,
        }

    def warning(self) -> str | None:
        """剩余 ≤ 阈值的预警文案（前端据 ttl_seconds 起倒计时，不比客户端绝对时间）。"""
        remaining = _remaining_seconds(self.expires_at)
        if remaining <= self.warn_remaining_seconds:
            return "即将过期，请尽快执行或重新预检"
        return None

    def as_audit_detail(self) -> dict[str, Any]:
        """site.import 审计 detail 的 plan 侧字段（短码 + 计数，S3 最小口径）。"""
        return {
            "manifest_short": self.manifest_short,
            "units": len(self.selected),
            "confirm_level": self.confirm_level,
            "counts": {
                "tasks": sum(int(row.get("counts", {}).get("tasks", 0)) for row in self.selected),
                "creds": sum(int(row.get("counts", {}).get("creds", 0)) for row in self.selected),
            },
        }


@dataclass
class PlanEntry:
    """进程内存 plan 表的一行：DEK 的**唯一**驻留处（不落盘、不进 DB、不跨重启）。"""

    plan_fingerprint: str
    pack_id: str
    pack_sha256: str
    target_fingerprint: str
    write_set: WriteSet
    dek: bytes
    repo_passphrases: dict[str, bytes]
    rclone_pass: bytes | None
    unit_blocks: dict[str, dict[str, bytes]]   # 只存 meta（已解密），data 按需再解
    selected_unit_ids: tuple[str, ...]          # 本次选中的单元；apply 只解这些 data 块
    present_units: tuple[dict[str, Any], ...]   # target_fingerprint 输入，apply 复核②复用
    opened: Any
    expires_epoch: float
    created_at: str
    # W8 分级确认（服务端复核档位 + L1 短码）；有默认值字段置于无默认值字段之后
    confirm_level: str = "L0"
    confirm_short: str = ""
    # manifest.salt（base64 串）：apply 复核②重算目标机指纹时要用它派生 owner 指纹。
    # 非机密（明文 manifest 里就有），故不随 drop_dek 清除。
    pack_salt: str = ""

    def drop_dek(self) -> None:
        """到期即真丢 DEK（连同口令与已解 meta 一起清，不是打过期标记）。"""
        self.dek = b""
        self.repo_passphrases = {}
        self.rclone_pass = None
        self.unit_blocks = {}
        self.selected_unit_ids = ()
        self.present_units = ()
        self.opened = None

    @property
    def has_dek(self) -> bool:
        return bool(self.dek)


class PlanTable:
    """进程内存 plan 表（W8 挂 main.py lifespan；重启即空，符合 DEK 不跨重启）。

    apply 第③道复核「plan_fingerprint 在服务端 plan 表内且未过期」由本表提供。
    同一 pack_id 重新 plan 会替换旧条目（并立即丢弃旧 DEK），不给攻击者留旧窗口。
    """

    def __init__(self) -> None:
        self._entries: dict[str, PlanEntry] = {}
        # P0-7：登记「被显式清除」的 pack_id（E80 / apply 结束即删）。TTL 到期与
        # 「被用户清除」是两种不同原因，404 的 data.reason 必须能分开
        # （R-028-04〔v1.4〕：两处过期两个语义，复用既有码、不新增）。重启即空：
        # 启动会清空整个暂存区，此时退回 staged_expired 语义正确。
        self._cleared: set[str] = set()

    def put(self, entry: PlanEntry) -> None:
        old = self._entries.get(entry.pack_id)
        if old is not None:
            old.drop_dek()
        self._entries[entry.pack_id] = entry
        # 同一个包重新预检＝包还在，旧的「已清除」标记不该再生效。
        self._cleared.discard(entry.pack_id)

    def mark_cleared(self, pack_id: str) -> None:
        """登记一次**显式清除**（不是 TTL 到期）：供 404 分流 staged_cleared。"""
        if len(self._cleared) >= 1024:  # 进程内存不无限增长；最坏退回 expired 语义
            self._cleared.clear()
        self._cleared.add(pack_id)

    def was_cleared(self, pack_id: str) -> bool:
        return pack_id in self._cleared

    def get(self, plan_fingerprint: str) -> PlanEntry | None:
        """按指纹取条目；已过期则**主动丢 DEK**并从表中删除，返回 None。"""
        for pack_id, entry in list(self._entries.items()):
            if entry.plan_fingerprint != plan_fingerprint:
                continue
            if entry.expires_epoch <= _now_epoch():
                entry.drop_dek()
                del self._entries[pack_id]
                return None
            return entry
        return None

    def drop(self, pack_id: str) -> None:
        """E80 立即清除 / apply 结束即删：引用该 pack_id 的 plan 立即失效。"""
        entry = self._entries.pop(pack_id, None)
        if entry is not None:
            entry.drop_dek()

    def purge_expired(self) -> int:
        """懒清扫（每次 plan 成功时顺带跑），返回清理条数。"""
        removed = 0
        for pack_id, entry in list(self._entries.items()):
            if entry.expires_epoch <= _now_epoch():
                entry.drop_dek()
                del self._entries[pack_id]
                removed += 1
        return removed

    def __len__(self) -> int:
        return len(self._entries)


# 进程内单例（W8 接线时由 main.py 持有；本波测试直接用 PlanTable() 隔离）
_default_table = PlanTable()


def get_plan_table() -> PlanTable:
    """返回进程内 plan 表单例（W8 路由层共用同一实例）。"""
    return _default_table


def staged_loss(table: PlanTable | None, pack_id: str) -> tuple[str, str]:
    """暂存失联 404 的**两码拆分**（P0-7 / R-028-04〔v1.4〕，单一事实源）。

    「TTL 到期 / 重启清空」与「用户点了立即清除 / apply 执行完即删」是两种不同原因，
    PRD 要求 404 带可区分的结构化原因，前端才能把用户导回正确下一步。两处都**复用**
    既有 404 ``NOT_FOUND``，不新增错误码；plan 失效走另一条 409 ``SITE_PLAN_STALE``。

    Returns:
        ``(message, reason)``，reason ∈ ``{"staged_cleared", "staged_expired"}``。
    """
    if table is not None and table.was_cleared(pack_id):
        return "暂存包已被清除，请重新上传包（重新选择文件后上传）", "staged_cleared"
    return "暂存包已过期或不存在，请重新上传包", "staged_expired"


# ---------------------------------------------------------------- 内部工具


def _now_epoch() -> float:
    return now_utc().timestamp()


def _remaining_seconds(expires_at: str) -> int:
    """按服务端 UTC 时刻算剩余秒数（不是客户端时钟比绝对时间）。"""
    from app.utils.time import parse_iso

    expires = parse_iso(expires_at)
    if expires is None:
        return 0
    return max(0, int((expires - now_utc()).total_seconds()))


def _sha(payload: Any) -> str:
    return hashlib.sha256(canonical_json(payload)).hexdigest()


def _target_fingerprint(probe: dict[str, Any], present_units: list[dict[str, Any]]) -> str:
    """§10.9.5：schema_version + present_units + active_jobs + caps 的规范化摘要。"""
    return _sha(
        {
            "schema_version": probe["schema_version"],
            "present_units": present_units,
            "active_jobs": probe["active_jobs"],
            "caps": {
                "passfile_writable": True,      # W6 写侧探测；plan 阶段只读，按目标机能力口径占位
                "restic_available": True,
                "conf_encrypted": False,
                "conf_writable": True,
            },
        }
    )


def _state_for(fingerprint: str, present: frozenset[str]) -> str:
    """三态机读码：``added`` / ``overwritten``（单元在目标机是否已有对应对象）。

    判据是**owner 指纹是否落在目标机已有指纹集合里**（P0-3）：旧实现拿不透明
    ``unit_id`` 去比真实 ``repo_ids``，两边永远不可能相等 → 恒「新增」、L1 永不
    触发、单击确认就能覆写目标机已有仓库。指纹由同一 ``owner_fingerprint(salt, …)``
    在导出侧（写 meta）与 plan 侧（算目标机已有集合）派生，故可比。
    """
    return STATE_OVERWRITTEN if fingerprint in present else STATE_ADDED


def _target_index(probe: dict[str, Any], pack_salt: bytes) -> dict[str, dict[str, int]]:
    """目标机已有单元的「将被替换对象计数」，键为 owner 指纹（P0-3）。

    计数口径（R-028-04 覆盖项）：任务数 / 历史作业数 / 凭据组键数；不含凭据值、
    不含条目 ID、不含 config 键名。凭据归属只问 ``crypto.cred_owner_counts``。
    """
    creds = cred_owner_counts(probe.get("config_keys_with_value") or ())
    repo_stats = probe.get("repo_stats") or {}
    index: dict[str, dict[str, int]] = {}
    # 以 probe["repo_ids"] 为准（不是 repo_stats 的键）：目标机存在但一条任务/作业都
    # 没有的仓库同样算「已有」，漏掉它就会报「新增」→ 单击确认覆写（P0-3 原症状）。
    for repo_id in probe["repo_ids"]:
        stats = repo_stats.get(str(repo_id)) or {}
        index[owner_fingerprint(pack_salt, str(repo_id))] = {
            "tasks": int(stats.get("tasks", 0)),
            "jobs": int(stats.get("jobs", 0)),
            "creds": int(creds.get(str(repo_id), 0)),
        }
    if probe["counts"]["config"] > 0:
        index.setdefault(
            owner_fingerprint(pack_salt, GLOBAL_OWNER_ID),
            {
                "config_keys": int(probe["counts"]["config"]),
                "forms": int(probe["counts"]["rclone_credential_forms"]),
            },
        )
    if probe["admin_present"]:
        index.setdefault(owner_fingerprint(pack_salt, ADMIN_OWNER_ID), {"admin_rows": 1})
    return index


def _target_task_names(probe: dict[str, Any], pack_salt: str) -> dict[str, list[str]]:
    """目标机任务名按 owner 指纹归桶（与 :func:`_target_index` 同一派生口径）。

    只用于 ``PlanReport.selected[].existing`` 的展示层；不参与任何指纹计算。
    """
    return {
        owner_fingerprint(pack_salt, str(repo_id)): [str(name) for name in names]
        for repo_id, names in (probe.get("repo_task_names") or {}).items()
    }


def _passfile_presence(settings: Any, repo_ids: Any, pack_salt: str) -> dict[str, bool]:
    """目标机口令文件「有 / 无」（同步小 IO，由调用方 to_thread 卸载）。

    只回布尔：不回绝对路径 / 大小 / mtime（S3）。探测失败一律按「无」降级，
    不让文件面异常把预检整条打断。
    """
    out: dict[str, bool] = {}
    for repo_id in repo_ids or ():
        rid = str(repo_id)
        try:
            present = bool(settings.passfile_path(rid).is_file())
        except (AttributeError, OSError, ValueError):
            present = False
        out[owner_fingerprint(pack_salt, rid)] = present
    return out


def _task_diff(pack_names: list[str], target_names: list[str]) -> list[dict[str, str]]:
    """三档差量（§9.10.1 产品重点）：``both`` / ``target_only`` / ``pack_only``。

    ``target_only`` = 目标机有、包内没有 → 域内替换后会被删除；``pack_only`` =
    包内有、目标机没有 → 新增。同名按集合去重，顺序稳定（便于前端与断言）。
    """
    pack_set, target_set = set(pack_names), set(target_names)
    rows: list[dict[str, str]] = []
    for name in sorted(pack_set | target_set):
        if name in pack_set and name in target_set:
            state = "both"
        elif name in target_set:
            state = "target_only"
        else:
            state = "pack_only"
        rows.append({"name": name, "state": state})
    return rows


def _existing_objects(
    kind: str,
    state_code: str,
    stats: dict[str, int] | None,
    probe: dict[str, Any],
    *,
    fingerprint: str,
    target_names: dict[str, list[str]],
    passfile_present: dict[str, bool],
    pack_row: dict[str, Any],
) -> dict[str, Any]:
    """覆盖项「将被替换的现有对象」（R-028-04 / 批次 9 R-028-12）。

    右列取目标机现状、左列取 **plan 阶段已解出的 meta 块**（不新增解密路径）：
    - 任务名：两侧完整名称列表 + 三档 ``diff``；
    - 凭据组：**只给数量**（字段名会把拓扑带回响应）；
    - 口令文件：布尔「有 / 无」（绝不回路径 / 大小 / mtime）。

    名称只进 ``existing``（响应展示层）；``present_units`` / ``target_fingerprint``
    一概不碰，否则已签发的 plan 会全部失效、用户被迫重输包口令。
    """
    if state_code != STATE_OVERWRITTEN:
        return {"hint": "目标机不存在该单元，本次为纯新增"}
    stats = stats or {}
    pack_tasks = list(pack_row.get("pack_tasks") or ())
    if kind == KIND_REPO:
        target_tasks = list(target_names.get(fingerprint) or ())
        return {
            "hint": _OVERWRITE_HINT,
            "tasks": target_tasks,
            "pack_tasks": pack_tasks,
            "diff": _task_diff(pack_tasks, target_tasks),
            "creds": int(stats.get("creds", 0)),
            "pack_creds": int(pack_row.get("pack_creds", 0)),
            "passfile": bool(passfile_present.get(fingerprint, False)),
            "pack_passfile": bool(pack_row.get("pack_passfile", False)),
            "jobs": int(stats.get("jobs", 0)),
        }
    if kind == KIND_GLOBAL:
        return {
            "hint": _OVERWRITE_HINT,
            "tasks": [],
            "pack_tasks": [],
            "diff": [],
            "config_rows": int(stats.get("config_keys", probe["counts"]["config"])),
            "pack_config_rows": int(pack_row.get("counts", {}).get("config_keys", 0)),
            "forms": int(stats.get("forms", probe["counts"]["rclone_credential_forms"])),
            "creds": int(stats.get("forms", probe["counts"]["rclone_credential_forms"])),
            "pack_creds": int(pack_row.get("pack_creds", 0)),
            "rclone_conf": "rclone.conf 将被覆写（包内携带配置时）",
        }
    return {
        "hint": "覆写管理员账户（会话将失效，需重新登录）",
        "tasks": [],
        "pack_tasks": [],
        "diff": [],
    }


def confirm_level(selected: list[dict[str, Any]], *, has_admin: bool, has_creds: bool) -> str:
    """L0/L1/L2 服务端复核（§10.9.5 / R-028-05）。

    L2 判据「实际有凭据值」由调用方按 W2 Unit.counts.creds 汇总；空凭据组不抬档。
    """
    if has_admin or has_creds:
        return CONFIRM_L2
    if any(row["state_code"] == STATE_OVERWRITTEN for row in selected):
        return CONFIRM_L1
    return CONFIRM_L0


def assert_plan_fresh(table: PlanTable, plan_fingerprint: str) -> PlanEntry:
    """apply 第③道复核：plan_fingerprint 在表内且未过期，否则 409 + data.stale。

    W8 已立 SITE_PLAN_STALE：抛 409 + data{stale:["expired"]}，data 形状与 W1–W7
    一致（W8 之前复用 JOB_CONFLICT，现按 ADR 0004 错误码表换码）。
    """
    entry = table.get(plan_fingerprint)
    if entry is None:
        raise SitePlanStaleError(stale=[STALE_EXPIRED], action="replan")
    return entry


def _open_staged_and_meta(
    settings: Any,
    pack_id: str,
    password: str,
    plan_table: PlanTable,
) -> tuple[dict[str, Any], Any, dict[str, dict[str, bytes]], dict[str, dict[str, bytes]], Any]:
    """同步段：读暂存包 → 解 envelope 拿 DEK → 解全部 meta 块。

    **由调用方整段 ``asyncio.to_thread`` 卸载（C4）**：这里既有阻塞文件读 +
    sha256，也有 Argon2id KDF（``m=64 MiB / t=3 / p=1``，本机实测 133.8 ms）
    与 AES-GCM 全量解密。导出侧同一把 KDF 早在 ``to_thread(build_v3_pack)`` 内，
    预检侧此前直接留在事件循环里——L1 修的正是这个不对称。

    异常（暂存失联 404 / 包损坏 422 / 口令错 401 / 包结构非法 422）在线程里抛出后
    由 ``await`` 原样传播到调用方，错误码与 ``data`` 形状逐字节不变。

    Returns:
        ``(pack, stage_info, unit_blocks, meta_blocks, opened)``。
    """
    staged = restore_fs.read_staged(settings, pack_id)
    if staged is None:
        message, reason = staged_loss(plan_table, pack_id)
        raise NotFoundError(message, data={"reason": reason, "action": "reupload"})
    raw, stage_info = staged
    try:
        pack = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise SitePackInvalidError("暂存包内容已损坏", data={"reason": "staged_corrupt"}) from exc

    # 唯一解密点：open_pack 内部跑 Argon2id 派生 DEK；不自动解块。
    opened = open_pack(pack, password)
    # 解**全部 meta 块**：显示名 / 任务名 / 依赖边 / 计数（未选单元也要进正面清单）。
    all_unit_ids = [unit["unit_id"] for unit in pack["manifest"]["units"]]
    meta_blocks = opened.decrypt_blocks(all_unit_ids, roles=("meta",))
    unit_blocks = {uid: {"meta": blocks.get("meta", b"")} for uid, blocks in meta_blocks.items()}
    return pack, stage_info, unit_blocks, meta_blocks, opened


# ---------------------------------------------------------------- 主入口


async def plan_site_restore(
    app: Any,
    pack_id: str,
    password: str,
    *,
    units: list[str] | None = None,
    table: PlanTable | None = None,
    ttl_seconds: int | None = None,
) -> PlanReport:
    """同步只读预检（R-028-04）：解全部 meta 块 → 三态/影响面/阻碍/指纹/确认档。

    Args:
        app: FastAPI 实例（app.state.settings / db）。
        pack_id: POST /packs 返回的暂存包标识。
        password: 包口令（只在 open_pack 内存中出现，不落前端 / 不留服务端）。
        units: 勾选单元标识；None = 全选。
        table: 进程内存 plan 表（测试注入隔离实例；生产取 get_plan_table()）。
        ttl_seconds: 覆盖 TTL（测试注入；生产走 settings.site_plan_ttl_seconds）。

    Returns:
        PlanReport（不含 DEK / 口令 / 凭据值 / 包原文）。

    Raises:
        NotFoundError: 暂存包失联（过期 / 已清除）→ 404 + data{reason,action}。
        PasswordWrongError: 包口令错或包被篡改（401）。
        SitePackInvalidError: 包结构 / 闭包不闭合（422 + data.missing）。
        JobConflictError: 有 running/pending 作业（409 + data.active_jobs）。
    """
    settings = app.state.settings
    plan_table = table if table is not None else get_plan_table()
    plan_table.purge_expired()

    # 1–3) 读暂存包 / 解 envelope 拿 DEK / 解全部 meta 块：整段 offload（C4/L1）。
    # 与导出侧共用同一把 Argon2id KDF，不能再让 133.8 ms 的同步段压在事件循环上。
    pack, stage_info, unit_blocks, meta_blocks, opened = await asyncio.to_thread(
        _open_staged_and_meta, settings, pack_id, password, plan_table
    )

    # 4) 目标机现状（零写入、不写审计）
    probe = await RestoreRepo(app.state.db).plan_probe()
    if probe["active_jobs"]:
        raise JobConflictError(
            "有 running/pending 作业，预检已中止",
            data={"active_jobs": [dict(row) for row in probe["active_jobs"]]},
        )

    # 5) 单元目录以 manifest.units[] 为准（W1/W2 已派生好真实 unit_id / kind / counts /
    #    requires，不从 meta 反推第二份模型——那会重新派生出不同 unit_id 让选中集全越界）。
    #    闭包：必需依赖**自动加入**（R-028-04 ⑤），只有「选择标识本身不成立」才 422。
    pack_salt = str(pack["manifest"]["salt"])
    catalog = unit_catalog(pack["manifest"]["units"], meta_blocks)
    selected_ids, recommended, edges, fatal, advisory = _closure_from_manifest(catalog, units)
    if fatal:
        raise SitePackInvalidError(
            "所选单元无法预检（包内不存在该单元，或没有勾选任何单元）",
            data={"missing": list(fatal), "counts": {"units": len(selected_ids)}},
        )
    auto_included = set(recommended)

    # 6) 三态 / 影响面 / 未触碰正面清单 / 阻碍项 / 确认档
    # 名称级现状只进 existing：与计数级 _target_index 分开派生，指纹输入保持原样。
    target_names = _target_task_names(probe, pack_salt)
    passfile_present = await asyncio.to_thread(
        _passfile_presence, settings, probe.get("repo_ids") or (), pack_salt
    )
    target_index = _target_index(probe, pack_salt)
    present = frozenset(target_index)
    by_id = {row["unit_id"]: row for row in catalog}
    selected_set = set(selected_ids)
    selected_rows: list[dict[str, Any]] = []
    untouched_rows: list[dict[str, Any]] = []
    for row in catalog:
        uid = row["unit_id"]
        item = {
            "unit_id": uid,
            "name": row["name"],
            "kind": row["kind"],
            "counts": dict(row["counts"]),
            # 因依赖自动加入：包 meta 的标记（导出侧自动带进来的）或本次闭包补进来的
            "auto_included": bool(row.get("auto_included")) or uid in auto_included,
        }
        if row["unit_id"] in selected_set:
            fingerprint = row["owner_fingerprint"]
            item["state_code"] = _state_for(fingerprint, present)
            item["existing"] = _existing_objects(
                row["kind"],
                item["state_code"],
                target_index.get(fingerprint),
                probe,
                fingerprint=fingerprint,
                target_names=target_names,
                passfile_present=passfile_present,
                pack_row=row,
            )
            selected_rows.append(item)
        else:
            item["state_code"] = STATE_UNTOUCHED
            untouched_rows.append(item)

    # target_fingerprint 是「目标机现状」摘要，必须与本次勾选无关（§10.9.5）：
    # present_units 取**包内全部单元**在目标机是否存在，而不是 selected 子集；
    # 否则 apply 第②道「重算 target_fingerprint」会因选择不同误判 SITE_PLAN_STALE。
    present_units = unit_present_rows(catalog, probe, pack_salt)
    # 6.1) 阻碍项（R-028-04 ④ 六类）：文件面探测是阻塞 IO，事务/事件循环外跑
    fs_state = await asyncio.to_thread(_fs_blocker_inputs, settings)
    blockers: list[dict[str, str]] = _collect_blockers(probe, pack["manifest"], fs_state)
    # 闭包缺口（老包缺单元）是非阻断提示：与 D8 同精神，不拦整站恢复，但要摆到台面上
    blockers.extend(dict(item) for item in advisory)

    has_admin = any(by_id[uid]["kind"] == KIND_ADMIN for uid in selected_ids if uid in by_id)
    has_creds = any(int(by_id[uid]["counts"].get("creds", 0)) > 0 for uid in selected_ids if uid in by_id)
    level = confirm_level(selected_rows, has_admin=has_admin, has_creds=has_creds)

    # 7) 四道指纹（§10.9.5）
    # plan 侧写集用不透明 unit_id 填 repo_ids（R-028-02：标识对用户不可见），apply 从
    # data 块重建真实 repo_id 后才真正写库；两侧只要求 admin / forms 布尔一致。
    write_set = WriteSet(
        repo_ids=tuple(
            uid
            for uid in selected_ids
            if uid in by_id and by_id[uid]["kind"] == KIND_REPO
        ),
        config_keys=(),
        admin=has_admin,
        forms=any(by_id[uid]["kind"] == KIND_GLOBAL for uid in selected_ids if uid in by_id),
    )
    pack_sha = stage_info.sha256
    manifest_sha = manifest_sha256(pack["manifest"])
    target_fp = _target_fingerprint(probe, present_units)
    selection_fp = _sha({"selected": list(selected_ids), "recommended": list(recommended)})
    write_set_digest = _sha(json.loads(write_set.as_json()))
    plan_fp = _sha(
        {
            "pack_sha256": pack_sha,
            "target_fingerprint": target_fp,
            "selection_fingerprint": selection_fp,
            "write_set_digest": write_set_digest,
        }
    )

    # 8) DEK 驻进程内存（TTL 到期真丢）；口令不落前端、不留服务端
    ttl = int(ttl_seconds if ttl_seconds is not None else settings.site_plan_ttl_seconds)
    expires = utc_iso(now_utc() + timedelta(seconds=ttl))
    plan_table.put(
        PlanEntry(
            plan_fingerprint=plan_fp,
            pack_id=pack_id,
            pack_sha256=pack_sha,
            target_fingerprint=target_fp,
            write_set=write_set,
            dek=opened.dek,
            repo_passphrases=dict(opened.repo_passphrases),
            rclone_pass=opened.rclone_pass,
            unit_blocks=unit_blocks,
            selected_unit_ids=tuple(selected_ids),
            present_units=tuple(present_units),
            confirm_level=level,
            confirm_short=manifest_sha[:_CONFIRM_SHORT_LEN],
            pack_salt=pack_salt,
            opened=opened,
            expires_epoch=_now_epoch() + ttl,
            created_at=utc_iso(),
        )
    )

    return PlanReport(
        plan_fingerprint=plan_fp,
        pack_sha256=pack_sha,
        manifest_sha256=manifest_sha,
        manifest_short=manifest_sha[:_SHORT_LEN],
        confirm_short=manifest_sha[:_CONFIRM_SHORT_LEN],
        target_fingerprint=target_fp,
        ttl_seconds=ttl,
        expires_at=expires,
        selected=tuple(selected_rows),
        untouched=tuple(untouched_rows),
        recommended=tuple(recommended),
        edges=tuple(edges),
        blockers=tuple(blockers),
        confirm_level=level,
        write_set_digest=write_set_digest,
        warn_remaining_seconds=int(settings.site_plan_warn_remaining_seconds),
    )


def unit_catalog(
    units: list[dict[str, Any]], meta_blocks: dict[str, dict[str, bytes]]
) -> list[dict[str, Any]]:
    """以 manifest.units[] 为单元目录（真实 unit_id 由 W1/W2 派生，不重建第二份模型）。

    显示名优先取 meta 块的 display_name（W4 导出写进去的用户可见名），回退 kind；
    ``owner_fingerprint`` 取 meta 块里的加盐指纹（P0-3）：它是「目标机是否已有该单元」
    唯一可比的量——真实 repo_id 只在 data 块里，plan 阶段不解 data。

    缺指纹一律 422（fail-closed）：老口径的 v3 包没有这个字段，静默按「新增」处理
    正是 P0-3 的成因（单击确认覆写已有仓库），不做这种兼容。
    """
    out: list[dict[str, Any]] = []
    for unit in units:
        uid = str(unit["unit_id"])
        raw_meta = meta_blocks.get(uid, {}).get("meta", b"") or b""
        try:
            meta = json.loads(raw_meta.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError) as exc:
            raise SitePackInvalidError(
                "备份包单元元数据损坏", data={"reason": "unit_meta_corrupt"}
            ) from exc
        fingerprint = str(meta.get("owner_fingerprint") or "")
        if not fingerprint:
            raise SitePackInvalidError(
                "备份包缺少归属指纹，无法判定影响面；请用当前版本重新导出",
                data={"reason": "owner_fingerprint_missing"},
            )
        out.append(
            {
                "unit_id": uid,
                "kind": str(unit.get("kind") or ""),
                "owner_fingerprint": fingerprint,
                "name": str(meta.get("display_name") or unit.get("kind") or uid),
                "counts": dict(unit.get("counts") or {}),
                # 批次 9 左列：复用**同一个已解密的 meta 块**，不再解一次、也不碰 data。
                "pack_tasks": tuple(str(item) for item in meta.get("task_names") or ()),
                "pack_creds": int((unit.get("counts") or {}).get("creds", 0)),
                "pack_passfile": bool((unit.get("counts") or {}).get("passfiles", 0)),
                "requires": tuple(str(item) for item in unit.get("requires") or ()),
                "remote": meta.get("remote"),
                # 导出侧因依赖自动加入的标记（R-028-02/14）：由包的 meta 块带过来，
                # 供报告「因依赖自动加入」醒目标记；理由文案只在包内（不回显句柄）。
                "auto_included": bool(meta.get("auto_included")),
            }
        )
    return out


def unit_present_rows(
    catalog: list[dict[str, Any]], probe: dict[str, Any], pack_salt: str | bytes
) -> list[dict[str, Any]]:
    """目标机现状摘要（target_fingerprint 的唯一输入构造点）。

    plan 与 apply 复核②共用本函数：apply 侧用**重新探测**的 ``probe`` 调用它，
    才是真的「重算目标机指纹」——复用 plan 时的 present_units 等于没复核（P1-3）。
    """
    present = frozenset(_target_index(probe, pack_salt))
    return [
        {
            "unit_id": row["unit_id"],
            "exists": _state_for(row["owner_fingerprint"], present) == STATE_OVERWRITTEN,
            "counts_hash": _sha(row["counts"]),
        }
        for row in catalog
    ]


def _closure_from_manifest(
    catalog: list[dict[str, Any]], selection: list[str] | None
) -> tuple[
    tuple[str, ...],
    tuple[str, ...],
    tuple[dict[str, str], ...],
    tuple[dict[str, str], ...],
    tuple[dict[str, str], ...],
]:
    """基于 manifest requires 边的**依赖自动闭包**（R-028-04 ⑤ / R-028-02/14）。

    与导出侧同一条口径：必需依赖**自动加入**并明目标记（``recommended`` → 报告行的
    ``auto_included``），不再把「用户没勾依赖」当错误——包里带了 global 却只勾了
    ``repo:default``，用户的本意显然不是「恢复一个缺全局配置的半成品」。

    「勾了什么 = 动了什么」并不因此破：这里返回的 ``selected`` **就是** plan 登记进
    ``PlanEntry.selected_unit_ids`` 的集合，apply 只按它解密写入，报告里每个自动加入的
    单元都带 ``auto_included=true``。

    Returns:
        (selected, recommended, edges, fatal, advisory)
        - ``fatal``：选择标识本身不成立（包内没有该单元 / 显式空选择）→ 422；
        - ``advisory``：依赖目标不在包内（老包缺单元）→ 非阻断提示，与 D8 同精神。
    """
    by_id = {row["unit_id"]: row for row in catalog}
    all_ids = [row["unit_id"] for row in catalog]
    chosen = list(dict.fromkeys(all_ids if selection is None else [str(item) for item in selection]))
    kept: list[str] = []
    fatal: list[dict[str, str]] = []
    for uid in chosen:
        if uid not in by_id:
            fatal.append(
                {
                    "code": "UNIT_NOT_IN_PACK",
                    "entry": uid,
                    "detail": "备份包内没有该单元",
                    "hint": "请重新预检：勾选只能落在包内已有的单元",
                }
            )
            continue
        kept.append(uid)
    if selection is not None and not kept:
        fatal.append(
            {
                "code": "EMPTY_SELECTION",
                "entry": "selection",
                "detail": "没有勾选任何恢复单元",
                "hint": "请至少勾选一个单元，或使用「全选所有单元（整站接管）」预设",
            }
        )

    selected_set = set(kept)
    recommended: list[str] = []
    edges: list[dict[str, str]] = []
    advisory: list[dict[str, str]] = []
    seen_advisory: set[str] = set()
    frontier = list(kept)
    while frontier:
        uid = frontier.pop()
        for target_id in by_id[uid]["requires"]:
            edges.append({"from": uid, "to": target_id, "reason": "G3/G5:dependency"})
            if target_id in selected_set:
                continue
            if target_id not in by_id:
                code = "CLOSURE_GAP_ADVISORY"
                if code not in seen_advisory:
                    seen_advisory.add(code)
                    advisory.append(
                        {
                            "code": code,
                            "detail": "该单元依赖的恢复单元不在备份包内，无法随本次恢复一并写入",
                            "action": "请用当前版本重新导出完整包，或在恢复后手工补齐该依赖",
                        }
                    )
                continue
            selected_set.add(target_id)
            frontier.append(target_id)
            if target_id not in recommended:
                recommended.append(target_id)
    # 保序按包内顺序输出（集合顺序漂移会改变 selection_fingerprint）
    selected = [uid for uid in all_ids if uid in selected_set]
    return tuple(selected), tuple(recommended), tuple(edges), tuple(fatal), tuple(advisory)


# ---------------------------------------------------------------- 阻碍项（R-028-04 ④）


def _dir_writable(path_like: Any) -> bool:
    """目录能否落文件（含 ``ENOTDIR`` 形态：父级被造成普通文件）。

    只做**静态判定**：不建目录、不写探测文件（plan 必须零业务写入）。判定顺序：
    目标存在 → 必须是目录且可写；目标不存在 → 最近的已存在祖先必须是目录且可写。
    父级是普通文件时，``Path.exists()`` 对子路径返回 False，向上走会撞到那个文件，
    ``is_dir()`` 为假 → 判定不可写（正是真机上的复现形态）。
    """
    raw = str(path_like or "").strip()
    if not raw:
        return False
    candidate = Path(raw)
    while not candidate.exists() and candidate.parent != candidate:
        candidate = candidate.parent
    try:
        if not candidate.is_dir():
            return False
        return os.access(candidate, os.W_OK | os.X_OK)
    except OSError:  # pragma: no cover - 权限/竞态兜底
        return False


def _target_conf_encrypted(settings: Any) -> bool:
    """目标机 rclone.conf 是否处于加密态（conf 不存在视为未加密）。"""
    conf_path = Path(str(resolve_conf_path(settings)))
    try:
        if not conf_path.is_file():
            return False
        return bool(conf_encrypted(str(conf_path)))
    except OSError:  # pragma: no cover - 坏挂载兜底
        return False


def _target_conf_exists(settings: Any) -> bool:
    """目标机是否已有 rclone.conf（False = 全新容器，apply 会写入包内 conf/pass）。"""
    try:
        return Path(str(resolve_conf_path(settings))).is_file()
    except OSError:  # pragma: no cover - 坏挂载兜底
        return False


def _passfile_usable(path: Path) -> bool:
    """口令文件是否可用（存在 + 非空）；与 ``crypto._derive_key_for_info`` 同口径。"""
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:  # pragma: no cover - 坏挂载兜底
        return False


def _fs_blocker_inputs(settings: Any) -> dict[str, bool]:
    """阻碍项需要的文件面现状（阻塞 IO：调用方必须 ``asyncio.to_thread``）。"""
    return {
        "passfile_dir_writable": _dir_writable(settings.passfile_root),
        "conf_exists": _target_conf_exists(settings),
        "conf_encrypted": _target_conf_encrypted(settings),
        # 批次 4 S1-6：全局敏感键用 default 口令文件加封，缺它会在 apply 写入阶段
        # 抛 CredentialKeyUnavailableError（预检必须提前拦，不能让用户点了才炸）。
        "default_passfile_present": _passfile_usable(settings.passfile_path(DEFAULT_REPO_ID)),
    }


def _has_global_sensitive_values(manifest: dict[str, Any]) -> bool:
    """包内是否含有值的**全局敏感键**（只读明文 manifest，不解 data 块）。

    ``build_units`` 给 global 单元写的 ``counts.creds`` 正是「非 cred.* 前缀、敏感、
    有值」的键数；这些键的密钥源恒是 default 口令文件（``crypto.py:339``）。
    """
    for unit in manifest.get("units") or ():
        if unit.get("kind") != KIND_GLOBAL:
            continue
        counts = unit.get("counts") or {}
        try:
            if int(counts.get("creds") or 0) > 0:
                return True
        except (TypeError, ValueError):
            continue
    return False


def _kdf_weaker(kdf: Any) -> bool:
    """包口令的 KDF 参数是否低于当前版本生产值（老包用弱参数 → 提示重导）。"""
    if not isinstance(kdf, dict):
        return False
    try:
        values = (int(kdf.get("m_kib") or 0), int(kdf.get("t") or 0), int(kdf.get("p") or 0))
    except (TypeError, ValueError):
        return False
    return any(
        got < floor for got, floor in zip(values, (KDF_M_KIB, KDF_T, KDF_P), strict=True)
    )


def _collect_blockers(
    probe: dict[str, Any], manifest: dict[str, Any], fs_state: dict[str, bool]
) -> list[dict[str, str]]:
    """PRD R-028-04 ④ 的阻碍项（每条都带可操作动作，不做「有问题」这种废话文案）。

    六类：活跃作业 / 依赖不闭合（advisory 形态由闭包给出）/ 密码目录不可写 /
    conf 加密态不一致（**仅目标机已有 conf 时**；全新容器没有旧 conf 可破坏，
    apply 自带 conf+pass 落盘与口令通道重建，不该拦）/ 包版本（schema 过高）/
    包口令强度（KDF 低于当前版本）。
    """
    blockers: list[dict[str, str]] = []
    if probe["active_jobs"]:
        blockers.append(
            {
                "code": "ACTIVE_JOB",
                "detail": "有 running/pending 作业",
                "action": "等作业结束后重新预检（预检不会替你取消作业）",
            }
        )
    if int(manifest.get("schema_version") or 0) > int(probe["schema_version"]):
        blockers.append(
            {
                "code": "SCHEMA_NEWER",
                "detail": "包的数据结构版本高于目标机",
                "action": "先把目标机升级到与源机同版本（旧版本写不出新结构）",
            }
        )
    if _kdf_weaker(manifest.get("kdf")):
        blockers.append(
            {
                "code": "PACK_KDF_WEAK",
                "detail": "包口令的加密强度参数低于当前版本默认值",
                "action": "用当前版本重新导出该包后再恢复（只影响保护强度，不影响内容）",
            }
        )
    if not fs_state.get("passfile_dir_writable", True):
        blockers.append(
            {
                "code": "PASSFILE_DIR_NOT_WRITABLE",
                "detail": "目标机密码文件目录不可写（不存在 / 父级不是目录 / 无写权限）",
                "action": "修正 PASSFILE_ROOT 的挂载与权限后重新预检（否则写入阶段必失败）",
            }
        )
    # S1-6：blocker code 复用既有阻碍项通道（plan 200 + blockers[]），**不新增
    # HTTP 错误码**，故 ERROR_STATUS 不变；判据要求「无全局敏感键时不得误报」。
    if _has_global_sensitive_values(manifest) and not fs_state.get("default_passfile_present", True):
        blockers.append(
            {
                "code": "DEFAULT_PASSFILE_MISSING",
                "detail": "目标机尚未设置默认仓库口令，包内的全局敏感项无法加密写入",
                "action": (
                    "先在目标机创建默认仓库并设置口令（或改用整站接管，让包内默认仓库单元一同恢复），"
                    "再重新预检"
                ),
            }
        )
    # 仅当目标机**已有** conf 时才拦加密态不一致：全新容器没有旧配置会被覆盖，
    # 且 apply 写包内 conf+rclone.pass 后热重建口令通道（config_hot_reload），远端可用。
    rclone = manifest.get("rclone") or {}
    if (
        bool(rclone.get("included"))
        and bool(fs_state.get("conf_exists"))
        and bool(rclone.get("conf_encrypted")) != bool(fs_state.get("conf_encrypted"))
    ):
        blockers.append(
            {
                "code": "CONF_ENCRYPTION_MISMATCH",
                "detail": "包内 rclone 配置与目标机已有配置的加密态不一致",
                "action": (
                    "先在目标机把已有的 rclone.conf 调成与源机相同的加密态"
                    "（加密态需要 rclone.pass 与 conf 配套，否则远端不可用）"
                ),
            }
        )
    return blockers
