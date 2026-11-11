"""批次 4 `S1-7`：恢复点 `db.json` 整块 AEAD 加密（残留明文凭据）。

为什么要单独一组用例（核查报告 §9.6 续）：`files/` 由 S1-1 加密后，`db.json` 仍是明文，
而它的 `target["config"]` 正是**包内 data 块解出的明文配置行**（含 `cred.*` 明文值）、
`target["admin_account"]` 含口令哈希——明文 db.json 等于把凭据副本留在 `/data`。

判据：
1. 含真实敏感键的恢复点，整点目录（`db.json` / `state.json` / `file_manifest.json` /
   `files/`）对明文哨兵 **零命中**，且 `db.json` 确实不是 JSON（双向：不是「什么都没写」）；
2. `read_restore_point` 解密后与写入内容**结构完全一致**；
3. 老明文点（无 `db_enc`）只读兼容、rollback 可跑通；
4. 密文篡改 / 缺索引 / 缺 key 分别落既有 500 / None / 422，错误码不新增。

全部用**真 Database + 真 key**，不用替身（替身抓不住「落盘形态」这类缺陷）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.db.database import Database
from app.db.repositories.config_repo import ConfigRepo
from app.db.repositories.restore_repo import RestoreRepo, WriteSet
from app.errors import CredentialDecryptError, CredentialKeyUnavailableError
from app.services import restore_fs
from app.services import site_restore_key as point_key
from app.services.crypto import CredentialCrypto, EncryptionState
from app.settings import Settings
from app.utils.time import utc_iso

SECRET_KEY = "cred.default.aws_secret_access_key"
PLAINTEXT = "AKIA-S1-7-NEVER-IN-PLAINTEXT-9f3c"
ADMIN_HASH = "$argon2id$v=19$m=65536,t=3,p=4$admin-hash-S1-7"


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=str(tmp_path / "data"),
        passfile_root=str(tmp_path / "repos"),
        rclone_config=str(tmp_path / "rclone.conf"),
        site_restore_keep_count=3,
    )


async def _real_point(tmp_path: Path) -> tuple[Settings, str, dict, dict]:
    """真库取旧行 + 真加密写一条敏感键，建一代恢复点；返回 (settings, pid, tables, target)。"""
    settings = _settings(tmp_path)
    passfile = settings.passfile_path("default")
    passfile.parent.mkdir(parents=True, exist_ok=True)
    passfile.write_text("repo-password-for-db-crypto", encoding="utf-8")
    db = Database(tmp_path / "restore.db")
    await db.connect()
    try:
        crypto = CredentialCrypto(settings)
        config_repo = ConfigRepo(db, encryption=EncryptionState(crypto, enabled=True))
        await config_repo.set(SECRET_KEY, PLAINTEXT)
        await db.write(
            "INSERT INTO admin_account (id, password_hash, must_change, bootstrap_shown, updated_at) "
            "VALUES (1, ?, 0, 0, ?)",
            (ADMIN_HASH, utc_iso()),
        )
        write_set = WriteSet(repo_ids=(), config_keys=(SECRET_KEY,), admin=True)
        tables = await RestoreRepo(db).snapshot_write_set(write_set)
        # 包内形态（导出时已解密）：target 就是 apply 要写进去的明文行
        target = {
            "repos": [],
            "backup_tasks": [],
            "config": [
                {"key": SECRET_KEY, "value": PLAINTEXT, "source": "ui", "updated_at": utc_iso()}
            ],
            "admin_account": [{"password_hash": ADMIN_HASH, "must_change": 0}],
        }
        pid = restore_fs.create_restore_point(
            settings,
            kind="restore",
            unit_names=["默认仓库"],
            plan_fingerprint="fp-s1-7",
            manifest_short="abc123def456",
            write_set=json.loads(write_set.as_json()),
            tables=tables,
            target=target,
            files={},
        )
        return settings, pid, tables, target
    finally:
        await db.close()


def _all_bytes(root: Path) -> list[bytes]:
    return [path.read_bytes() for path in root.rglob("*") if path.is_file()]


@pytest.mark.asyncio
async def test_point_directory_contains_no_plaintext_credentials(tmp_path):
    """判据 1：明文哨兵在整点目录零命中；db.json 确实是密文（不是 JSON）。"""
    settings, pid, _tables, target = await _real_point(tmp_path)
    root = restore_fs.points_root(settings) / pid

    blobs = _all_bytes(root)
    assert blobs, "恢复点目录为空——反向断言不能靠「什么都没写」通过"
    for needle in (PLAINTEXT.encode(), ADMIN_HASH.encode()):
        hits = [blob for blob in blobs if needle in blob]
        assert hits == [], f"恢复点目录仍残留明文（{needle[:24]!r}），命中 {len(hits)} 个文件"
    # grep -a 等价面：整个点目录拼起来也没有
    assert PLAINTEXT.encode() not in b"".join(blobs)

    raw_db = (root / "db.json").read_bytes()
    assert raw_db and PLAINTEXT.encode() not in raw_db
    with pytest.raises(ValueError):
        json.loads(raw_db.decode("utf-8", "strict"))  # 不是 JSON = 真的加密了

    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    assert state["db_enc"] == point_key.ENC_TAG
    assert {"nonce", "ct_sha256", "plain_sha256"} <= set(state["db_seal"])
    assert state["files_enc"] == point_key.ENC_TAG  # S1-1 标记保持原样字符串

    point = restore_fs.read_restore_point(settings, pid)
    assert point is not None
    assert point["db"]["target"] == target


@pytest.mark.asyncio
async def test_read_restore_point_decrypts_db_structurally_identical(tmp_path):
    """判据 2：解密后 tables / target 与写入内容结构完全一致（回滚/收敛的输入面）。"""
    settings, pid, tables, target = await _real_point(tmp_path)

    point = restore_fs.read_restore_point(settings, pid)

    assert point is not None
    assert point["db"]["tables"] == tables
    assert point["db"]["target"] == target
    assert point["db"]["target"]["config"][0]["value"] == PLAINTEXT


@pytest.mark.asyncio
async def test_legacy_plaintext_db_point_still_readable(tmp_path):
    """判据 3a：无 db_enc 的老点（明文 db.json）只读兼容，不要求 key 迁移。"""
    settings, pid, tables, target = await _real_point(tmp_path)
    root = restore_fs.points_root(settings) / pid

    # 手工降级成老形态：db.json 明文 + 去掉两个 S1-7 标记（files_enc 保持不动）
    plain = json.dumps(
        {"tables": tables, "target": target}, ensure_ascii=False, sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    (root / "db.json").write_bytes(plain)
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    state.pop("db_enc")
    state.pop("db_seal")
    (root / "state.json").write_text(json.dumps(state), encoding="utf-8")

    point = restore_fs.read_restore_point(settings, pid)

    assert point is not None
    assert point["db"]["target"] == target


@pytest.mark.asyncio
async def test_tampered_ciphertext_and_missing_seal_and_missing_key(tmp_path):
    """判据 4：篡改 → 500 密文错；缺索引 → None（结构损坏）；缺 key → 422。"""
    settings, pid, _tables, _target = await _real_point(tmp_path)
    root = restore_fs.points_root(settings) / pid
    good = (root / "db.json").read_bytes()

    # ① 篡改一位 → 既有 500 密文错，绝不静默
    tampered = bytearray(good)
    tampered[0] ^= 0xFF
    (root / "db.json").write_bytes(bytes(tampered))
    with pytest.raises(CredentialDecryptError):
        restore_fs.read_restore_point(settings, pid)
    (root / "db.json").write_bytes(good)

    # ② 标记在、索引没了 → 结构损坏 = None（既不解密也不当明文读）
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    state_backup = dict(state)
    state.pop("db_seal")
    (root / "state.json").write_text(json.dumps(state), encoding="utf-8")
    assert restore_fs.read_restore_point(settings, pid) is None

    # ③ key 缺失 → 既有 422，且绝不重建
    state = dict(state_backup)
    (root / "state.json").write_text(json.dumps(state), encoding="utf-8")
    key_file = point_key.key_path(settings)
    key_file.unlink()
    with pytest.raises(CredentialKeyUnavailableError):
        restore_fs.read_restore_point(settings, pid)
    assert not key_file.exists()
