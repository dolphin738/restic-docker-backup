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
  口令长度校验。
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
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.constants import (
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
    canonical_json,
    manifest_sha256,
    seal_pack,
    unit_id_for,
)
from app.services.rclone import conf_encrypted, resolve_conf_path
from app.services.rclone_crypto import resolve_pass_path
from app.utils.restore_units import (
    KIND_GLOBAL,
    KIND_REPO,
    build_units,
)
from app.utils.time import utc_iso

__all__ = [
    "ExportReport",
    "build_v3_pack",
    "collect_v3_state",
    "export_site_pack",
    "stage_upload",
]

# KDF 生产参数（§10.9.2 D3 / §10.9.3）：Argon2id m=64MiB / t=3 / p=1，salt 16B。
_KDF_M_KIB = 65536
_KDF_T = 3
_KDF_P = 1
_PASSWORD_MIN_LENGTH = 10  # 与 pack_crypto.PASSWORD_MIN_LENGTH 同口径（保护全部凭据）
_SALT_BYTES = 16
_SHORT_LEN = 12

# fail-closed 文案（R-028-03 验收：四种拒绝各有一致文案与下一步动作）
_EMPTY_SELECTION_MSG = "没有勾选任何恢复单元，请至少勾选一个单元或使用「全选所有单元」预设"
_PASSFILE_MISSING_HINT = "请在该仓库补齐密码文件后重新导出（缺口令文件的仓库导入后不可读）"
_CONF_PASS_UNREADABLE = "源机 rclone.conf 已加密但配置口令不可读，导出的包在新机不可用；请先恢复 rclone.pass"
_CONF_UNREADABLE = "rclone.conf 不可读，请检查挂载与权限"
_PACK_TOO_LARGE = "备份包超过单包上限（{limit} 字节），请减少单元后重新导出"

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
    """读在用仓库口令文件：原始字节只进 envelope，载荷里只留 {repo_id, sha256, mtime_ns}。"""
    passphrases: dict[str, bytes] = {}
    evidence: list[dict[str, Any]] = []
    for repo_id in repo_ids:
        path = settings.passfile_path(repo_id)
        raw = path.read_bytes()
        passphrases[repo_id] = raw
        evidence.append(
            {
                "repo_id": repo_id,
                "sha256": hashlib.sha256(raw).hexdigest(),
                "mtime_ns": path.stat().st_mtime_ns,
            }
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


async def collect_v3_state(app: Any, *, include_rclone: bool = True) -> dict[str, Any]:
    """导出用状态（DB 一致快照 + 文件面），按单元分桶前的原始载荷（纯内存）。

    Args:
        app: FastAPI 实例（app.state.settings / db / config_repo）。
        include_rclone: 是否把 rclone.conf 与凭据表单打进包。

    Returns:
        含 repos / tasks / config / passfiles_evidence / admin / forms / rclone 字节 /
        conf_encrypted / schema_version / app_version / created_at / warnings 的字典。
        **仓库口令原始字节不在返回字典里**（单独由 export_site_pack 传给信封）。

    Raises:
        SitePassfileIncompleteError: 在用仓库缺口令文件，或 conf 加密但口令不可读。
        ValidationError: conf 存在但不可读。
    """
    settings = app.state.settings
    # 1) DB 一致快照（事务内；config 值须经 ConfigRepo 解密成明文再跨机搬运）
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

    # 2) 在用仓库口令文件 fail-closed（缺一个就拒绝，指名仓库）
    repo_ids = tuple(str(row["id"]) for row in dump["repos"])
    missing = await asyncio.to_thread(_missing_passfiles, settings, repo_ids)
    if missing:
        raise SitePassfileIncompleteError(repo_ids=tuple(missing))
    passphrases, evidence = await asyncio.to_thread(_read_passfiles, settings, repo_ids)

    # 3) 任务剔除运行期列（id / tag / repo_id / created_at 保留）
    tasks = [
        {key: value for key, value in row.items() if key not in _TASK_DROP}
        for row in dump["tasks"]
    ]

    # 4) rclone 文件面（口令字节只在信封）
    conf_bytes, rclone_pass, encrypted, rclone_warnings = await _collect_rclone_files(
        settings, include=include_rclone
    )
    warnings.extend(rclone_warnings)

    return {
        "schema_version": int(dump["schema_version"]),
        "app_version": await asyncio.to_thread(_app_version),
        "created_at": utc_iso(),
        "repos": [dict(row) for row in dump["repos"]],
        "tasks": tasks,
        "config": config,
        "passfiles": evidence,
        "admin": dict(dump["admin"]) if dump["admin"] is not None else None,
        "forms": [dict(row) for row in dump["forms"]],
        "rclone_conf": conf_bytes,
        "rclone_pass": rclone_pass,
        "conf_encrypted": encrypted,
        "warnings": warnings,
        "_passphrases": passphrases,  # 内部通道：只进 envelope，绝不写进任何块
    }


# ---------------------------------------------------------------- 分桶 / 封包


def _split_units(state: Mapping[str, Any], pack_salt: bytes) -> tuple[dict[str, dict[str, bytes]], dict[str, bytes]]:
    """按恢复单元把载荷切成 meta / data 两块明文（硬约束 1 的落点）。

    meta 块：显示名、任务名清单、凭据组名、依赖边、计数（**不含 url 全量、不含任何值**）。
    data 块：repos 行（含 url 全量）、backup_tasks、config 键值、admin、forms、口令文件
    证据、rclone.conf 字节（base64）——仓库口令原始字节不在这里。

    Returns:
        (unit_blocks, repo_passphrases_by_unit_id)。
    """
    # 构造 W2 build_units 期望的 state 形状（repos / tasks / config / passfiles）
    unit_state = {
        "repos": state["repos"],
        "tasks": state["tasks"],
        "config": state["config"],
        "passfiles": state["passfiles"],
    }
    unit_set = build_units(unit_state, pack_salt)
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
    passphrases = state["_passphrases"]
    for unit in unit_set.units:
        if unit.kind == KIND_REPO:
            repo_id = unit.owner_id
            repo = repos_by_id.get(repo_id, {})
            repo_passphrases[unit.unit_id] = passphrases[repo_id]
            meta = {
                "display_name": unit.display_name,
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
    return unit_blocks, repo_passphrases


def build_v3_pack(state: Mapping[str, Any], password: str, *, pack_salt: bytes | None = None) -> dict[str, Any]:
    """用 W2 单元模型 + W1 pack_v3 原语封出 v3 包（纯内存，零 IO）。

    Args:
        state: collect_v3_state 的返回值（含 _passphrases 内部通道）。
        password: 包口令明文（只在 seal_pack 内存中出现）。
        pack_salt: 覆盖 manifest.salt（测试注入；生产随机 16B）。

    Returns:
        外层五键；manifest.salt / kdf.salt 已就位。
    """
    salt = pack_salt or os.urandom(_SALT_BYTES)
    kdf_salt = os.urandom(_SALT_BYTES)  # 与 manifest.salt 分离：前者 KDF 用，后者 unit_id 派生用
    unit_blocks, repo_passphrases = _split_units(state, salt)
    unit_state = {
        "repos": state["repos"], "tasks": state["tasks"],
        "config": state["config"], "passfiles": state["passfiles"],
    }
    unit_set = build_units(unit_state, salt)

    manifest: dict[str, Any] = {
        "pack_id": unit_id_for(salt, "pack", state["created_at"]),
        "created_at": state["created_at"],
        "app_version": state["app_version"],
        "schema_version": state["schema_version"],
        "salt": base64.b64encode(salt).decode("ascii"),
        "kdf": {
            "algo": KDF_ALGO, "m_kib": _KDF_M_KIB, "t": _KDF_T, "p": _KDF_P,
            "salt": base64.b64encode(kdf_salt).decode("ascii"),
        },
        "cipher": CIPHER,
        "rclone": {
            "included": state["rclone_conf"] is not None,
            "conf_encrypted": bool(state["conf_encrypted"]),
            "forms": len(state["forms"]),
        },
        "totals": {
            "units": len(unit_set.units),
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
            for unit in unit_set.units
        ],
        "warnings": list(state["warnings"]),
    }
    return seal_pack(
        manifest,
        unit_blocks,
        repo_passphrases,
        state["rclone_pass"],
        password,
    )


# ---------------------------------------------------------------- 导出总入口


async def export_site_pack(
    app: Any,
    password: str,
    *,
    units: Iterable[str] | None = None,
    include_rclone: bool = True,
) -> ExportReport:
    """导出 v3 全站包（R-028-01/03），含四条 fail-closed。

    Args:
        app: FastAPI 实例。
        password: 包口令（>=10 位）。
        units: 选中单元标识；None = 默认全选（整站接管预设走同一条路径）。
        include_rclone: 是否随包携带 rclone.conf / 凭据表单。

    Returns:
        ExportReport（含短码；审计复用同一短码）。

    Raises:
        ValidationError: 口令过短 / 空选择 / 包超限。
        SitePassfileIncompleteError: 在用仓库缺口令文件或 conf 加密口令不可读。
        SitePackInvalidError: 载荷结构性断链。
    """
    # fail-closed ① 口令长度
    if len(password) < _PASSWORD_MIN_LENGTH:
        raise ValidationError(
            f"包口令至少 {_PASSWORD_MIN_LENGTH} 位（它保护全部凭据）",
            data={"field": "password"},
        )
    # fail-closed ② 空选择（None = 全选；显式空集合才拒绝）
    if units is not None and not list(units):
        raise ValidationError(_EMPTY_SELECTION_MSG, data={"reason": "empty_selection"})

    state = await collect_v3_state(app, include_rclone=include_rclone)
    # C4：Argon2id + AES-GCM 封包是 CPU 密集，W8 接线后由路由直接 await 本函数，
    # 故在这里 offload（不在事件循环线程里跑 KDF）。
    pack = await asyncio.to_thread(build_v3_pack, state, password)
    raw = canonical_json(pack)
    # fail-closed ④ 单包上限（常量默认值，不裸写在业务逻辑里）
    limit = int(SITE_PACK_MAX_BYTES)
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
        pack_sha256=hashlib.sha256(raw).hexdigest(),
        units=unit_ids,
        unit_names=unit_names,
        block_count=len(pack["blocks"]),
    )


# ---------------------------------------------------------------- 上传暂存


def stage_upload(settings: Any, pack: Mapping[str, Any]) -> restore_fs.StageInfo:
    """上传暂存（R-028-04）：写系统临时目录、不进 /data、顺带清过期项。

    调用方把 canonical_json(pack) 的字节交给本函数，使 sha256(暂存文件字节) ==
    pack_sha256(pack)，apply 第①道复核才能对齐。返回 expires_at + ttl_seconds。
    """
    removed = restore_fs.purge_expired_staged(settings)
    if removed:
        # 只记数量，不记任何路径 / 口令 / 包原文（S3）
        pass
    return restore_fs.stage_pack(
        settings,
        canonical_json(pack),
        ttl_seconds=int(settings.site_pack_stage_ttl_seconds or SITE_PACK_STAGE_TTL_SECONDS),
    )
