"""批次 4 `S1-1`：恢复点 `files/` 密文落盘（核查报告 §9.6 判据 1–7）。

反向断言是重点：零明文命中**且**密文确实存在（避免「什么都没写」算通过）、
key 缺失报错**且**不重建、跨点搬运密文必须失败、老明文点仍可读。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from _test_helpers import make_site_settings

from app.errors import CredentialDecryptError, CredentialKeyUnavailableError
from app.services import restore_fs
from app.services import site_restore_key as point_key

SECRET = b"SuperSecretRepoPass-42-NEVER-IN-PLAINTEXT"
CONF = b"[gdrive]\ntype = drive\ntoken = another-secret\n"
FILES = {"default/password": SECRET, "rclone.conf": CONF, "absent.bin": None}


def _settings(tmp_path: Path):
    # 该文件只测 restore_fs 纯函数，Settings 的派生属性用不上，沿用 SimpleNamespace 形态。
    s = make_site_settings(tmp_path)
    return SimpleNamespace(
        data_dir=s.data_dir,
        passfile_root=s.passfile_root,
        site_restore_keep_count=s.site_restore_keep_count,
    )


def _create(settings, pid: str = "p1") -> str:
    return restore_fs.create_restore_point(
        settings,
        kind="site.apply",
        unit_names=["默认仓库"],
        plan_fingerprint="fp-1",
        manifest_short="ab12cd34ef56",
        write_set={},
        tables={},
        target={},
        files=FILES,
        point_id=pid,
    )


def _point_root(settings, pid: str) -> Path:
    return restore_fs.points_root(settings) / pid


def test_new_point_writes_ciphertext_only_and_tags_both_manifests(tmp_path):
    """判据 1：密文文件确实存在，且整个恢复点目录里搜不到明文哨兵。"""
    settings = _settings(tmp_path)
    pid = _create(settings)
    root = _point_root(settings, pid)
    blobs = [p.read_bytes() for p in (root / "files").rglob("*") if p.is_file()]

    assert len(blobs) == 2, f"应有两个密文文件（absent.bin 不落盘），实际 {len(blobs)}"
    assert all(len(blob) > 0 for blob in blobs)  # 双向：不是「什么都没写」
    for needle in (SECRET, CONF):
        assert all(needle not in blob for blob in blobs)
        assert needle not in (root / "state.json").read_bytes()
        assert needle not in (root / "file_manifest.json").read_bytes()

    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    manifest = json.loads((root / "file_manifest.json").read_text(encoding="utf-8"))
    assert state["files_enc"] == point_key.ENC_TAG
    assert manifest["files_enc"] == point_key.ENC_TAG
    for entry in manifest["files"]:
        if entry["existed"]:
            assert {"nonce", "ct_sha256", "plain_sha256"} <= set(entry)


def test_read_restores_byte_identical_content(tmp_path):
    """判据 2：解密后与原始字节逐字一致（回滚的字节一致性断言）。"""
    settings = _settings(tmp_path)
    pid = _create(settings)
    point = restore_fs.read_restore_point(settings, pid)

    assert point is not None
    assert point["files"]["default/password"] == SECRET
    assert point["files"]["rclone.conf"] == CONF
    assert point["files"]["absent.bin"] is None
    # 索引里的 plain_sha256 必须与还原结果一致（不是只写不校）。
    import hashlib

    manifest = json.loads((_point_root(settings, pid) / "file_manifest.json").read_text(encoding="utf-8"))
    for entry in manifest["files"]:
        if entry["existed"]:
            assert entry["plain_sha256"] == hashlib.sha256(point["files"][entry["rel"]]).hexdigest()


def test_legacy_plaintext_point_is_readable_without_key(tmp_path):
    """判据 3：无 files_enc 的老点按明文只读兼容，且不触发 key 创建。"""
    settings = _settings(tmp_path)
    root = _point_root(settings, "legacy")
    (root / "files").mkdir(parents=True, exist_ok=True)
    (root / "files" / "password").write_bytes(SECRET)
    (root / "state.json").write_text(json.dumps({"phase": "committed"}), encoding="utf-8")
    (root / "db.json").write_text("{}", encoding="utf-8")
    (root / "file_manifest.json").write_text(
        json.dumps({"files": [{"rel": "password", "existed": True, "sha256": "x"}]}),
        encoding="utf-8",
    )

    point = restore_fs.read_restore_point(settings, "legacy")
    assert point is not None
    assert point["files"]["password"] == SECRET
    assert not point_key.key_path(settings).exists()  # 兼容路径不碰密钥


def test_key_is_created_once_and_never_overwritten(tmp_path):
    """判据 5：多代恢复点共用同一把 key，后写绝不覆盖先写。"""
    settings = _settings(tmp_path)
    _create(settings, "p1")
    first = point_key.key_path(settings).read_bytes()
    assert len(first) == point_key.KEY_BYTES
    _create(settings, "p2")
    assert point_key.key_path(settings).read_bytes() == first


def test_missing_key_raises_and_never_recreates(tmp_path):
    """判据 6：key 丢了必须报错；静默重建 = 全部历史点永久不可读。"""
    settings = _settings(tmp_path)
    _create(settings)
    key = point_key.key_path(settings)
    key.unlink()

    with pytest.raises(CredentialKeyUnavailableError):
        restore_fs.read_restore_point(settings, "p1")
    assert not key.exists()


def test_aad_binds_point_id_and_relative_path(tmp_path):
    """判据 7：跨点搬运 / 同点换文件名都必须解密失败，不得静默成功。"""
    settings = _settings(tmp_path)
    _create(settings)
    key = point_key.load_key(settings)
    ciphertext, entry = point_key.seal(key, SECRET, point_id="p1", rel="default/password")

    assert point_key.open_sealed(key, ciphertext, entry, point_id="p1", rel="default/password") == SECRET
    with pytest.raises(CredentialDecryptError):
        point_key.open_sealed(key, ciphertext, entry, point_id="p2", rel="default/password")
    with pytest.raises(CredentialDecryptError):
        point_key.open_sealed(key, ciphertext, entry, point_id="p1", rel="default/other")
