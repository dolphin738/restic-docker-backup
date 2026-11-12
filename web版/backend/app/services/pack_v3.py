"""全站备份 / 恢复 v2 的包格式 3 原语（W1，纯新增、未接线）。

与 app.services.pack_crypto 的边界（ADR 0004 / 方案 10.9.9）：本模块只服务
全站包 v3（manifest 明文 + N 个独立块 + envelope 信封）；pack_crypto 仍服务单任务
配置包（E36b）与既有全站包 v2，两套算法族不合并、不互相改写。

结构（10.9.3）：外层五键 format / version / manifest / envelope / blocks（+ P2 预留
signature）。manifest 是明文目录；blocks 为逐块 AES-256-GCM 密文；envelope 以 KEK
封住 DEK 与全部仓库口令 —— 仓库口令只在 envelope，块内只留证据字段。

密钥三层：包口令 → Argon2id（参数取 manifest.kdf）→ KEK → 开 envelope 得 DEK +
逐仓库口令 + rclone.pass → DEK 解各块。manifest_sha256 同时进 envelope 与每块
AAD；块 AAD 另绑 unit_id / block_id / role / seq，故改块密文、换块归属、重排 seq、
删块、改 manifest 任意其它字段都会解开失败（10.9.3）。

ct_sha256 是块密文哈希，而密文又以 manifest_sha256 作 AAD，两者互依赖。故
manifest_sha256() 哈希的是剥离每块 ct_sha256 的视图（其余字段全覆盖）：seal 时
先算锚、加密、再回填 ct_sha256；open 时剥离后重算，前后一致。ct_sha256 自身由
validate_structure() 与块字节逐一对账，篡改块仍会在 GCM 解块时失败。

S3：包口令、DEK、仓库口令只在本模块内存里出现，不进日志 / 审计 / 异常消息。
零 IO / 零 DB / 零子进程：不读文件、不碰数据库、不起子进程（os.urandom 仅取随机数）。

W8 换码：旧包（detect_legacy）抛 422 SitePackLegacyError（R-028-08 三段式文案，
不输口令即可判定）；结构层仍 SitePackInvalidError，AEAD 失败仍 PasswordWrongError。
上传暂存（E73）先调 detect_legacy 拒旧包，open_pack 内保留兜底。rekey（原 R-028-15）
**已于 2026-11-13 取消、不排期**——若将来恢复该能力，仍须保持 manifest 与块字节不变，
否则块 AAD 失配。
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from argon2.low_level import Type, hash_secret_raw
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.constants import SITE_PACK_BLOCK_MAX_BYTES
from app.errors import PasswordWrongError, SitePackInvalidError, SitePackLegacyError

PACK_FORMAT = "restic-web-site-backup"
PACK_VERSION = 3
SUPPORTED_VERSIONS = frozenset({3})
KDF_ALGO = "argon2id"
CIPHER = "AES-256-GCM"
ROLES = ("meta", "data")
LEGACY_CONFIG_FORMAT = "restic-web-config-export"

NONCE_BYTES = 12
KEY_BYTES = 32
TAG_BYTES = 16
SALT_BYTES = 16
UNIT_ID_HEX_LEN = 12
# 生产 KDF 参数：**写侧唯一真源**（导出用它封印），同时也是读取侧判断「包口令强度是否
# 低于当前版本」的下界——两处共用一个常量，避免预检与导出各写一套数字漂移。
KDF_M_KIB = 65536
KDF_T = 3
KDF_P = 1
KDF_MAX_M_KIB = 262144
KDF_MAX_T = 10
KDF_MAX_P = 4
_ENVELOPE_V = 1
_PAYLOAD_V = 1

_OUTER_REQUIRED = frozenset({"format", "version", "manifest", "envelope", "blocks"})
_OUTER_OPTIONAL = frozenset({"signature"})  # P2 预留，本波不读不写
_BLOCK_AAD_PREFIX = b"restic-web-site-backup/block/v3"
_ENVELOPE_AAD_PREFIX = b"restic-web-site-backup/envelope/v3"
# owner 指纹的域分隔前缀：与 unit_id_for 的 "kind" 派生空间分离（同 salt 下互不相等）
_OWNER_FP_DOMAIN = b"\x00owner\x00"


def _b64e(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _b64d(text: Any) -> bytes:
    if not isinstance(text, str):
        raise SitePackInvalidError("包内 base64 字段类型非法", data={"reason": "bad_base64"})
    try:
        return base64.b64decode(text, validate=True)
    except (ValueError, TypeError) as exc:
        raise SitePackInvalidError("包内 base64 字段损坏", data={"reason": "bad_base64"}) from exc


def _invalid(reason: str, message: str) -> SitePackInvalidError:
    return SitePackInvalidError(message, data={"reason": reason})


def canonical_json(value: Any) -> bytes:
    """确定性序列化（键排序 / 无空白 / UTF-8）：所有哈希与暂存落盘字节的唯一口径。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _hashable_manifest(manifest: Mapping[str, Any]) -> dict[str, Any]:
    view = copy.deepcopy(dict(manifest))
    units = view.get("units")
    if isinstance(units, list):
        for unit in units:
            if isinstance(unit, dict) and isinstance(unit.get("blocks"), list):
                for entry in unit["blocks"]:
                    if isinstance(entry, dict):
                        entry.pop("ct_sha256", None)
    return view


def manifest_sha256(manifest: Mapping[str, Any]) -> str:
    """完整性锚：sha256(canonical(剥离 ct_sha256 的 manifest 视图))。

    剥离原因见模块 docstring；改 manifest 任意其它字段都会改本值，使全部块与 envelope
    的 AAD 失配。导出成功页的「前 12 位短码」即取本值前 12 位。
    """
    return hashlib.sha256(canonical_json(_hashable_manifest(manifest))).hexdigest()


def pack_sha256(pack: Mapping[str, Any]) -> str:
    """包指纹：sha256(canonical(整包))。W4 暂存须按 canonical_json 写盘方可对齐文件字节哈希。"""
    return hashlib.sha256(canonical_json(dict(pack))).hexdigest()


def unit_id_for(pack_salt: bytes | str, kind: str, owner_id: str) -> str:
    """不透明单元标识：sha256(pack_salt + kind + owner_id) 前 12 位（设计方案 §10.9.2 D4）。

    pack_salt 取 manifest.salt（16B 原始字节或其 base64 串）；salt 逐包随机，故
    跨包不可关联，且明文清单里不出现 repo_id。
    """
    salt = _b64d(pack_salt) if isinstance(pack_salt, str) else bytes(pack_salt)
    raw = salt + kind.encode("utf-8") + b"\x00" + owner_id.encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:UNIT_ID_HEX_LEN]


def owner_fingerprint(pack_salt: bytes | str, owner_id: str) -> str:
    """加盐 owner 指纹：sha256(pack_salt + 域分隔 + owner_id) 前 12 位（P0-3）。

    用途：让 plan 能在**不解 data 块、不出真实 repo_id** 的前提下判断「目标机上是否
    已存在该单元」。派生式与 :func:`unit_id_for` 同源（同一 pack_salt、同一截断长度），
    但用独立域分隔串，故两者在同一 salt 下不相等、不可互相推导。

    salt 逐包随机 → 跨包不可关联；对 ``default`` 这类必然存在的高猜中率标识没有
    额外保护（与 unit_id 同一条诚实边界，见 PRD R-028-02 〔v1.2〕）。指纹只写进
    **加密的 meta 块**，不进明文 manifest，故不扩大明文侧的猜解面。

    Args:
        pack_salt: manifest.salt（16B 原始字节或 base64 串）。
        owner_id: 单元归属标识（repo_id / ``global`` / ``admin``）。

    Returns:
        12 位十六进制指纹。
    """
    salt = _b64d(pack_salt) if isinstance(pack_salt, str) else bytes(pack_salt)
    raw = salt + _OWNER_FP_DOMAIN + owner_id.encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:UNIT_ID_HEX_LEN]


def split_plaintext(plaintext: bytes, *, max_bytes: int = SITE_PACK_BLOCK_MAX_BYTES) -> list[bytes]:
    """按 seq 切分单块明文；空明文也给一块，保证「一域一块」索引不空。"""
    if max_bytes < 1:
        raise ValueError("max_bytes 必须为正整数")
    if not plaintext:
        return [b""]
    return [plaintext[i : i + max_bytes] for i in range(0, len(plaintext), max_bytes)]


def _kdf_of(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """校验并取出 KDF 参数（结构层执行，超限即拒，绝不先跑 Argon2id）。"""
    kdf = manifest.get("kdf")
    if not isinstance(kdf, dict) or kdf.get("algo") != KDF_ALGO:
        raise _invalid("kdf_algo", "包 KDF 算法不受支持")
    params = (kdf.get("m_kib"), kdf.get("t"), kdf.get("p"))
    if any(not isinstance(x, int) or isinstance(x, bool) or x < 1 for x in params):
        raise _invalid("kdf_params", "包 KDF 参数非法")
    m_kib, t, p = params
    if m_kib > KDF_MAX_M_KIB or t > KDF_MAX_T or p > KDF_MAX_P:
        raise _invalid("kdf_params_over_limit", "包 KDF 参数超过上限")
    salt = _b64d(kdf.get("salt"))
    if len(salt) != SALT_BYTES:
        raise _invalid("kdf_salt", "包 KDF salt 长度非法")
    return {"m_kib": m_kib, "t": t, "p": p, "salt": salt}


def _derive_kek(password: str, kdf: Mapping[str, Any]) -> bytes:
    return hash_secret_raw(
        secret=password.encode("utf-8"),
        salt=kdf["salt"],
        time_cost=kdf["t"],
        memory_cost=kdf["m_kib"],
        parallelism=kdf["p"],
        hash_len=KEY_BYTES,
        type=Type.ID,
    )


def _envelope_aad(digest: str) -> bytes:
    return _ENVELOPE_AAD_PREFIX + b"\x00" + digest.encode("ascii")


def _block_aad(digest: str, unit_id: str, block_id: str, role: str, seq: int) -> bytes:
    return b"\x00".join(
        (
            _BLOCK_AAD_PREFIX,
            digest.encode("ascii"),
            unit_id.encode("utf-8"),
            block_id.encode("utf-8"),
            role.encode("utf-8"),
            str(seq).encode("ascii"),
        )
    )


def _check_manifest_core(manifest: Mapping[str, Any]) -> list[dict[str, Any]]:
    for key in ("salt", "kdf", "cipher", "units"):
        if key not in manifest:
            raise _invalid("manifest_incomplete", f"包 manifest 缺少 {key}")
    if len(_b64d(manifest["salt"])) != SALT_BYTES:
        raise _invalid("pack_salt", "包 manifest salt 长度非法")
    if manifest["cipher"] != CIPHER:
        raise _invalid("cipher", "包加密算法不受支持")
    _kdf_of(manifest)
    units = manifest["units"]
    if not isinstance(units, list):
        raise _invalid("units", "包 manifest units 非法")
    for unit in units:
        if not isinstance(unit, dict):
            raise _invalid("units", "包 manifest 单元非法")
        if not isinstance(unit.get("unit_id"), str) or not isinstance(unit.get("kind"), str):
            raise _invalid("units", "包 manifest 单元缺少 unit_id/kind")
    return units


def seal_pack(
    manifest: Mapping[str, Any],
    unit_blocks: Mapping[str, Mapping[str, bytes]],
    repo_passphrases: Mapping[str, bytes],
    rclone_pass: bytes | None,
    password: str,
    *,
    block_max_bytes: int = SITE_PACK_BLOCK_MAX_BYTES,
) -> dict[str, Any]:
    """封包：返回外层五键（零 IO / 零 DB / 零子进程）。

    Args:
        manifest: 明文清单；kdf.salt（16B base64）必须由**调用方**提供并纳入
            manifest_sha256 完整性链（§10.9.3 把 kdf{algo,m_kib,t,p,salt} 列为必填，
            salt 是 KDF 参数而非可自动补的模板字段）。units[].blocks[] 索引由本函数
            按 unit_blocks 生成并回填 plain_len / plain_sha256 / ct_sha256（调用方不必、
            也不应预填）；缺 kdf.salt 由 _check_manifest_core 直接 422。
        unit_blocks: unit_id 到 {role: 明文 bytes}；role 只允许 meta / data。
        repo_passphrases: unit_id 到仓库口令文件原始字节，只进 envelope。
        rclone_pass: rclone.pass 原始字节；None = 不随包。
        password: 包口令明文（只在本函数内存中出现）。
        block_max_bytes: 单块明文切分阈值（生产走 settings.site_pack_block_max_bytes，
            测试可直接注入；常量仅作默认值单一真源）。
    """
    final = copy.deepcopy(dict(manifest))
    # _check_manifest_core 已校验 kdf.salt 必存在；这里不再「自动补 salt」——
    # 那段代码永远不可达（校验在前、补写在后），且会让 salt 偷偷游离于 manifest_sha256
    # 完整性链之外。缺 salt 一律由调用方修 manifest，不在封包内部隐式生成。
    units = _check_manifest_core(final)
    kdf = _kdf_of(final)

    seen_units: set[str] = set()
    wanted = set(unit_blocks)
    chunks: dict[str, bytes] = {}
    entries: list[tuple[str, dict[str, Any]]] = []
    for unit in units:
        uid = unit["unit_id"]
        if uid in seen_units:
            raise _invalid("units", "包 manifest 单元标识重复")
        seen_units.add(uid)
        index: list[dict[str, Any]] = []
        for role in ROLES:
            if role not in unit_blocks.get(uid, {}):
                continue
            plaintext = unit_blocks[uid][role]
            if not isinstance(plaintext, bytes):
                raise _invalid("block_plaintext", "块明文必须是 bytes")
            for seq, chunk in enumerate(split_plaintext(plaintext, max_bytes=block_max_bytes)):
                block_id = f"{uid}-{role}-{seq}"
                chunks[block_id] = chunk
                entry = {
                    "block_id": block_id,
                    "role": role,
                    "seq": seq,
                    "plain_len": len(chunk),
                    "plain_sha256": hashlib.sha256(chunk).hexdigest(),
                }
                index.append(entry)
                entries.append((uid, entry))
        unit["blocks"] = index
    if wanted != seen_units:
        raise _invalid("unit_blocks", "块明文与 manifest 单元清单不一致")
    for provided in unit_blocks.values():
        if any(role not in ROLES for role in provided):
            raise _invalid("role", "块 role 只允许 meta / data")

    digest = manifest_sha256(final)
    dek = os.urandom(KEY_BYTES)
    if any(not isinstance(pw, bytes) for pw in repo_passphrases.values()):
        raise _invalid("repo_passphrases", "仓库口令必须是 bytes")
    payload = {
        "v": _PAYLOAD_V,
        "dek": _b64e(dek),
        "repo_passphrases": {uid: _b64e(pw) for uid, pw in repo_passphrases.items()},
        "rclone_pass": {
            "included": rclone_pass is not None,
            "content_b64": _b64e(rclone_pass) if rclone_pass is not None else "",
        },
    }
    env_nonce = os.urandom(NONCE_BYTES)
    env_blob = env_nonce + AESGCM(_derive_kek(password, kdf)).encrypt(
        env_nonce, canonical_json(payload), _envelope_aad(digest)
    )

    aes = AESGCM(dek)
    blobs: list[dict[str, str]] = []
    for uid, entry in entries:
        nonce = os.urandom(NONCE_BYTES)
        aad = _block_aad(digest, uid, entry["block_id"], entry["role"], entry["seq"])
        raw = nonce + aes.encrypt(nonce, chunks[entry["block_id"]], aad)
        entry["ct_sha256"] = hashlib.sha256(raw).hexdigest()
        blobs.append({"block_id": entry["block_id"], "blob": _b64e(raw)})

    return {
        "format": PACK_FORMAT,
        "version": PACK_VERSION,
        "manifest": final,
        "envelope": {"v": _ENVELOPE_V, "blob": _b64e(env_blob)},
        "blocks": blobs,
    }


def detect_legacy(pack: Any) -> str | None:
    """明文层识别旧包（不需要口令）：site_v2 / config_v1 / None。"""
    if not isinstance(pack, dict):
        return None
    fmt = pack.get("format")
    if fmt == LEGACY_CONFIG_FORMAT:
        return "config_v1"
    if fmt == PACK_FORMAT:
        if pack.get("version") == 2:
            return "site_v2"
        if "manifest" not in pack and "payload" in pack:
            return "site_v2"
    return None


def validate_structure(pack: Any) -> None:
    """纯内存结构校验（不解密）：外层五键 / format / version 属于 {3} / manifest /
    索引对账 / 每块 ct_sha256 与长度。失败一律 SitePackInvalidError（422 包已损坏）。"""
    if not isinstance(pack, dict):
        raise _invalid("pack_not_object", "备份包不是 JSON 对象")
    keys = set(pack)
    if not keys >= _OUTER_REQUIRED or keys - _OUTER_REQUIRED - _OUTER_OPTIONAL:
        raise _invalid("outer_keys", "备份包外层字段不符约定")
    if pack["format"] != PACK_FORMAT:
        raise _invalid("format", "备份包 format 不匹配")
    version = pack["version"]
    if not isinstance(version, int) or isinstance(version, bool) or version not in SUPPORTED_VERSIONS:
        raise _invalid("version", "备份包版本不受支持")
    manifest = pack["manifest"]
    if not isinstance(manifest, dict):
        raise _invalid("manifest", "备份包 manifest 非法")
    units = _check_manifest_core(manifest)
    envelope = pack["envelope"]
    if (
        not isinstance(envelope, dict)
        or envelope.get("v") != _ENVELOPE_V
        or not isinstance(envelope.get("blob"), str)
    ):
        raise _invalid("envelope", "备份包 envelope 非法")
    if len(_b64d(envelope["blob"])) <= NONCE_BYTES + TAG_BYTES:
        raise _invalid("envelope", "备份包 envelope 长度非法")
    blocks = pack["blocks"]
    if not isinstance(blocks, list):
        raise _invalid("blocks", "备份包 blocks 非法")

    index: dict[str, tuple[str, dict[str, Any]]] = {}
    for unit in units:
        unit_blocks = unit.get("blocks")
        if not isinstance(unit_blocks, list):
            raise _invalid("blocks_index", "单元缺少块索引")
        seen_seq: set[tuple[str, int]] = set()
        for entry in unit_blocks:
            if not isinstance(entry, dict) or any(
                key not in entry
                for key in ("block_id", "role", "seq", "plain_len", "plain_sha256", "ct_sha256")
            ):
                raise _invalid("blocks_index", "块索引字段不全")
            bid, seq, role = entry["block_id"], entry["seq"], entry["role"]
            if not isinstance(bid, str) or role not in ROLES:
                raise _invalid("blocks_index", "块索引标识或 role 非法")
            if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
                raise _invalid("blocks_index", "块索引 seq 非法")
            if not isinstance(entry["plain_len"], int) or entry["plain_len"] < 0:
                raise _invalid("blocks_index", "块索引 plain_len 非法")
            if not isinstance(entry["ct_sha256"], str) or not isinstance(entry["plain_sha256"], str):
                raise _invalid("blocks_index", "块索引哈希非法")
            if bid in index or (role, seq) in seen_seq:
                raise _invalid("blocks_index", "块标识或 (role, seq) 重复")
            seen_seq.add((role, seq))
            index[bid] = (unit["unit_id"], entry)

    by_id: dict[str, dict[str, Any]] = {}
    for item in blocks:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("block_id"), str)
            or not isinstance(item.get("blob"), str)
            or item["block_id"] in by_id
        ):
            raise _invalid("blocks", "备份包 blocks 条目非法或重复")
        by_id[item["block_id"]] = item
    if set(by_id) != set(index):
        raise _invalid("blocks_index_mismatch", "备份包 blocks 与 manifest 索引不一一对应")
    for bid, (_uid, entry) in index.items():
        raw = _b64d(by_id[bid]["blob"])
        if len(raw) != entry["plain_len"] + NONCE_BYTES + TAG_BYTES:
            raise _invalid("block_length", "备份包块长度与索引不符")
        if hashlib.sha256(raw).hexdigest() != entry["ct_sha256"]:
            raise _invalid("ct_sha256", "备份包块密文哈希校验失败")


def open_pack(pack: Any, password: str) -> OpenedPack:
    """解 envelope（唯一解密点），返回 OpenedPack；不自动解块。

    结构层失败 → 422 SitePackInvalidError；结构全通过而 AEAD 失败 → 401
    PasswordWrongError（错口令与篡改不区分，不给爆破判别器）。
    """
    legacy = detect_legacy(pack)
    if legacy is not None:
        version = pack.get("version") if isinstance(pack, dict) else None
        raise SitePackLegacyError(
            pack_version=version if isinstance(version, int) else None,
            legacy_kind=legacy,
        )
    validate_structure(pack)
    manifest = pack["manifest"]
    digest = manifest_sha256(manifest)
    kek = _derive_kek(password, _kdf_of(manifest))
    raw = _b64d(pack["envelope"]["blob"])
    try:
        plaintext = AESGCM(kek).decrypt(raw[:NONCE_BYTES], raw[NONCE_BYTES:], _envelope_aad(digest))
    except InvalidTag as exc:
        raise PasswordWrongError("包口令错误（或包被篡改）") from exc
    try:
        payload = json.loads(plaintext.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise _invalid("envelope_payload", "备份包 envelope 内容损坏") from exc
    if not isinstance(payload, dict) or payload.get("v") != _PAYLOAD_V:
        raise _invalid("envelope_payload", "备份包 envelope 版本不受支持")
    dek = _b64d(payload.get("dek"))
    if len(dek) != KEY_BYTES:
        raise _invalid("envelope_payload", "备份包 DEK 长度非法")
    return OpenedPack(pack=pack, manifest=manifest, digest=digest, dek=dek, payload=payload)


@dataclass
class OpenedPack:
    """已开信封的句柄：持有 DEK 与信封载荷，按需解块并暴露计数。"""

    pack: dict[str, Any]
    manifest: dict[str, Any]
    digest: str
    dek: bytes
    payload: dict[str, Any]
    _decrypted: dict[str, bytes] = field(default_factory=dict, repr=False)

    @property
    def blocks_total(self) -> int:
        return sum(len(unit["blocks"]) for unit in self.manifest["units"])

    @property
    def blocks_decrypted(self) -> int:
        return len(self._decrypted)

    @property
    def envelope_payload(self) -> dict[str, Any]:
        return copy.deepcopy(self.payload)

    @property
    def repo_passphrases(self) -> dict[str, bytes]:
        return {uid: _b64d(blob) for uid, blob in self.payload["repo_passphrases"].items()}

    @property
    def rclone_pass(self) -> bytes | None:
        rclone = self.payload["rclone_pass"]
        return _b64d(rclone["content_b64"]) if rclone.get("included") else None

    def decrypt_blocks(
        self, unit_ids: Iterable[str], *, roles: Iterable[str] | None = None
    ) -> dict[str, dict[str, bytes]]:
        """按需解块：只解 unit_ids（可再按 roles 收窄到 meta / data）。

        计数口径 = 实际解密过的不同块数（已解密的块走缓存，不重复计数）；
        未点名的单元一个块都不读。返回 unit_id 到 {role: 重组后的明文}。
        """
        wanted = set(unit_ids)
        allowed = None if roles is None else set(roles)
        if allowed is not None and not allowed <= set(ROLES):
            raise _invalid("role", "块 role 只允许 meta / data")
        by_id = {item["block_id"]: item for item in self.pack["blocks"]}
        result: dict[str, dict[str, bytes]] = {}
        aes = AESGCM(self.dek)
        for unit in self.manifest["units"]:
            uid = unit["unit_id"]
            if uid not in wanted:
                continue
            grouped: dict[str, list[tuple[int, bytes]]] = {}
            for entry in unit["blocks"]:
                role = entry["role"]
                if allowed is not None and role not in allowed:
                    continue
                bid = entry["block_id"]
                if bid not in self._decrypted:
                    raw = _b64d(by_id[bid]["blob"])
                    aad = _block_aad(self.digest, uid, bid, role, entry["seq"])
                    try:
                        plain = aes.decrypt(raw[:NONCE_BYTES], raw[NONCE_BYTES:], aad)
                    except InvalidTag as exc:
                        raise PasswordWrongError("包口令错误（或包被篡改）") from exc
                    if len(plain) != entry["plain_len"] or hashlib.sha256(plain).hexdigest() != entry["plain_sha256"]:
                        raise _invalid("block_plaintext", "备份包块明文哈希校验失败")
                    self._decrypted[bid] = plain
                grouped.setdefault(role, []).append((entry["seq"], self._decrypted[bid]))
            result[uid] = {role: b"".join(p for _, p in sorted(parts)) for role, parts in grouped.items()}
        return result


__all__ = [
    "CIPHER",
    "KDF_ALGO",
    "KDF_M_KIB",
    "KDF_P",
    "KDF_T",
    "PACK_FORMAT",
    "PACK_VERSION",
    "ROLES",
    "SUPPORTED_VERSIONS",
    "OpenedPack",
    "canonical_json",
    "detect_legacy",
    "manifest_sha256",
    "open_pack",
    "owner_fingerprint",
    "pack_sha256",
    "seal_pack",
    "split_plaintext",
    "unit_id_for",
    "validate_structure",
]
