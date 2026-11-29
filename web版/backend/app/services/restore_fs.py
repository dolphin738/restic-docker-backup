"""全站恢复 v2 的文件系统层（W4，S1 路径派生唯一出口 / 只做 IO，不碰 DB）。

本模块只服务 v2（恢复单元 + 包格式 3）。W11 起旧 A 级全站面已物理删除，
本模块独立存活，不与任何旧实现互相改写。

两条落点的分野判据（§10.9.5 / ADR 0004 决策 4）：**要跨重启存活的敏感物才落 /data**。

- 暂存包（上传后到 apply 完成前）→ staging_root(settings) = 系统临时目录下的专用子目录
  （0700/0600）。不需要跨重启存活，进程重启即整体清空；落 /data 会被宿主机对 /data 的
  备份二次带走，等于多一份「整站钥匙」副本。
- 恢复点（回滚的唯一依据）→ restore_root(settings) = <data_dir>/site-restore/（0700/0600）。
  必须跨重启存活。

能力（ADR 0004 Consequences）：路径单点 / 原子写 / 暂存生命周期（上传顺带清过期、
apply 结束立即删、启动清空、访问懒清扫）/ 恢复点目录与 state.json / db.json /
旧文件字节 / 保留 N 代淘汰 / 启动期未收敛点清单（供 W6 接 DB 比对判定）。

纪律：
- S1：路径字面量只在 settings.py/constants.py；本模块所有路径由 settings 派生或
  tempfile.gettempdir() 派生，不硬编码容器内绝对路径。
- S3：日志/返回值只含 pack_id / 计数 / 短码，绝不打印口令、凭据值或包原文。
- 阻塞 IO 由调用方 asyncio.to_thread 卸载（本模块保持同步纯函数，便于测试）；
  同目录 mkstemp + os.replace 保证原子写，跨文件系统不炸 EXDEV。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from app.constants import (
    EVICT_REASON_AGE,
    EVICT_REASON_KEEP_COUNT,
    EVICT_REASON_MARKED,
)
from app.services import site_restore_key as point_key
from app.utils.time import now_utc, utc_iso
from app.utils.ulid import new_ulid

logger = logging.getLogger(__name__)

__all__ = [
    "PHASE_COMMITTED",
    "PHASE_INTERRUPTED",
    "PHASE_MANUAL",
    "PHASE_PENDING",
    "PointEviction",
    "StageInfo",
    "atomic_write_bytes",
    "atomic_write_json",
    "clear_all_staging",
    "clear_staged",
    "create_restore_point",
    "evict_restore_points",
    "list_restore_points",
    "mark_restore_point",
    "pending_restore_points",
    "points_root",
    "purge_expired_staged",
    "read_restore_point",
    "read_staged",
    "restore_root",
    "set_evict_request",
    "stage_pack",
    "staged_pack_ids",
    "staging_root",
]

# 系统临时目录下的专用子目录名（不含任何容器内路径字面量）
_STAGING_DIRNAME = "restic-web-site-restore"
_RESTORE_DIRNAME = "site-restore"
_POINTS_DIRNAME = "points"
_STATE_FILENAME = "state.json"
_DB_FILENAME = "db.json"
_FILE_MANIFEST_FILENAME = "file_manifest.json"
_FILES_DIRNAME = "files"

# 恢复点 state.json 的 phase（§10.9.7 崩溃收敛三判定 + 常规态）
PHASE_PENDING = "pending"          # apply 开始前写入，尚未提交
PHASE_COMMITTED = "committed"      # 全部单元成功，恢复点可回滚
PHASE_INTERRUPTED = "interrupted"  # 未提交，已自动收敛到操作前
PHASE_MANUAL = "manual"            # 现场与两份快照都不等，需人工处置（不自动执行）

_DIR_MODE = 0o700
_FILE_MODE = 0o600


# ---------------------------------------------------------------- 路径单点（S1）


def staging_root(settings: Any) -> Path:
    """暂存包根目录：系统临时目录 / restic-web-site-restore（**不落 /data**）。"""
    return Path(tempfile.gettempdir()) / _STAGING_DIRNAME


def restore_root(settings: Any) -> Path:
    """恢复点根目录：<data_dir>/site-restore（跨重启存活，S1 唯一派生出口）。"""
    return Path(settings.data_dir) / _RESTORE_DIRNAME


def points_root(settings: Any) -> Path:
    """恢复点代目录：<restore_root>/points（每代一个 <ts>-<rand6> 子目录）。"""
    return restore_root(settings) / _POINTS_DIRNAME


def _ensure_dir(path: Path) -> None:
    """建目录并置 0700；已存在则不改权限（不破坏运维既有设置）。"""
    if path.is_dir():
        return
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, _DIR_MODE)


# ---------------------------------------------------------------- 原子写


def atomic_write_bytes(path: Path, data: bytes, *, mode: int = _FILE_MODE) -> None:
    """同目录 mkstemp → 写 → fsync → chmod → os.replace：不会出现半截文件，跨文件系统不炸。

    原子写骨架同 services/rclone_crypto.py 的口令落盘；文件权限默认 0600。
    fsync 与 site_restore_key.py:69-72 的密钥落盘同构：原子写只保证「要么是旧文件要么是新文件」，
    但不保证新内容已落盘——断电时数据可能仍在页缓存。fsync 临时文件后再 replace，
    确保写入内容本身已落盘（不含父目录项的持久性；Windows 不支持目录 fsync）（P3 / 审查报告 §4）。
    """
    _ensure_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}-", suffix=".tmp", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """规范化 JSON（键排序/无空白/UTF-8）原子落盘。"""
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    atomic_write_bytes(path, raw)


# ---------------------------------------------------------------- 暂存包生命周期


@dataclass(frozen=True)
class StageInfo:
    """一次上传暂存的回执（R-028-04：expires_at + ttl_seconds 供前端倒计时）。"""

    pack_id: str
    sha256: str
    size_bytes: int
    ttl_seconds: int
    expires_at: str
    created_at: str


def _pack_path(settings: Any, pack_id: str) -> Path:
    return staging_root(settings) / f"{pack_id}.pack"


def _meta_path(settings: Any, pack_id: str) -> Path:
    return staging_root(settings) / f"{pack_id}.json"


def stage_pack(
    settings: Any,
    data: bytes,
    *,
    pack_id: str | None = None,
    ttl_seconds: int | None = None,
) -> StageInfo:
    """上传暂存：写包字节 + 元数据（0700/0600），返回含 expires_at 的回执。

    调用方必须传 canonical_json(pack) 的字节，使 sha256(文件字节) == pack_sha256(pack)
    （§10.9.5 的 apply 第①道复核「防换包」依赖这个对齐）。

    Args:
        settings: 运行期配置（site_pack_stage_ttl_seconds 为默认 TTL）。
        data: 规范化后的整包字节。
        pack_id: 省略时生成 ULID（字典序即时间序）。
        ttl_seconds: 覆盖 TTL（测试注入；生产走 settings）。

    Returns:
        StageInfo；暂存路径不出现在任何 API 响应正文（这里只回 pack_id 与摘要）。
    """
    root = staging_root(settings)
    _ensure_dir(root)
    pid = pack_id or new_ulid()
    ttl = int(ttl_seconds if ttl_seconds is not None else settings.site_pack_stage_ttl_seconds)
    now = time.time()
    digest = hashlib.sha256(data).hexdigest()
    created = utc_iso()
    expires = utc_iso(now_utc() + timedelta(seconds=ttl))

    meta = {
        "pack_id": pid,
        "sha256": digest,
        "size_bytes": len(data),
        "created_epoch": now,
        "expires_epoch": now + ttl,
        "created_at": created,
        "expires_at": expires,
        "ttl_seconds": ttl,
    }
    # 先写包字节再写元数据：元数据存在即代表包完整可读（崩溃残留不会留下半套索引）。
    atomic_write_bytes(_pack_path(settings, pid), data)
    atomic_write_json(_meta_path(settings, pid), meta)
    return StageInfo(
        pack_id=pid,
        sha256=digest,
        size_bytes=len(data),
        ttl_seconds=ttl,
        expires_at=expires,
        created_at=created,
    )


def read_staged(settings: Any, pack_id: str) -> tuple[bytes, StageInfo] | None:
    """读暂存包（访问懒清扫：过期 / 元数据损坏 / 包字节缺失即清除并返回 None）。"""
    meta_path = _meta_path(settings, pack_id)
    pack_path = _pack_path(settings, pack_id)
    if not meta_path.is_file() or not pack_path.is_file():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if float(meta["expires_epoch"]) <= time.time():
            clear_staged(settings, pack_id)
            return None
        data = pack_path.read_bytes()
        if hashlib.sha256(data).hexdigest() != meta["sha256"]:
            clear_staged(settings, pack_id)
            return None
    except (OSError, ValueError, KeyError, TypeError):
        clear_staged(settings, pack_id)
        return None
    return data, StageInfo(
        pack_id=str(meta["pack_id"]),
        sha256=str(meta["sha256"]),
        size_bytes=int(meta["size_bytes"]),
        ttl_seconds=int(meta["ttl_seconds"]),
        expires_at=str(meta["expires_at"]),
        created_at=str(meta["created_at"]),
    )


def clear_staged(settings: Any, pack_id: str, *, dry_run: bool = False) -> bool:
    """立即清除（E80 / apply 结束）：返回是否真的删掉了东西。不新增审计（撤回自己刚上传的东西）。

    M3 dry-run：只判断候选文件是否存在，不 ``unlink``。
    """
    removed = False
    for path in (_pack_path(settings, pack_id), _meta_path(settings, pack_id)):
        try:
            if dry_run:
                if not path.exists():
                    continue
            else:
                path.unlink()
            removed = True
        except (FileNotFoundError, OSError):
            continue
    return removed


def purge_expired_staged(settings: Any, *, dry_run: bool = False) -> int:
    """清过期项（每次上传成功时顺带调用；坏元数据也当残留清掉），返回清理条数。

    M3 dry-run：共用 TTL / 坏元数据判定，只跳过删除，返回候选条数。
    """
    root = staging_root(settings)
    if not root.is_dir():
        return 0
    now = time.time()
    removed = 0
    for meta_path in root.glob("*.json"):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            expired = float(meta["expires_epoch"]) <= now
        except (OSError, ValueError, KeyError, TypeError):
            expired = True
        if expired and clear_staged(settings, meta_path.stem, dry_run=dry_run):
            removed += 1
    return removed


def staged_pack_ids(settings: Any) -> tuple[str, ...]:
    """当前有效的暂存包标识（诊断 / 启动清空用；不含路径）。"""
    root = staging_root(settings)
    if not root.is_dir():
        return ()
    return tuple(sorted(path.stem for path in root.glob("*.json")))


def clear_all_staging(settings: Any) -> int:
    """lifespan 启动清空整个暂存区（临时目录里的东西跨重启无意义），返回清理条数。"""
    removed = 0
    for pid in staged_pack_ids(settings):
        if clear_staged(settings, pid):
            removed += 1
    return removed


# ---------------------------------------------------------------- 恢复点（写集快照 + 旧文件字节）


def create_restore_point(
    settings: Any,
    *,
    kind: str,
    unit_names: list[str],
    plan_fingerprint: str,
    manifest_short: str,
    write_set: Mapping[str, Any],
    tables: Mapping[str, Any],
    target: Mapping[str, Any],
    files: Mapping[str, bytes | None],
    point_id: str | None = None,
    unit_write_sets: Sequence[Mapping[str, Any]] | None = None,
    file_faces: Mapping[str, Any] | None = None,
) -> str:
    """建一代恢复点，返回 point_id（目录名 <ts>-<rand6>）。

    目录内容（§10.9.6）：state.json（phase/kind/单元名/plan_fingerprint/manifest 短码/
    写集）、db.json（写集**旧行** tables 与**目标行** target）、files/ 下的旧口令文件与
    conf 字节、file_manifest.json（相对路径 → 原先是否存在 + sha256，供回滚时区分
    「原先没有，回滚要删掉」）。

    files 的 value 为 None = 该路径原先不存在（回滚时删除目标文件）；字节为空串属合法
    存在文件，不能与 None 混同。db.json 中 jobs 旧行由调用方抄入（ADR 0004 D8）。

    ``unit_write_sets``（P1-1）与 ``file_faces``（P1-6）是可选的新代元数据：前者供
    启动期按单元判定「部分单元已写」的中间态，后者限定文件还原面，防止未选 global
    时误写 rclone.conf。两者缺省表示老一代恢复点，读侧一律走兼容分支。
    """
    pid = point_id or (now_utc().strftime("%Y%m%dT%H%M%S%fZ") + "-" + new_ulid()[-6:].lower())
    root = points_root(settings) / pid
    _ensure_dir(root)
    files_dir = root / _FILES_DIRNAME
    _ensure_dir(files_dir)

    # S1-1：文件面一律密文落盘（口令文件 / rclone.conf / rclone.pass 的旧字节），
    # 密钥独立在 /repos 卷；索引保留 plain_sha256 供「字节完全一致」断言。
    key = point_key.load_or_create_key(settings)
    manifest_entries: list[dict[str, Any]] = []
    for rel, content in sorted(files.items()):
        dest = files_dir / rel
        if content is None:
            manifest_entries.append({"rel": rel, "existed": False, "sha256": None})
            continue
        digest = hashlib.sha256(content).hexdigest()
        ciphertext, sealed = point_key.seal(key, content, point_id=pid, rel=rel)
        atomic_write_bytes(dest, ciphertext)
        manifest_entries.append(
            {"rel": rel, "existed": True, "sha256": digest, **sealed}
        )

    atomic_write_json(
        root / _FILE_MANIFEST_FILENAME,
        {"files_enc": point_key.ENC_TAG, "files": manifest_entries},
    )
    # S1-7：db.json 整块密文落盘（与 files 同一把 key、同一套 AEAD + AAD 绑定）。
    # 为什么要加密：target["config"] 是**包内 data 块解出的明文配置行**（含 ``cred.*``
    # 明文值），tables 侧也含非敏感键明文；明文 db.json 等于把凭据副本落在 /data。
    # 序列化口径与 atomic_write_json 同（排序键、紧凑分隔符），解密后结构不变。
    db_payload = json.dumps(
        {"tables": dict(tables), "target": dict(target)},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    db_ciphertext, db_sealed = point_key.seal(
        key, db_payload, point_id=pid, rel=_DB_FILENAME
    )
    atomic_write_bytes(root / _DB_FILENAME, db_ciphertext)
    state_payload: dict[str, Any] = {
        "phase": PHASE_PENDING,
        "kind": kind,
        "unit_names": list(unit_names),
        "plan_fingerprint": plan_fingerprint,
        "manifest_short": manifest_short,
        "write_set": dict(write_set),
        "point_id": pid,
        "created_at": utc_iso(),
        "files_enc": point_key.ENC_TAG,
        # S1-7：db.json 的加密标记与索引（字符串标记便于存在性判断；索引只含
        # nonce / 两个摘要，绝不含明文或 key）。老点没有这两个键 → 读侧走明文兼容。
        "db_enc": point_key.ENC_TAG,
        "db_seal": dict(db_sealed),
    }
    # P1-1：逐单元事务的写集分段（按 selected 顺序，只含写集 dict，不含任何单元
    # 标识 / 凭据）。启动期崩溃收敛据此把「部分单元已写」的混合现场按单元判定。
    if unit_write_sets is not None:
        state_payload["unit_write_sets"] = [dict(item) for item in unit_write_sets]
    # P1-6：本次写集包含哪些文件面（conf / rclone.pass 只在 global 被选中时才动）。
    # 老恢复点没有这两个键 → 收敛与文件还原走兼容分支（全量），不误删域外文件。
    if file_faces is not None:
        state_payload["file_faces"] = dict(file_faces)
    atomic_write_json(root / _STATE_FILENAME, state_payload)
    return pid


def read_restore_point(settings: Any, point_id: str) -> dict[str, Any] | None:
    """读一代恢复点的完整内容（state / db / 文件字节），目录不存在或坏 json 返回 None。

    S1-7 兼容矩阵（**只读兼容、不迁移**）：
    - ``state.db_enc == ENC_TAG`` 且有 ``db_seal``：db.json 是密文 → 用同一把 key
      （key 只加载一次）经 ``open_sealed`` 校验摘要后解密；
    - 无 ``db_enc``：老点的明文 db.json → 直接 ``json.loads``；
    - ``files_enc`` 与 ``db_enc`` 相互独立，任一为密文就加载 key（一次）。
    标记存在但索引缺失视为结构损坏 → 返回 None（与「坏 json 返回 None」同口径），
    密文被篡改 / AAD 不符 / 摘要不符则按既有 500 ``CredentialDecryptError`` 抛出。
    """
    root = points_root(settings) / point_id
    try:
        state = json.loads((root / _STATE_FILENAME).read_text(encoding="utf-8"))
        manifest = json.loads((root / _FILE_MANIFEST_FILENAME).read_text(encoding="utf-8"))
        db_raw = (root / _DB_FILENAME).read_bytes()
    except (OSError, ValueError):
        return None
    files_encrypted = str(state.get("files_enc") or "") == point_key.ENC_TAG
    db_encrypted = str(state.get("db_enc") or "") == point_key.ENC_TAG
    if db_encrypted and not isinstance(state.get("db_seal"), dict):
        return None  # 标记在、索引没了：结构损坏（不解密也不当明文读）
    key = point_key.load_key(settings) if (files_encrypted or db_encrypted) else None
    if db_encrypted:
        db_payload = point_key.open_sealed(
            key, db_raw, state["db_seal"], point_id=point_id, rel=_DB_FILENAME
        )
        try:
            db = json.loads(db_payload.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
    else:
        try:
            db = json.loads(db_raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
    files: dict[str, bytes | None] = {}
    # 老恢复点（无 files_enc）按明文只读兼容，**不主动迁移**；新点走密文。
    for entry in manifest.get("files") or ():
        rel = str(entry["rel"])
        if not entry.get("existed"):
            files[rel] = None
            continue
        raw = (root / _FILES_DIRNAME / rel).read_bytes()
        files[rel] = (
            point_key.open_sealed(key, raw, entry, point_id=point_id, rel=rel)
            if key is not None and files_encrypted
            else raw
        )
    return {"state": state, "db": db, "files": files, "point_id": point_id}


def mark_restore_point(settings: Any, point_id: str, *, phase: str, status: str | None = None) -> bool:
    """补写 phase / status（崩溃收敛的「纯标记修复」与回滚后的「已被使用」）。"""
    root = points_root(settings) / point_id
    path = root / _STATE_FILENAME
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    state["phase"] = phase
    if status is not None:
        state["status"] = status
    atomic_write_json(path, state)
    return True


def _read_state_file(settings: Any, point_id: str) -> dict[str, Any] | None:
    """直接读磁盘上的 state.json（不经列表视图）；坏文件 / 坏 json 返回 None。

    M1 的 ``marked`` 删除要求「删除前重新读一次」——``list_restore_points`` 是
    一次扫描出的快照，不能作为不可逆删除的最终依据。
    """
    path = points_root(settings) / point_id / _STATE_FILENAME
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return state if isinstance(state, dict) else None


def set_evict_request(settings: Any, point_id: str, *, requested: bool) -> bool:
    """给恢复点打 / 撤「待清理」标记（M1 D-1′），返回是否写成功。

    **三条硬约束**（设计 §3.2.3）：
    1. 绝不新增 ``phase`` 值——``pending_restore_points`` 与 ``_point_state`` 都按
       既有 phase 严格判定，加新值会造成启动期重复判定与误判；
    2. 标记只写 ``state.json`` 的**平行字段** ``evict_requested_at``，恢复点在 DB
       里没有主记录，且**不得**借用 ``status`` 传标记；
    3. 撤销直接删键（不是写空串），使「是否存在」成为唯一判据。

    可读但坏 json 的点返回 False（由路由转 404），不伪造标记、不建新目录。
    """
    state = _read_state_file(settings, point_id)
    if state is None:
        return False
    if requested:
        state["evict_requested_at"] = utc_iso()
    else:
        state.pop("evict_requested_at", None)
    atomic_write_json(points_root(settings) / point_id / _STATE_FILENAME, state)
    return True


def list_restore_points(settings: Any) -> list[dict[str, Any]]:
    """按 point_id 倒序列出恢复点摘要（时间 / 短码 / 涉及单元 / 状态，R-028-07）。"""
    root = points_root(settings)
    if not root.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for state_path in sorted(root.glob(f"*/{_STATE_FILENAME}"), reverse=True):
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        out.append(
            {
                "point_id": state_path.parent.name,
                "created_at": state.get("created_at"),
                "manifest_short": state.get("manifest_short"),
                "unit_names": list(state.get("unit_names") or ()),
                "kind": state.get("kind"),
                "phase": state.get("phase"),
                "status": state.get("status", "available"),
                # M1：打标是 state.json 的平行字段，不新增 phase、不借 status
                "evict_requested_at": state.get("evict_requested_at"),
            }
        )
    return out


def pending_restore_points(settings: Any) -> list[dict[str, Any]]:
    """启动期扫**未判定**的恢复点（§10.9.7；判定与动作由 W6 做，本层只列现场）。

    ``committed`` 与 ``manual`` 都是**终态**，不再进扫描：manual 是「已判定需人工处置」
    而不是「还没判」，反复重扫只会重复判定、重复启动日志（D3 的幂等要求）。
    """
    settled = (PHASE_COMMITTED, PHASE_MANUAL)
    return [point for point in list_restore_points(settings) if point["phase"] not in settled]


@dataclass(frozen=True)
class PointEviction:
    """一次恢复点淘汰的事实（供墓碑与审计使用；不含路径、目录内容或凭据）。"""

    point_id: str
    reason: str
    phase_at_evict: str


# utc_iso() 固定输出形如 2026-10-10T01:38:00Z，字典序即时间序，故直接比字符串，
# 不引入第二套时区解析（C8：时间语义只走 app/utils/time.py）。
_ISO_UTC_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def _is_older_than(created_at: Any, cutoff: str) -> bool:
    """created_at 严格早于 cutoff 才算超期；格式不可信一律判「未超期」→ 保留（fail-safe）。"""
    text = str(created_at or "")
    return bool(_ISO_UTC_PATTERN.fullmatch(text)) and text < cutoff


def evict_restore_points(
    settings: Any,
    keep: int | None = None,
    *,
    points_days: int = 0,
    now: datetime | None = None,
    periodic: bool = False,
    dry_run: bool = False,
) -> list[PointEviction]:
    """恢复点淘汰的**唯一删除出口**（M1 / 设计 v1.1 §3.2）。

    两条路径共用本函数，区别只在 ``periodic``：

    - **非周期**（apply / 回滚成功后）：只按代数淘汰 ``settings.site_restore_keep_count``
      代；``manual`` 与 ``marked`` 一律跳过，不按时间删，也不处理人工打标。
    - **每日周期**（``maintenance-retention``）：按「最新 N 代 **∪** ``points_days`` 天内」
      并集保留；``manual`` 双豁免（不因代数 / 时间删）；``marked`` 的 ``manual`` 点
      **重新读一次 state.json** 复核标记与 phase 后才删。``points_days <= 0`` 时整段
      零删除（fail-safe，验收 ⑥）。

    并集含义：超期但在最新 N 代内 → 留；超 N 代但仍在保留天数内 → 留；两者都超
    → 删。``created_at`` 缺失 / 格式不可信 → 视为未超期而保留，宁可多留不误删。

    M3 dry-run：``dry_run=True`` 时**共用上述全部筛选判定**（含 ``manual`` 双豁免、
    ``marked`` 周期复核），只跳过 ``rmtree``；返回候选列表供总览预览，编排层据此
    不写墓碑、不埋审计。

    Returns:
        :class:`PointEviction` 列表（新→旧；dry-run 时为候选），供编排层写墓碑与审计；
        调用方只要 id 列表时取 ``e.point_id``。
    """
    keep_n = int(keep if keep is not None else settings.site_restore_keep_count)
    days = int(points_days)
    if (periodic and days <= 0) or (keep_n <= 0 and days <= 0):
        return []  # 不启用：坏配置宁可不清理，也不误删现场
    cutoff = utc_iso((now or now_utc()) - timedelta(days=days)) if days > 0 else None
    points = list_restore_points(settings)
    evicted: list[PointEviction] = []
    for index, point in enumerate(points):
        pid = str(point["point_id"])
        phase = str(point.get("phase") or "")
        marked = bool(point.get("evict_requested_at"))

        if marked:
            # 打标点（不论当前 phase）：非周期路径一律跳过；周期路径必须**重新读一次
            # state.json** 复核标记与 phase 后才删。复核不通过绝不回落到普通淘汰——
            # 否则「标记残留 + phase 已变」会在周期里被当成超期点悄悄删掉。
            if not periodic:
                continue
            fresh = _read_state_file(settings, pid)
            if fresh is None:
                logger.warning("恢复点 %s 的 state.json 不可读，跳过本轮打标删除", pid)
                continue
            if str(fresh.get("phase") or "") != PHASE_MANUAL or not fresh.get("evict_requested_at"):
                # 标记被撤销 / phase 已变 → 不删（删除前复核，fail-closed）
                continue
            reason = EVICT_REASON_MARKED
        elif phase == PHASE_MANUAL:
            # 未打标的事故现场：**双豁免**，不因代数被挤掉、也不因超期被删。
            continue
        else:
            aged = cutoff is not None and _is_older_than(point.get("created_at"), cutoff)
            keep_by_generation = keep_n > 0 and index < keep_n
            keep_by_age = cutoff is not None and not aged
            if keep_by_generation or keep_by_age:
                continue
            reason = EVICT_REASON_AGE if aged else EVICT_REASON_KEEP_COUNT

        if not dry_run:
            shutil.rmtree(points_root(settings) / pid, ignore_errors=True)
        evicted.append(PointEviction(pid, reason, phase))
    return evicted
