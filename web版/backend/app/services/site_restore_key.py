"""恢复点文件面专用密钥（批次 4 `S1-1`；核查报告 §9.6）。

为什么不能用现成的两把钥匙：
- **包口令 / envelope**（PBKDF2）：回滚要用户再输一次，而恢复点跨重启存活、包可能已删
  或在另一台机器 → 直接毁掉回滚能力；
- **仓库口令文件**（HKDF → ``enc:v2:``）：apply 自身会改写口令文件，恢复点抄的是改写
  前的旧字节，apply 后派生密钥已变 → 自己解不开自己（自锁）。

故用独立的 ``<passfile_root>/site-restore.key``（32 B、0600、**首次写、已存在绝不覆盖**）：
密钥在 ``/repos`` 卷、密文在 ``/data`` 卷，与 compose「单独拷走 /data 不再等于锁+钥匙
一起丢」一致；进程直读 → **回滚不需要用户输入任何口令**。

纪律：key 缺失/损坏/长度不对一律抛既有 ``CredentialKeyUnavailableError``（422），
**严禁静默重建**——重建等于让全部历史恢复点永久不可读。
"""

from __future__ import annotations

import base64
import hashlib
import os
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.errors import CredentialDecryptError, CredentialKeyUnavailableError

KEY_FILENAME = "site-restore.key"
KEY_BYTES = 32
NONCE_BYTES = 12
ENC_TAG = "aesgcm-v1"


def key_path(settings: Any) -> Path:
    """密钥固定落在 passfile_root（`/repos` 卷），不随 DATA_DIR 漂移。"""
    return Path(str(settings.passfile_root)) / KEY_FILENAME


def load_key(settings: Any) -> bytes:
    """**只读**：不存在 / 不可读 / 长度不对 → 抛错，绝不创建、绝不重建。"""
    path = key_path(settings)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise CredentialKeyUnavailableError(str(path)) from exc
    if len(raw) != KEY_BYTES:
        raise CredentialKeyUnavailableError(str(path))
    return raw


def load_or_create_key(settings: Any) -> bytes:
    """写侧入口：已存在则原样返回；首次用 ``O_EXCL`` 原子创建，绝不覆盖。"""
    path = key_path(settings)
    try:
        return load_key(settings)
    except CredentialKeyUnavailableError:
        # 长度不对（损坏）也可能是并发写了一半 → 同样视为「已存在」，不重建。
        if path.exists():
            raise
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = os.urandom(KEY_BYTES)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return load_key(settings)  # 并发：另一进程已建好
    except OSError as exc:
        raise CredentialKeyUnavailableError(str(path)) from exc
    with os.fdopen(fd, "wb") as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    return raw


def aad_for(point_id: str, rel: str) -> bytes:
    """AAD 绑 point_id + 相对路径：防跨点搬运密文、防同点换文件名。"""
    return f"{ENC_TAG}:{point_id}:{rel}".encode()


def seal(key: bytes, plaintext: bytes, *, point_id: str, rel: str) -> tuple[bytes, dict[str, str]]:
    """返回 (密文, 索引条目)；索引只含 nonce / 两个摘要，绝不含明文或 key。"""
    nonce = os.urandom(NONCE_BYTES)
    ct = AESGCM(key).encrypt(nonce, plaintext, aad_for(point_id, rel))
    return ct, {
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "ct_sha256": hashlib.sha256(ct).hexdigest(),
        "plain_sha256": hashlib.sha256(plaintext).hexdigest(),
    }


def open_sealed(
    key: bytes, ciphertext: bytes, entry: dict[str, Any], *, point_id: str, rel: str
) -> bytes:
    """解开并核对两个摘要；key 不对 / AAD 不符 / 密文被改 → 既有 500 密文错。"""
    try:
        if hashlib.sha256(ciphertext).hexdigest() != str(entry["ct_sha256"]):
            raise ValueError("ciphertext digest mismatch")
        nonce = base64.b64decode(str(entry["nonce"]), validate=True)
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, aad_for(point_id, rel))
    except Exception as exc:  # noqa: BLE001 - 任何解密失败统一转成既有 500 密文错
        raise CredentialDecryptError() from exc
    if hashlib.sha256(plaintext).hexdigest() != str(entry.get("plain_sha256") or ""):
        raise CredentialDecryptError()
    return plaintext
