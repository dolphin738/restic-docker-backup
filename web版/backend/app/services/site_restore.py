"""全站备份 / 恢复 v2 的导出与上传暂存编排（W4，纯新增、未接线）。

本模块只服务 v2（恢复单元 + 包格式 3）；W11 起旧 A 级全站面已物理删除，
包格式 v3 是全站包唯一实现（ADR 0004 / §10.9.9）。
W11 删旧面时本模块独立存活。

职责（§10.9.3 / §10.9.5 / ADR 0004 Consequences）：

- collect_v3_state(app)：事务内读 DB、事务外读文件，产出「按单元分桶」的明文载荷
  （repos / tasks / config / passfiles / admin / forms / rclone 文件字节）。
  **仓库口令原始字节单独走 envelope，绝不进 data 块**（R-028-01 验收）。
- build_v3_pack(...)：用 W2 build_units 构造单元目录 → W1 seal_pack 封包，返回
  外层五键 + manifest_sha256 短码（R-028-01 导出成功页与审计同一短码）。
- export_site_pack(app, password, units=None)：导出总入口，含**四条 fail-closed**
  （R-028-03）：空选择拒绝、在用仓库缺口令文件拒绝并指名、conf 加密态下口令不可读拒绝、
  口令长度校验；单元级选择**先做依赖闭包再封包**（R-028-02/14：必需依赖自动加入并在
  单元 meta 块明示 ``auto_included`` + 「为什么加入」，不做静默包含、也不把「用户没勾
  依赖」当错误）。
- stage_upload(settings, pack)：上传暂存（系统临时目录、不落 /data），返回
  expires_at / ttl_seconds（R-028-04），并顺带清过期项。

硬约束（交接 §4）：
1. **repo.url 全量只在 data 块**，meta 只留远端名（可能含 bucket / endpoint）。
2. plan 到期真丢 DEK —— 属 W5，本模块不持有 DEK（seal_pack 内部一次性用完即弃）。
3. 暂存包落系统临时目录，不落 /data；恢复点才落 /data（判据：跨重启存活）。
4. 错误码登记面三处不动：复用既有 SitePackInvalidError / SitePassfileIncompleteError /
   ValidationError，**零新增错误码**（ERROR_STATUS 仍 34）。

纪律：A1（DB 只经 SiteRepo / RestoreRepo）、S2（无自由命令）、S3（口令/凭据不进日志、
审计、异常、data 块）、C8（时间语义只走 utils/time）；阻塞 IO 一律 asyncio.to_thread。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import importlib.metadata
import json
import os
import re
import shutil
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.constants import (
    SITE_PACK_BLOCK_MAX_BYTES,
    SITE_PACK_MAX_BYTES,
    SITE_PACK_STAGE_TTL_SECONDS,
)
from app.db.repositories.restore_repo import RestoreRepo
from app.errors import SitePackInvalidError, SitePassfileIncompleteError, ValidationError
from app.services import restore_fs
from app.services.crypto import SENSITIVE_PREFIXES, is_sensitive, owner_of
from app.services.pack_v3 import (
    CIPHER,
    KDF_ALGO,
    KDF_M_KIB,
    KDF_P,
    KDF_T,
    canonical_json,
    manifest_sha256,
    owner_fingerprint,
    seal_pack,
    unit_id_for,
)
from app.services.rclone import conf_encrypted, resolve_conf_path
from app.services.rclone_crypto import resolve_pass_path
from app.utils.restore_units import (
    ADMIN_OWNER_ID,
    G4_REASON,
    GLOBAL_OWNER_ID,
    KIND_ADMIN,
    KIND_GLOBAL,
    KIND_REPO,
    REQ_G3,
    REQ_G5,
    Unit,
    UnitSet,
    build_units,
    resolve_units,
)
from app.utils.time import utc_iso

__all__ = [
    "ExportReport",
    "build_v3_pack",
    "collect_v3_state",
    "describe_unit_graph",
    "export_site_pack",
    "stage_upload",
]

# KDF 生产参数在 pack_v3（写侧单一真源）：KDF_M_KIB / KDF_T / KDF_P，此处不再复制一份。
_PASSWORD_MIN_LENGTH = 10  # 包口令长度下限（保护全部凭据）
_SALT_BYTES = 16
_SHORT_LEN = 12
# state 内部通道键：仓库口令原始字节只进 envelope、绝不写进任何数据块。
# 常量化（B3）避免魔法字面量散落在采集/切分/过滤三处。
_PASSPHRASES_KEY = "_passphrases"

# fail-closed 文案（R-028-03 验收：四种拒绝各有一致文案与下一步动作）
_EMPTY_SELECTION_MSG = "没有勾选任何恢复单元，请至少勾选一个单元或使用「全选所有单元」预设"
_UNKNOWN_UNIT_MSG = "所选恢复单元在源机现状中不存在，请刷新单元列表后重新勾选"
_PASSFILE_MISSING_HINT = "请在该仓库补齐密码文件后重新导出（缺口令文件的仓库导入后不可读）"
_CONF_PASS_UNREADABLE = "源机 rclone.conf 已加密但配置口令不可读，导出的包在新机不可用；请先恢复 rclone.pass"
_CONF_UNREADABLE = "rclone.conf 不可读，请检查挂载与权限"
_PACK_TOO_LARGE = "备份包超过单包上限（{limit} 字节），请减少单元后重新导出"
# 固定单元的归属标识（repo / global / admin 三选一；owner 口径见 _selection_owners）
_FIXED_OWNER_IDS = frozenset({GLOBAL_OWNER_ID, ADMIN_OWNER_ID})

# 导出侧剔除的运行期列（v2 仍保留 id/tag/repo_id）
_TASK_DROP = frozenset({"last_run_at", "dry_run_pending"})


@dataclass(frozen=True)
class ExportReport:
    """导出成功回执（R-028-01 短码与审计同一值；不含任何凭据）。"""

    pack: dict[str, Any]
    manifest_short: str
    manifest_sha256: str
    pack_sha256: str
    units: tuple[str, ...]
    unit_names: tuple[str, ...]
    block_count: int
    # canonical_json(pack) 的原字节：下载 / 暂存 / pack_sha256 的**唯一口径**。
    # 路由不得再 json.dumps(indent=...) 另发一份——那会让下载文件与 pack_sha256
    # 对不上，也让 stage_upload 重新序列化一次（2026-11-13 L2）。
    raw: bytes


def _app_version() -> str:
    """应用版本（manifest 诊断字段，不参与校验）。"""
    try:
        return importlib.metadata.version("restic-web")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def _file_evidence(path: Path) -> tuple[str, str, int]:
    """读文件证据三元组：base64 内容 + sha256 + mtime_ns（§10.9.3 passfiles 只留这些）。"""
    data = path.read_bytes()
    return base64.b64encode(data).decode("ascii"), hashlib.sha256(data).hexdigest(), path.stat().st_mtime_ns


def _read_passfiles(settings: Any, repo_ids: Iterable[str]) -> tuple[dict[str, bytes], list[dict[str, Any]]]:
    """读在用仓库口令文件：原始字节只进 envelope，载荷里只留 {repo_id, sha256, mtime_ns}。

    Raises:
        SitePassfileIncompleteError: 口令文件**存在但读不出来**（权限 / IO 错误）。
            这是 D5 的落点：``_missing_passfiles`` 的 ``is_file()`` 判不出「存在但不可
            读」，裸 ``OSError`` 会冒成 500；与「缺失」同口径 422，文案必须能区分两者
            （缺失 → 去补文件；不可读 → 去改权限 / 换挂载），并同样点名仓库。只查调用方
            传入的仓库（导出侧 = 闭包内被选中的仓库）。
    """
    passphrases: dict[str, bytes] = {}
    evidence: list[dict[str, Any]] = []
    unreadable: list[str] = []
    for repo_id in repo_ids:
        path = settings.passfile_path(repo_id)
        try:
            raw = path.read_bytes()
            stat = path.stat()
        except OSError:
            unreadable.append(str(repo_id))
            continue
        passphrases[str(repo_id)] = raw
        evidence.append(
            {
                "repo_id": str(repo_id),
                "sha256": hashlib.sha256(raw).hexdigest(),
                "mtime_ns": stat.st_mtime_ns,
            }
        )
    if unreadable:
        listed = "、".join(unreadable[:10])
        raise SitePassfileIncompleteError(
            repo_ids=tuple(unreadable),
            message=(
                f"以下仓库的密码文件存在但无法读取（权限或 IO 错误），导出已中止"
                f"（包会不完整）：{listed}"
            ),
        )
    return passphrases, evidence


def _missing_passfiles(settings: Any, repo_ids: Iterable[str]) -> list[str]:
    return [repo_id for repo_id in repo_ids if not settings.passfile_path(repo_id).is_file()]


async def _collect_rclone_files(settings: Any, *, include: bool) -> tuple[bytes | None, bytes | None, bool, list[str]]:
    """采集 rclone.conf / rclone.pass 原始字节 + conf 加密态（conf 口令只在 envelope）。

    Returns:
        (conf_bytes, pass_bytes, conf_encrypted, warnings)。conf 不存在不算错（记 warning）。
    """
    warnings: list[str] = []
    conf_path = Path(resolve_conf_path(settings))
    encrypted = await asyncio.to_thread(conf_encrypted, str(conf_path))
    conf_exists = await asyncio.to_thread(conf_path.is_file)
    conf_bytes: bytes | None = None
    pass_bytes: bytes | None = None
    if include and conf_exists:
        try:
            conf_bytes = await asyncio.to_thread(conf_path.read_bytes)
        except OSError as exc:
            raise ValidationError(_CONF_UNREADABLE) from exc
    elif include:
        warnings.append("源机未配置 rclone.conf（可能未用 rclone 后端）")
    if include and encrypted:
        pass_path = resolve_pass_path(settings)
        if not await asyncio.to_thread(pass_path.is_file):
            raise SitePassfileIncompleteError(message=_CONF_PASS_UNREADABLE)
        try:
            pass_bytes = await asyncio.to_thread(pass_path.read_bytes)
        except OSError as exc:
            raise SitePassfileIncompleteError(message=_CONF_PASS_UNREADABLE) from exc
    return conf_bytes, pass_bytes, encrypted, warnings


# ---------------------------------------------------------------- 采集


async def _load_db_state(app: Any) -> dict[str, Any]:
    """DB 一致快照 + config 明文（**零文件 IO**），文件面由下面两个 attach 补。

    与 ``collect_v3_state`` 拆开的唯一理由是导出侧要「先算依赖闭包、再决定读哪些
    文件」：闭包边（G3/G5）只看 repos / tasks / config，若先读文件再算闭包，就会
    对一个**本来不带 global** 的导出去读 conf（fail-closed 用错对象），或漏读被自动
    加入仓库的口令文件。
    """
    dump = await RestoreRepo(app.state.db).dump_state()
    rows = await app.state.config_repo.list_all()
    config = [
        {"key": row.key, "value": row.value, "source": str(row.source)}
        for row in rows
    ]
    warnings: list[str] = [
        f"config 键 {row.key} 在源机无法解密，已导出为空值"
        for row in rows
        if row.degraded
    ]
    tasks = [
        {key: value for key, value in row.items() if key not in _TASK_DROP}
        for row in dump["tasks"]
    ]
    return {
        "schema_version": int(dump["schema_version"]),
        "app_version": await asyncio.to_thread(_app_version),
        "created_at": utc_iso(),
        "repos": [dict(row) for row in dump["repos"]],
        "tasks": tasks,
        "config": config,
        "passfiles": [],
        "admin": dict(dump["admin"]) if dump["admin"] is not None else None,
        "forms": [dict(row) for row in dump["forms"]],
        "rclone_conf": None,
        "rclone_pass": None,
        "conf_encrypted": False,
        "warnings": warnings,
        _PASSPHRASES_KEY: {},  # 内部通道：只进 envelope，绝不写进任何块
    }


async def _attach_passfiles(
    state: dict[str, Any], settings: Any, repo_ids: Iterable[str]
) -> None:
    """口令文件 fail-closed + 读取（只针对给定仓库；缺一个就拒绝并指名）。"""
    checked = tuple(str(repo_id) for repo_id in repo_ids)
    missing = await asyncio.to_thread(_missing_passfiles, settings, checked)
    if missing:
        raise SitePassfileIncompleteError(repo_ids=tuple(missing))
    passphrases, evidence = await asyncio.to_thread(_read_passfiles, settings, checked)
    state[_PASSPHRASES_KEY] = passphrases
    state["passfiles"] = evidence


async def _attach_rclone(state: dict[str, Any], settings: Any, *, include: bool) -> None:
    """rclone 文件面（conf / pass 原始字节；口令字节随后只进信封）。"""
    conf_bytes, rclone_pass, encrypted, warnings = await _collect_rclone_files(
        settings, include=include
    )
    state["rclone_conf"] = conf_bytes
    state["rclone_pass"] = rclone_pass
    state["conf_encrypted"] = encrypted
    state["warnings"].extend(warnings)


async def collect_v3_state(
    app: Any,
    *,
    include_rclone: bool = True,
    passfile_repo_ids: Iterable[str] | None = None,
) -> dict[str, Any]:
    """导出用状态（DB 一致快照 + 文件面），按单元分桶前的原始载荷（纯内存）。

    Args:
        app: FastAPI 实例（app.state.settings / db / config_repo）。
        include_rclone: 是否把 rclone.conf 与凭据表单打进包。
        passfile_repo_ids: 只对这些仓库做口令文件 fail-closed 与读取（R-028-03：
            「只对**选中**仓库 fail-closed」——未勾选的仓库缺口令文件不该拦住导出）。
            None = 全部在用仓库（旧口径，等价于整站接管预设）。

    Returns:
        含 repos / tasks / config / passfiles_evidence / admin / forms / rclone 字节 /
        conf_encrypted / schema_version / app_version / created_at / warnings 的字典。
        **仓库口令原始字节不在返回字典里**（单独由 export_site_pack 传给信封）。

    Raises:
        SitePassfileIncompleteError: 在用的选中仓库缺口令文件，或 conf 加密但口令不可读。
        ValidationError: conf 存在但不可读。
    """
    state = await _load_db_state(app)
    all_repo_ids = tuple(str(row["id"]) for row in state["repos"])
    checked = all_repo_ids if passfile_repo_ids is None else tuple(
        str(repo_id) for repo_id in passfile_repo_ids
    )
    await _attach_passfiles(state, app.state.settings, checked)
    await _attach_rclone(state, app.state.settings, include=include_rclone)
    return state


# ---------------------------------------------------------------- 分桶 / 封包


def _inclusion_fields(unit_id: str, reasons: Mapping[str, str]) -> dict[str, Any]:
    """单元 meta 块的「因依赖自动加入」标记（R-028-02/14）。

    只有自动加入的单元带 ``auto_included: true`` + 一句可展示的理由；用户显式勾选的
    单元写显式 ``false``（**不再恒 False**：plan 侧据此渲染「因依赖自动加入」标记）。
    理由里**只有显示名**，不含 unit_id / repo_id 等句柄（R-028-02 标识不可见）。
    """
    reason = reasons.get(unit_id)
    if reason:
        return {"auto_included": True, "inclusion_reason": reason}
    return {"auto_included": False}


def _split_units(
    state: Mapping[str, Any],
    pack_salt: bytes,
    keep_unit_ids: frozenset[str] | None = None,
    inclusion_reasons: Mapping[str, str] | None = None,
) -> tuple[dict[str, dict[str, bytes]], dict[str, bytes], UnitSet]:
    """按恢复单元把载荷切成 meta / data 两块明文（硬约束 1 的落点）。

    meta 块：显示名、任务名清单、凭据组名、依赖边、计数、**加盐 owner 指纹**
    （P0-3：plan 靠它在不解 data 块的前提下判定「目标机是否已有该单元」；指纹只进
    加密块，不进明文 manifest）、**auto_included / inclusion_reason**（R-028-02/14：
    因依赖自动加入的单元必须明示，不做静默包含）。
    data 块：repos 行（含 url 全量）、backup_tasks、config 键值、admin、forms、口令文件
    证据、rclone.conf 字节（base64）——仓库口令原始字节不在这里。

    Args:
        state: collect_v3_state 的（可能已按选择过滤的）载荷。
        pack_salt: manifest.salt（unit_id 与 owner 指纹的派生源）。
        keep_unit_ids: 只封这些单元（None = 全部）。未列出的单元既不出 meta 块也不出
            data 块——「勾了什么 = 包里有什么」（R-028-03）。
        inclusion_reasons: unit_id → 可展示的自动加入理由（闭包补入的单元）。

    Returns:
        (unit_blocks, repo_passphrases_by_unit_id, unit_set)：unit_set 一并返回供
        build_v3_pack 复用，避免对同一 state/salt 再算一次 build_units（B3）。
    """
    reasons = dict(inclusion_reasons or {})
    unit_set = build_units(_unit_state(state), pack_salt)
    if unit_set.gaps:
        raise SitePackInvalidError(
            "导出载荷存在结构性断链（任务引用了包内不存在的仓库）",
            data={"reason": "structural_gap", "missing": [gap.as_dict() for gap in unit_set.gaps]},
        )

    # 按 owner 分桶（归属判定只问 crypto.owner_of，不手抄 cred. 前缀）
    tasks_by_repo: dict[str, list[dict[str, Any]]] = {}
    for task in state["tasks"]:
        tasks_by_repo.setdefault(str(task.get("repo_id") or ""), []).append(dict(task))
    config_by_repo: dict[str, list[dict[str, Any]]] = {}
    global_config: list[dict[str, Any]] = []
    for row in state["config"]:
        key = str(row.get("key") or "")
        if key.startswith(SENSITIVE_PREFIXES):
            config_by_repo.setdefault(owner_of(key), []).append(dict(row))
        else:
            global_config.append(dict(row))
    passfile_by_repo = {str(row["repo_id"]): dict(row) for row in state["passfiles"]}
    repos_by_id = {str(row["id"]): dict(row) for row in state["repos"]}

    unit_blocks: dict[str, dict[str, bytes]] = {}
    repo_passphrases: dict[str, bytes] = {}
    passphrases = state[_PASSPHRASES_KEY]
    for unit in unit_set.units:
        if keep_unit_ids is not None and unit.unit_id not in keep_unit_ids:
            continue
        fingerprint = owner_fingerprint(pack_salt, unit.owner_id)
        if unit.kind == KIND_REPO:
            repo_id = unit.owner_id
            repo = repos_by_id.get(repo_id, {})
            secret = passphrases.get(repo_id)
            if secret is None:
                # 只有「口令文件没被读进载荷」才可能走到这里（fail-closed 已在采集期
                # 拦过一次）。宁可 422 也不让 KeyError 变成 500，更不容忍「有仓库无口令」。
                raise SitePackInvalidError(
                    "导出载荷缺少该仓库的口令文件，导出已中止",
                    data={"reason": "passphrase_missing"},
                )
            repo_passphrases[unit.unit_id] = secret
            meta = {
                "display_name": unit.display_name,
                "owner_fingerprint": fingerprint,
                **_inclusion_fields(unit.unit_id, reasons),
                "task_names": [str(task.get("name") or "") for task in tasks_by_repo.get(repo_id, [])],
                "cred_groups": [repo_id] if config_by_repo.get(repo_id) else [],
                "remote": unit.remote,  # 只留远端名，不含 bucket / endpoint
                "requires": list(unit.require_ids()),
                "counts": dict(unit.counts),
            }
            data = {
                "repos": [repo],                       # url 全量只在这里
                "backup_tasks": tasks_by_repo.get(repo_id, []),
                "config": config_by_repo.get(repo_id, []),
                "passfiles": [passfile_by_repo[repo_id]] if repo_id in passfile_by_repo else [],
            }
        elif unit.kind == KIND_GLOBAL:
            meta = {
                "display_name": unit.display_name,
                "owner_fingerprint": fingerprint,
                **_inclusion_fields(unit.unit_id, reasons),
                "task_names": [],
                "cred_groups": [],
                "requires": [],
                "counts": dict(unit.counts),
            }
            data = {
                "config": global_config,
                "rclone_credential_forms": [dict(row) for row in state["forms"]],
                "rclone_conf_b64": (
                    base64.b64encode(state["rclone_conf"]).decode("ascii")
                    if state["rclone_conf"] is not None
                    else None
                ),
            }
        else:  # admin
            meta = {
                "display_name": unit.display_name,
                "owner_fingerprint": fingerprint,
                **_inclusion_fields(unit.unit_id, reasons),
                "task_names": [],
                "cred_groups": [],
                "requires": [],
                "counts": dict(unit.counts),
            }
            data = {"admin_account": state["admin"]}
        unit_blocks[unit.unit_id] = {
            "meta": json.dumps(meta, ensure_ascii=False, sort_keys=True).encode("utf-8"),
            "data": json.dumps(data, ensure_ascii=False, sort_keys=True).encode("utf-8"),
        }
    return unit_blocks, repo_passphrases, unit_set


def build_v3_pack(
    state: Mapping[str, Any],
    password: str,
    *,
    pack_salt: bytes | None = None,
    keep_unit_ids: frozenset[str] | None = None,
    inclusion_reasons: Mapping[str, str] | None = None,
    block_max_bytes: int = SITE_PACK_BLOCK_MAX_BYTES,
) -> dict[str, Any]:
    """用 W2 单元模型 + W1 pack_v3 原语封出 v3 包（纯内存，零 IO）。

    Args:
        state: collect_v3_state 的返回值（含 _passphrases 内部通道）。
        password: 包口令明文（只在 seal_pack 内存中出现）。
        pack_salt: 覆盖 manifest.salt（导出侧先派生单元标识再封包；测试注入）。
        keep_unit_ids: 只封这些单元（None = 全部）；manifest.units 与块严格同集
            （seal_pack 会反向校验「块明文与 manifest 单元清单一致」）。
        inclusion_reasons: unit_id → 「为什么自动加入」的可展示理由（决定 meta 块的
            ``auto_included`` / ``inclusion_reason``）。
        block_max_bytes: 单块明文切分阈值（生产由 export_site_pack 从 settings 传入）。

    Returns:
        外层五键；manifest.salt / kdf.salt 已就位。
    """
    salt = pack_salt or os.urandom(_SALT_BYTES)
    kdf_salt = os.urandom(_SALT_BYTES)  # 与 manifest.salt 分离：前者 KDF 用，后者 unit_id 派生用
    # B3：_split_units 已对同一 state/salt 算过 build_units，直接复用其 unit_set，
    # 不再重复构造 4 键 unit_state + 第二次 build_units（原先每包白算一次）。
    unit_blocks, repo_passphrases, unit_set = _split_units(
        state, salt, keep_unit_ids, inclusion_reasons
    )
    kept_units = [
        unit for unit in unit_set.units
        if keep_unit_ids is None or unit.unit_id in keep_unit_ids
    ]

    manifest: dict[str, Any] = {
        "pack_id": unit_id_for(salt, "pack", state["created_at"]),
        "created_at": state["created_at"],
        "app_version": state["app_version"],
        "schema_version": state["schema_version"],
        "salt": base64.b64encode(salt).decode("ascii"),
        "kdf": {
            "algo": KDF_ALGO, "m_kib": KDF_M_KIB, "t": KDF_T, "p": KDF_P,
            "salt": base64.b64encode(kdf_salt).decode("ascii"),
        },
        "cipher": CIPHER,
        "rclone": {
            "included": state["rclone_conf"] is not None,
            "conf_encrypted": bool(state["conf_encrypted"]),
            "forms": len(state["forms"]),
        },
        "totals": {
            "units": len(kept_units),
            "repos": len(state["repos"]),
            "tasks": len(state["tasks"]),
            "creds": sum(
                1 for row in state["config"]
                if is_sensitive(str(row.get("key") or "")) and row.get("value")
            ),
            "config_keys": len(state["config"]),
            "passfiles": len(state["passfiles"]),
        },
        "units": [
            {
                "unit_id": unit.unit_id,
                "kind": unit.kind,
                "counts": dict(unit.counts),
                "requires": list(unit.require_ids()),
                "blocks": [],  # 由 seal_pack 回填索引
            }
            for unit in kept_units
        ],
        "warnings": list(state["warnings"]),
    }
    return seal_pack(
        manifest,
        unit_blocks,
        repo_passphrases,
        state["rclone_pass"],
        password,
        block_max_bytes=block_max_bytes,
    )


# ---------------------------------------------------------------- 单元选择（R-028-03）


def _selection_owners(units: Iterable[str] | None) -> tuple[str, ...] | None:
    """勾选集合的 **owner 口径**（repo_id / ``global`` / ``admin``）；None = 全选。

    为什么不是 unit_id：unit_id 由 manifest.salt 派生，而 salt 是**导出时**才随机的
    （包还不存在，前端不可能事先知道 unit_id）。导出侧的单元列表来自仓库列表，
    天然以 owner 标识勾选；unit_id 的不可见性约束作用在包 / plan / 报告 / 审计面
    （R-028-02），不作用于「客户端告诉我它要哪些单元」这一步。
    """
    if units is None:
        return None
    return tuple(dict.fromkeys(str(item) for item in units))


def _with_rclone(include_rclone: bool, owners: tuple[str, ...] | None) -> bool:
    """是否真的去采集 rclone 文件面：勾选里没有 global 就没有任何单元能携带 conf。

    不采集的好处：源机 conf 加密而口令不可读时，不该拦住一个**根本不带 conf** 的
    导出（那会把 fail-closed 用在错误的对象上）。
    """
    if not include_rclone:
        return False
    return owners is None or GLOBAL_OWNER_ID in owners


def _selected_unit_ids(unit_set: UnitSet, owners: tuple[str, ...] | None) -> frozenset[str]:
    """owner 口径 → 包内单元标识集合（未知 / 同名歧义一律 422，不静默忽略）。"""
    if owners is None:
        return frozenset(unit_set.unit_ids)
    by_owner: dict[str, list[str]] = {}
    for unit in unit_set.units:
        by_owner.setdefault(unit.owner_id, []).append(unit.unit_id)
    unknown: list[str] = []
    ambiguous: list[str] = []
    chosen: list[str] = []
    for owner in owners:
        matched = by_owner.get(owner) or []
        if not matched:
            unknown.append(owner)
        elif len(matched) > 1:
            ambiguous.append(owner)
        else:
            chosen.append(matched[0])
    if unknown:
        raise ValidationError(
            _UNKNOWN_UNIT_MSG, data={"reason": "unit_not_found", "missing": unknown}
        )
    if ambiguous:
        raise ValidationError(
            "所选单元标识在源机不唯一（存在与固定单元同名的仓库），请改用其他仓库名后重试",
            data={"reason": "unit_ambiguous", "missing": ambiguous},
        )
    return frozenset(chosen)


def _unit_state(state: Mapping[str, Any]) -> dict[str, Any]:
    """W2 ``build_units`` / ``resolve_units`` 期望的载荷形状（四个键，其余忽略）。"""
    return {
        "repos": state["repos"],
        "tasks": state["tasks"],
        "config": state["config"],
        "passfiles": state["passfiles"],
    }


def _unit_display(unit: Unit) -> str:
    """依赖理由里可写的显示名。

    ``build_units`` 在没有 repos.name 时会回退成 repo_id，那是**句柄**，不能进
    「为什么加入」的文案（R-028-02 标识不可见），故此处再兜一层。
    """
    name = str(unit.display_name or "").strip()
    if name and name != unit.owner_id:
        return name
    return "另一个仓库" if unit.kind == KIND_REPO else "该单元"


def _inclusion_reason(reason: str, requirer: Unit) -> str:
    """「为什么自动加入」一句话（只含显示名，不含 unit_id / repo_id / 凭据）。"""
    name = _unit_display(requirer)
    if reason == REQ_G5:
        return f"「{name}」恢复时会覆写本机默认仓库的口令文件，必须连带全局配置，否则包外敏感项解不开"
    if reason == REQ_G3:
        return f"「{name}」的备份任务带镜像目的地，镜像仓库必须一并恢复"
    return f"「{name}」的仓库在 rclone 远端正，需要随包携带全局配置"


def _passfile_present(path: Path) -> bool:
    """口令文件是否可用（存在 + 非空）；与导出侧 fail-closed 同一口径。"""
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


async def describe_unit_graph(app: Any) -> dict[str, Any]:
    """导出侧依赖图的**唯一数据源**（批次 4 `S1-4`；docs 核查报告 §9.6）。

    口径是 **owner 标识**（``repo_id`` / ``global`` / ``admin``），与导出请求
    ``SitePackExportRequest.units`` 完全一致；**绝不返回 ``unit_id``**——它由每次
    导出新生成的随机 salt 派生，包尚未存在时前端不可能预知，返回它只会诱导前端
    自造第二份映射（R-028-02 标识对用户不可见）。

    单一事实源：``edges`` 逐条取自 ``build_units().units[].requires``（G3 镜像 /
    G5 default→global），``advisories`` 取自 ``UnitSet.advisories``，**本函数不重写
    任何 G3/G5 判定**。理由文案复用 ``_inclusion_reason``，与包内 meta 块同一句。
    """
    state = await _load_db_state(app)
    settings = app.state.settings
    # build_units 需要 passfiles 才能算对 counts；这里按真实口令文件补齐，避免把
    # 「是否有口令」判定复制成第二份逻辑。
    present: dict[str, bool] = {}
    passfiles: list[dict[str, str]] = []
    for row in state["repos"]:
        repo_id = str(row.get("id") or "")
        ok = await asyncio.to_thread(_passfile_present, settings.passfile_path(repo_id))
        present[repo_id] = ok
        if ok:
            passfiles.append({"repo_id": repo_id})
    state["passfiles"] = passfiles

    # 固定盐只用于生成内部 unit_id（不返回前端）；owner 级输出与盐无关。
    unit_set = build_units(state, b"\x00" * _SALT_BYTES)
    by_id = unit_set.by_id

    units: list[dict[str, Any]] = []
    for unit in unit_set.units:
        missing = unit.kind == KIND_REPO and not present.get(unit.owner_id, False)
        units.append(
            {
                "owner": unit.owner_id,
                "kind": unit.kind,
                "display_name": unit.display_name,
                "counts": dict(unit.counts),
                "disabled_reason": "PASSFILE_MISSING" if missing else None,
            }
        )

    edges: list[dict[str, str]] = []
    for unit in unit_set.units:
        for req in unit.requires:
            target = by_id.get(req.unit_id)
            if target is None:
                continue
            edges.append(
                {
                    "from": unit.owner_id,
                    "to": target.owner_id,
                    "reason_code": req.reason,
                    "reason_text": _inclusion_reason(req.reason, unit),
                }
            )

    advisories = [
        {
            "owner": advisory.owner_id,
            "code": advisory.code,
            "detail": advisory.detail,
            "hint": advisory.hint,
        }
        for advisory in unit_set.advisories
    ]
    return {"units": units, "edges": edges, "advisories": advisories}


def _close_selection(
    unit_set: UnitSet,
    selected: frozenset[str],
    *,
    include_rclone: bool,
) -> tuple[frozenset[str], dict[str, str]]:
    """对选中集合做**依赖闭包**（R-028-02 / R-028-14）：必需依赖自动加入并记理由。

    判据与 W2 ``resolve_units`` 完全一致（G3 镜像仓 → 镜像单元、G5 ``repo:default``
    → global、G4 rclone 远端 → 需要 conf 随包即 global），区别只在「缺依赖」的处理：
    导出侧**自动加入并明示**，不把「用户没勾依赖」当错误（那会让「搬 default 一个
    仓库」这种常规操作无法导出）。

    Args:
        unit_set: 源机完整单元目录（``build_units`` 结果，含 G3/G5 静态 requires 边）。
        selected: 用户显式勾选的 unit_id 集合。
        include_rclone: 是否随包携带 rclone 文件面（False 时不判 G4：用户已显式声明
            不带 conf，此时缺 global 不构成依赖缺口）。

    Returns:
        (闭包后的 unit_id 集合, {自动加入的 unit_id: 可展示理由})。
        显式勾选的单元不出现在理由表里（它们不是「自动加入」）。
    """
    by_id = unit_set.by_id
    closed: set[str] = set(selected)
    reasons: dict[str, str] = {}
    frontier: list[str] = list(selected)
    while frontier:
        unit = by_id[frontier.pop()]
        for req in unit.requires:
            if req.unit_id in closed or req.unit_id not in by_id:
                # 依赖目标不在包内属结构性断链，由 _mirror_target_gaps 判 422
                continue
            reasons[req.unit_id] = _inclusion_reason(req.reason, unit)
            closed.add(req.unit_id)
            frontier.append(req.unit_id)

    if include_rclone:
        global_unit = next((unit for unit in unit_set.units if unit.kind == KIND_GLOBAL), None)
        if global_unit is not None and global_unit.unit_id not in closed:
            requiring = [by_id[uid] for uid in sorted(closed) if by_id[uid].remote]
            if requiring:
                reasons[global_unit.unit_id] = _inclusion_reason(G4_REASON, requiring[0])
                closed.add(global_unit.unit_id)
    return frozenset(closed), reasons


def _mirror_target_warnings(
    unit_set: UnitSet, repo_owner_ids: frozenset[str]
) -> list[str]:
    """「任务引用了源机上不存在的镜像仓库」→ **非阻断**提示（D8 / P1-10）。

    **单一事实源（P1-10）**：判定只发生在 W2 ``build_units``——G3 镜像仓缺包不再
    静默丢边，而是摊成 ``UnitSet.advisories`` 的可判定缺口对象。本函数只按本次选择集
    过滤并取可展示文案，不再自己解析 ``mirror_repo_ids`` 写第二份判定。

    已与 owner 对齐口径：这是源机的历史脏数据（``mirror_repo_ids`` 无外键、运行期本来
    就容忍），它不构成「导出后用不了」，所以**不 422 拦整站导出**，只写进
    ``manifest.warnings``。文案只含显示名，不写 repo_id / 任务 id（R-028-02、S3）。
    """
    return [
        advisory.detail
        for advisory in unit_set.advisories
        if advisory.owner_id in repo_owner_ids
    ]


def _filter_state_to_selection(
    state: Mapping[str, Any], unit_set: UnitSet, keep_unit_ids: frozenset[str]
) -> dict[str, Any]:
    """把载荷裁到选中单元（未选单元的数据连内存副本都不留，硬约束 3 的延伸）。

    只保留：选中仓库的 repos / 任务 / 口令证据 / 凭据键；global 被选中时保留非凭据
    配置键 + 表单 + conf(+pass)；admin 被选中时保留管理员行。
    """
    kinds = {unit.unit_id: unit.kind for unit in unit_set.units}
    owners = {unit.unit_id: unit.owner_id for unit in unit_set.units}
    repo_ids = {owners[uid] for uid in keep_unit_ids if kinds[uid] == KIND_REPO}
    keep_global = any(kinds.get(uid) == KIND_GLOBAL for uid in keep_unit_ids)
    keep_admin = any(kinds.get(uid) == KIND_ADMIN for uid in keep_unit_ids)
    config: list[dict[str, Any]] = []
    for row in state["config"]:
        key = str(row.get("key") or "")
        if key.startswith(SENSITIVE_PREFIXES):
            if owner_of(key) in repo_ids:
                config.append(dict(row))
        elif keep_global:
            config.append(dict(row))
    filtered = dict(state)
    filtered.update(
        {
            "repos": [dict(row) for row in state["repos"] if str(row["id"]) in repo_ids],
            "tasks": [dict(row) for row in state["tasks"] if str(row.get("repo_id") or "") in repo_ids],
            "passfiles": [
                dict(row) for row in state["passfiles"] if str(row.get("repo_id") or "") in repo_ids
            ],
            "config": config,
            "admin": dict(state["admin"]) if (keep_admin and state["admin"]) else None,
            "forms": [dict(row) for row in state["forms"]] if keep_global else [],
            "rclone_conf": state["rclone_conf"] if keep_global else None,
            "rclone_pass": state["rclone_pass"] if keep_global else None,
            "conf_encrypted": bool(state["conf_encrypted"]) if keep_global else False,
            _PASSPHRASES_KEY: {
                repo_id: secret
                for repo_id, secret in state[_PASSPHRASES_KEY].items()
                if repo_id in repo_ids
            },
        }
    )
    return filtered


# ---------------------------------------------------------------- 导出总入口


def _serialize_v3_pack(pack: dict[str, Any]) -> tuple[bytes, str]:
    """确定性序列化 + sha256（C4：与封包同批 offload，不在循环里再算一遍）。

    ``canonical_json`` 是「所有哈希与暂存落盘字节的唯一口径」（pack_v3.py:98）；
    下载响应必须复用这里产出的 ``raw``，而不是另做一次带缩进的 ``json.dumps``。
    """
    raw = canonical_json(pack)
    return raw, hashlib.sha256(raw).hexdigest()


async def export_site_pack(
    app: Any,
    password: str,
    *,
    units: Iterable[str] | None = None,
    include_rclone: bool = True,
) -> ExportReport:
    """导出 v3 全站包（R-028-01/03），含四条 fail-closed + 单元级选择 + 依赖自动闭包。

    单元级选择的落地口径（P0-4 + R-028-02/14）：

    1. 勾选按 **owner 口径**传入（repo_id / "global" / "admin"），None = 全选
       （整站接管预设走同一条代码路径）；
    2. 选中集合先做**依赖闭包**（复用 W2 的 require 边：G3 镜像仓 / G5
       ``repo:default`` → global / G4 rclone 远端需要 conf 随包），必需依赖
       **自动加入**导出集合，被加入的单元在 meta 块带 ``auto_included: true`` 与一句
       可展示的加入理由（只含显示名，不含 unit_id / repo_id 句柄）；
    3. 只有三类 422：未知 / 歧义的选择标识、真正取不到数据的结构性断链（任务属于源机上
       不存在的仓库）、显式空集合。**「用户没勾依赖」不是 422**；**「任务引用了源机上
       不存在的镜像仓库」也不再 422**（D8：源机历史脏数据 → ``manifest.warnings``
       里明示，不拦整站导出）。

    fail-closed 只查**闭包内**仓库的口令文件（未勾选的仓库缺文件不该拦住导出）；
    只有闭包含 global 时才去采 rclone 文件面（否则 conf 口令不可读会拦住一个本来
    不带 conf 的导出）。

    Args:
        app: FastAPI 实例。
        password: 包口令（>=10 位）。
        units: 勾选单元的 owner 标识（repo_id / "global" / "admin"）；None = 全选。
            显式空列表 422。
        include_rclone: 是否随包携带 rclone.conf / 凭据表单。

    Returns:
        ExportReport（含短码；审计复用同一短码）。

    Raises:
        ValidationError: 口令过短 / 空选择 / 未知或歧义单元 / 包超限。
        SitePassfileIncompleteError: 闭包内的在用仓库缺口令文件，或闭包含 global 且
            conf 加密态下口令不可读。
        SitePackInvalidError: 结构性断链（G1：任务属于源机上不存在的仓库）。
    """
    # fail-closed ① 口令长度
    if len(password) < _PASSWORD_MIN_LENGTH:
        raise ValidationError(
            f"包口令至少 {_PASSWORD_MIN_LENGTH} 位（它保护全部凭据）",
            data={"field": "password"},
        )
    # fail-closed ② 空选择（None = 全选；显式空集合才拒绝）
    owners = _selection_owners(units)
    if owners is not None and not owners:
        raise ValidationError(_EMPTY_SELECTION_MSG, data={"reason": "empty_selection"})

    # 未知标识先判掉：否则会走到口令文件 fail-closed 里，被误报成「缺口令文件」
    if owners is not None:
        known_repos = set(await RestoreRepo(app.state.db).repo_ids())
        unknown = [
            owner
            for owner in owners
            if owner not in _FIXED_OWNER_IDS and owner not in known_repos
        ]
        if unknown:
            raise ValidationError(
                _UNKNOWN_UNIT_MSG, data={"reason": "unit_not_found", "missing": unknown}
            )

    # ① 一份 DB 一致快照（文件面要等闭包结果出来才读）
    state = await _load_db_state(app)
    salt = os.urandom(_SALT_BYTES)
    unit_set = build_units(_unit_state(state), salt)
    if unit_set.gaps:
        raise SitePackInvalidError(
            "导出载荷存在结构性断链（任务引用了包内不存在的仓库）",
            data={"reason": "structural_gap", "missing": [gap.as_dict() for gap in unit_set.gaps]},
        )
    # ② owner 口径 → 包内 unit_id（未知 / 同名歧义 422）
    selected = _selected_unit_ids(unit_set, owners)
    # ③ 依赖闭包：必需依赖自动加入并记「为什么加入」（不静默）
    closed, reasons = _close_selection(unit_set, selected, include_rclone=include_rclone)
    closed_owners = tuple(sorted(unit_set.by_id[uid].owner_id for uid in closed))
    repo_owners = frozenset(
        unit_set.by_id[uid].owner_id
        for uid in closed
        if unit_set.by_id[uid].kind == KIND_REPO
    )
    mirror_warnings = _mirror_target_warnings(unit_set, repo_owners)
    if mirror_warnings:
        # D8：源机历史脏数据不拦导出，只进 manifest.warnings（非阻断提示）
        state["warnings"].extend(mirror_warnings)

    # ④ 文件面：只读闭包内仓库的口令文件；闭包含 global 才采 conf
    await _attach_passfiles(state, app.state.settings, tuple(sorted(repo_owners)))
    await _attach_rclone(
        state,
        app.state.settings,
        include=_with_rclone(include_rclone, closed_owners),
    )

    # ⑤ 防御性复核：闭包之后仍有缺口，只可能是上面的结构性断链（绝不静默放行）
    closure = resolve_units(
        _unit_state(state),
        sorted(closed),
        pack_salt=salt,
        remote_reachable=(lambda _remote: False) if include_rclone else None,
    )
    if not closure.ok:
        raise SitePackInvalidError(
            "所选单元存在结构性断链，导出已中止（未生成任何包）",
            data=closure.missing_payload(),
        )

    filtered = _filter_state_to_selection(state, unit_set, closed)
    # C4：Argon2id + AES-GCM 封包是 CPU 密集，W8 接线后由路由直接 await 本函数，
    # 故在这里 offload（不在事件循环线程里跑 KDF）。
    pack = await asyncio.to_thread(
        build_v3_pack,
        filtered,
        password,
        pack_salt=salt,
        keep_unit_ids=closed,
        inclusion_reasons=reasons,
        block_max_bytes=int(app.state.settings.site_pack_block_max_bytes),
    )
    # C4/L2：canonical_json + sha256 同批卸载，产出的 raw 直接作为下载字节复用
    # （旧实现路由又 json.dumps(indent=1) 全量序列化一次，既重复劳动、又让下载
    #  文件与 pack_sha256 / 暂存字节不是同一份东西）。
    raw, pack_sha = await asyncio.to_thread(_serialize_v3_pack, pack)
    # fail-closed ④ 单包上限（与上传侧同口径：走 settings，常量只作默认值）
    limit = int(app.state.settings.site_pack_max_bytes or SITE_PACK_MAX_BYTES)
    if len(raw) > limit:
        raise ValidationError(
            _PACK_TOO_LARGE.format(limit=limit),
            data={"reason": "pack_too_large", "limit_bytes": limit},
        )

    short = manifest_sha256(pack["manifest"])[:_SHORT_LEN]
    unit_ids = tuple(unit["unit_id"] for unit in pack["manifest"]["units"])
    unit_names = tuple(unit["kind"] for unit in pack["manifest"]["units"])
    return ExportReport(
        pack=pack,
        manifest_short=short,
        manifest_sha256=manifest_sha256(pack["manifest"]),
        pack_sha256=pack_sha,
        units=unit_ids,
        unit_names=unit_names,
        block_count=len(pack["blocks"]),
        raw=raw,
    )


# ---------------------------------------------------------------- 备份落盘（ADR 0005）


_BACKUP_NAME_RE = re.compile(r"^restic-web-site-v3-[0-9a-f]{12}\.json$")
# Q2-B：回执 sidecar（与备份包同目录，刷新后仍在；只记文件名/短码/计数，零凭据零路径）
BACKUP_RECEIPT_FILENAME = "receipt.json"


def _is_backup_artifact(name: str) -> bool:
    """仅认本模块生成的备份文件与写盘临时文件，避免误删目录里的其他文件。"""
    if _BACKUP_NAME_RE.fullmatch(name):
        return True
    return name.startswith('.') and name.endswith('.tmp') and bool(
        _BACKUP_NAME_RE.fullmatch(name[1:-4])
    )


def backup_filename(manifest_short: str) -> str:
    """服务端备份文件名：与 E69 附件下载文件名同口径（清单短码 12 位）。"""
    return f"restic-web-site-v3-{manifest_short}.json"


def write_backup(settings: Any, report: ExportReport, out: Path | None = None) -> str:
    """把 report.raw 原子写到备份目录，并清掉上一份（只留最新一份）。

    S1：目录路径由路由解析后传入（config 键优先，回退 settings），本函数不拼路径字面量。
    旧文件是生成物而非用户数据（ADR 0005 Q3），清理不新增审计动作。
    Q2-B：同步写一份 receipt.json（sidecar），供 E87 刷新后恢复下载按钮。
    """
    target = out if out is not None else settings.site_backup_output_path
    target.mkdir(parents=True, exist_ok=True)
    name = backup_filename(report.manifest_short)
    tmp = target / f".{name}.tmp"
    tmp.write_bytes(report.raw)
    tmp.replace(target / name)
    for path in target.iterdir():
        if path.is_file() and path.name != name and _is_backup_artifact(path.name):
            path.unlink()
    # 回执只记计数与短码：S3 零口令、零包体、零目录路径
    receipt = {
        "backup_filename": name,
        "manifest_short": report.manifest_short,
        "units": len(report.units),
        "blocks": report.block_count,
    }
    receipt_tmp = target / f".{BACKUP_RECEIPT_FILENAME}.tmp"
    receipt_tmp.write_text(json.dumps(receipt, ensure_ascii=False), encoding="utf-8")
    receipt_tmp.replace(target / BACKUP_RECEIPT_FILENAME)
    return name


def read_backup(settings: Any, name: str, out: Path | None = None) -> bytes | None:
    """按服务端生成的基线文件名读备份；拒绝一切非该形态的名字（含路径穿越）。"""
    if not _BACKUP_NAME_RE.fullmatch(name):
        return None
    target = out if out is not None else settings.site_backup_output_path
    try:
        return (target / name).read_bytes()
    except FileNotFoundError:
        return None


def read_last_receipt(settings: Any, out: Path | None = None) -> dict[str, Any] | None:
    """读 Q2-B 回执 sidecar；未备份过或文件损坏时返回 None（不凭空造下载按钮）。"""
    target = out if out is not None else settings.site_backup_output_path
    try:
        data = json.loads((target / BACKUP_RECEIPT_FILENAME).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, OSError):
        return None
    # 兼容旧版落盘的 "name" key（v1.34 前）：字段名改 backup_filename 后仍能恢复下载按钮。
    if not isinstance(data, dict):
        return None
    filename = data.get("backup_filename", data.get("name", ""))
    if not _BACKUP_NAME_RE.fullmatch(str(filename)):
        return None
    data["backup_filename"] = filename
    data.pop("name", None)  # 旧 key 必须去掉：SiteBackupReceipt 是 extra_forbidden，残留会 500
    # 字段齐全且类型正确才算有效回执；缺字段/错类型一律回 None，
    # 避免路由 SiteBackupReceipt(**receipt) 抛 500（Q2-B 健壮性）。
    if not isinstance(data.get("manifest_short"), str):
        return None
    for key in ("units", "blocks"):
        value = data.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            return None
    # 多余 key 必须剔除：SiteBackupReceipt 是 extra_forbidden，未知键残留会 500。
    allowed = {"backup_filename", "manifest_short", "units", "blocks"}
    return {key: value for key, value in data.items() if key in allowed}


def move_backup_artifacts(src: Path, dst: Path) -> int:
    """把旧备份目录里的生成物（备份包 + 临时文件 + 回执）迁到新目录。

    仅认 :func:`_is_backup_artifact` 与回执文件名；目录里的其他文件一律不动，
    目标目录里同名文件先删再移动（移动而非复制，旧目录只剩无关文件）。
    迁移后目标目录严格只留一份包：刚迁来的包是当前备份，目标目录里其他指纹
    的旧包是残留生成物，直接清掉（沿用 Q3「只留最新一份」口径）。
    供 E07 保存 ``site.backup_output_dir`` 后热生效调用（best-effort，失败不推翻配置保存）。
    S1：新旧路径均由调用方经写侧白名单 / settings 派生，本函数不拼路径字面量。
    """
    if src.resolve() == dst.resolve() or not src.is_dir():
        return 0
    dst.mkdir(parents=True, exist_ok=True)
    moved = 0
    moved_packs: list[str] = []
    for path in list(src.iterdir()):
        if not (path.is_file() and (_is_backup_artifact(path.name) or path.name == BACKUP_RECEIPT_FILENAME)):
            continue
        target = dst / path.name
        if target.exists():
            target.unlink()
        # shutil.move 兼容跨挂载点（host 模式可切到另一块盘），同盘走 rename。
        shutil.move(str(path), str(target))
        moved += 1
        if _BACKUP_NAME_RE.fullmatch(path.name):
            moved_packs.append(path.name)
    # 目标目录里非「刚迁来的当前备份」的旧包一律清掉，保证任何时刻只留一份。
    if moved_packs:
        survivor = moved_packs[-1]
        for path in dst.iterdir():
            if (path.is_file() and _BACKUP_NAME_RE.fullmatch(path.name)
                    and path.name != survivor):
                path.unlink()
    return moved


# ---------------------------------------------------------------- 上传暂存


def stage_upload(settings: Any, pack: Mapping[str, Any]) -> restore_fs.StageInfo:
    """上传暂存（R-028-04）：写系统临时目录、不进 /data、顺带清过期项。

    调用方把 canonical_json(pack) 的字节交给本函数，使 sha256(暂存文件字节) ==
    pack_sha256(pack)，apply 第①道复核才能对齐。

    单包上限在**上传侧**也校验一次（P1-7）：只在导出侧拦会把「别人给的超大包」
    直接写进系统临时目录——`site_pack_max_bytes` 曾是零引用的死字段。
    """
    raw = canonical_json(pack)
    limit = int(settings.site_pack_max_bytes or SITE_PACK_MAX_BYTES)
    if len(raw) > limit:
        raise ValidationError(
            _PACK_TOO_LARGE.format(limit=limit),
            data={"reason": "pack_too_large", "limit_bytes": limit},
        )
    removed = restore_fs.purge_expired_staged(settings)
    if removed:
        # 只记数量，不记任何路径 / 口令 / 包原文（S3）
        pass
    return restore_fs.stage_pack(
        settings,
        raw,
        ttl_seconds=int(settings.site_pack_stage_ttl_seconds or SITE_PACK_STAGE_TTL_SECONDS),
    )
