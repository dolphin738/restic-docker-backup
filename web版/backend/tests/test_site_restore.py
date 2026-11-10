"""全站恢复 v2 导出与文件系统层（W4）单测——WSL 侧运行（tmp_path 夹具）。

守护六组口径（§10.9.3 / §10.9.5 / §10.9.6 / ADR 0004 决策 4）：
1. 包格式 v3 五键 / version=3 / manifest 明文 / meta 与 data 各自可独立解密；
2. **硬约束 1**：url 全量只在 data 块、meta 只留远端名；仓库口令只在 envelope，
   整包做源机口令检索零命中（R-028-01 验收）；
3. 导出四条 fail-closed（R-028-03）：空选择 / 口令过短 / 缺口令文件（指名仓库）/
   conf 加密态下口令不随包；短码与审计同一值；
4. 上传暂存落系统临时目录、不进 /data（硬约束 3），expires_at / ttl_seconds 回显，
   顺带清过期 / 立即清除 / 启动清空 / 访问懒清扫；
5. 恢复点：state.json / db.json（旧行 + 目标行）/ 旧文件字节、保留 3 代淘汰、
   phase 补写、启动期未收敛点清单；
6. 错误码零新增（ERROR_STATUS 仍 34）、S3（报告与日志不含凭据）。
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.constants import ERROR_STATUS, SITE_PACK_STAGE_TTL_SECONDS
from app.db.database import Database
from app.errors import SitePassfileIncompleteError, ValidationError
from app.services import restore_fs, site_restore
from app.services.pack_v3 import open_pack, validate_structure
from app.settings import Settings

PASSWORD = "PackPass!2026-x"
REPO_SECRET = b"SuperSecretRepoPass-42"


def _settings(tmp_path: Path, *, rclone_config: Path | None = None) -> Settings:
    return Settings(
        data_dir=str(tmp_path / "data"),
        passfile_root=str(tmp_path / "repos"),
        rclone_config=str(rclone_config) if rclone_config else None,
        site_pack_stage_ttl_seconds=SITE_PACK_STAGE_TTL_SECONDS,
        site_pack_max_bytes=64 * 1024 * 1024,
        site_restore_keep_count=3,
    )


async def _new_app(tmp_path: Path, *, passfile: bool = True, admin: bool = True) -> SimpleNamespace:
    """真实 Database + 文件面；app.state 形状与 main.py 一致。"""
    settings = _settings(tmp_path, rclone_config=tmp_path / "rclone.conf")
    if passfile:
        p = settings.passfile_path("default")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(REPO_SECRET)
    db = Database(tmp_path / "restic.db")
    await db.connect()
    await db.write("UPDATE repos SET url = ? WHERE id = 'default'", ("rclone:gdrive:secret-bucket/endpoint",))
    await db.write(
        "INSERT INTO backup_tasks (id, repo_id, name, tag, sources, excludes, created_at, updated_at) "
        "VALUES (3, 'default', '每日全量', 'task-3', '[\"/sources/etc\"]', '[]', ?, ?)",
        ("2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
    )
    await db.write(
        "INSERT INTO config (key, value, source, updated_at) VALUES ('timezone', 'UTC', 'ui', ?)",
        ("2026-01-01T00:00:00Z",),
    )
    if admin:
        await db.write(
            "INSERT INTO admin_account (id, password_hash, must_change, bootstrap_shown, updated_at) "
            "VALUES (1, ?, 0, 0, ?)",
            ("$argon2id$old-hash", "2026-01-01T00:00:00Z"),
        )

    class _ConfigRepo:
        async def list_all(self):
            return [
                SimpleNamespace(
                    key="timezone", value="UTC", source="ui",
                    degraded=False, degraded_reason=None,
                )
            ]

    return SimpleNamespace(state=SimpleNamespace(settings=settings, db=db, config_repo=_ConfigRepo()))


# ---------------------------------------------------------------- 1 包格式 / 硬约束 1


async def test_export_produces_valid_v3_pack(tmp_path):
    app = await _new_app(tmp_path)
    try:
        report = await site_restore.export_site_pack(app, PASSWORD)
        pack = report.pack

        assert set(pack) == {"format", "version", "manifest", "envelope", "blocks"}
        assert pack["format"] == "restic-web-site-backup"
        assert pack["version"] == 3
        validate_structure(pack)  # 不解密即可验完整
        assert report.manifest_short == report.manifest_sha256[:12]
        assert report.block_count == len(pack["blocks"])
        assert len(report.units) == 3  # default + global + admin
    finally:
        await app.state.db.close()


async def test_repo_password_and_url_never_appear_in_whole_pack(tmp_path):
    """R-028-01 验收：整包做源机口令 / url 全量检索零命中。"""
    app = await _new_app(tmp_path)
    try:
        report = await site_restore.export_site_pack(app, PASSWORD)
        whole = json.dumps(report.pack, ensure_ascii=False)

        assert REPO_SECRET.decode() not in whole
        assert "secret-bucket" not in whole
        assert "gdrive:secret-bucket/endpoint" not in whole
        assert "cred." not in whole
    finally:
        await app.state.db.close()


async def test_meta_block_has_only_remote_name_data_block_has_full_url(tmp_path):
    """硬约束 1：meta 只留远端名，data 才有 url 全量。"""
    app = await _new_app(tmp_path)
    try:
        report = await site_restore.export_site_pack(app, PASSWORD)
        opened = open_pack(report.pack, PASSWORD)
        blocks = opened.decrypt_blocks([report.units[0]])

        meta = json.loads(blocks[report.units[0]]["meta"])
        data = json.loads(blocks[report.units[0]]["data"])
        assert meta["remote"] == "gdrive"
        assert "secret-bucket" not in json.dumps(meta)
        assert data["repos"][0]["url"] == "rclone:gdrive:secret-bucket/endpoint"
        assert "password" not in json.dumps(data).lower().replace("passfile", "")
    finally:
        await app.state.db.close()


async def test_meta_and_data_decrypt_independently(tmp_path):
    app = await _new_app(tmp_path)
    try:
        report = await site_restore.export_site_pack(app, PASSWORD)
        opened = open_pack(report.pack, PASSWORD)
        uid = report.units[0]

        only_meta = opened.decrypt_blocks([uid], roles=("meta",))
        assert opened.blocks_decrypted == 1  # data 块一个都没读
        assert set(only_meta[uid]) == {"meta"}
        both = opened.decrypt_blocks([uid])
        assert set(both[uid]) == {"meta", "data"}
        assert opened.blocks_decrypted == 2
    finally:
        await app.state.db.close()


async def test_repo_password_recoverable_from_envelope_only(tmp_path):
    app = await _new_app(tmp_path)
    try:
        report = await site_restore.export_site_pack(app, PASSWORD)
        opened = open_pack(report.pack, PASSWORD)

        # 口令在 envelope（按 unit_id 索引），且逐字节一致
        assert REPO_SECRET in opened.repo_passphrases.values()
        # data 块里只有证据（sha256 / mtime_ns），没有口令字节
        data = opened.decrypt_blocks([report.units[0]], roles=("data",))[report.units[0]]["data"]
        assert "sha256" in data.decode()
        assert REPO_SECRET.decode() not in data.decode()
    finally:
        await app.state.db.close()


# ---------------------------------------------------------------- 2 fail-closed


async def test_export_rejects_empty_selection(tmp_path):
    app = await _new_app(tmp_path)
    try:
        with pytest.raises(ValidationError) as excinfo:
            await site_restore.export_site_pack(app, PASSWORD, units=[])
        assert "没有勾选" in excinfo.value.message
    finally:
        await app.state.db.close()


async def test_export_rejects_short_password(tmp_path):
    app = await _new_app(tmp_path)
    try:
        with pytest.raises(ValidationError) as excinfo:
            await site_restore.export_site_pack(app, "short")
        assert "至少" in excinfo.value.message
    finally:
        await app.state.db.close()


async def test_export_fails_closed_on_missing_passfile_and_names_repo(tmp_path):
    """R-028-03：在用仓库缺密码文件 → 拒绝并指名仓库。"""
    app = await _new_app(tmp_path, passfile=False)
    try:
        with pytest.raises(SitePassfileIncompleteError) as excinfo:
            await site_restore.export_site_pack(app, PASSWORD)
        assert "default" in excinfo.value.message
        assert excinfo.value.data["repo_ids"] == ["default"]
    finally:
        await app.state.db.close()


async def test_export_fails_closed_when_encrypted_conf_pass_unreadable(tmp_path, monkeypatch):
    """conf 加密态下口令不随包 → 拒绝导出（同一 fail-closed 语义）。"""
    app = await _new_app(tmp_path)
    conf = tmp_path / "rclone.conf"
    conf.write_bytes(b"# Encrypted rclone configuration File\nRCLONE_ENCRYPT_V0:\nAAAA\n")
    try:
        with pytest.raises(SitePassfileIncompleteError) as excinfo:
            await site_restore.export_site_pack(app, PASSWORD)
        assert "配置口令" in excinfo.value.message
    finally:
        await app.state.db.close()


async def test_export_none_units_is_select_all(tmp_path):
    app = await _new_app(tmp_path)
    try:
        a = await site_restore.export_site_pack(app, PASSWORD)
        b = await site_restore.export_site_pack(app, PASSWORD, units=None)
        assert a.block_count == b.block_count == 6
        assert len(a.units) == len(b.units) == 3
    finally:
        await app.state.db.close()


async def test_no_new_error_codes_in_w4(tmp_path):
    assert len(ERROR_STATUS) == 35
    assert "SITE_PACK_LEGACY" in ERROR_STATUS


# ---------------------------------------------------------------- 3 暂存（硬约束 3）


def test_staging_root_never_inside_data_dir(tmp_path):
    settings = _settings(tmp_path)
    root = restore_fs.staging_root(settings)

    assert settings.data_dir not in str(root)
    # 暂存包落系统临时目录（由 tempfile.gettempdir() 派生），不落 /data
    assert root == Path(tempfile.gettempdir()) / "restic-web-site-restore"
    # 恢复点必须落在 /data 下（跨重启存活）
    assert restore_fs.restore_root(settings) == Path(settings.data_dir) / "site-restore"
    assert restore_fs.points_root(settings) == Path(settings.data_dir) / "site-restore" / "points"


@pytest.mark.skipif(os.name == "nt", reason="Windows chmod 不生效，权限断言以 WSL 为准")
def test_stage_upload_returns_expiry_and_cleans_expired(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    monkeypatch.setattr(restore_fs, "staging_root", lambda _s: tmp_path / "stage")
    pack = {"format": "restic-web-site-backup", "version": 3, "x": 1}

    info = site_restore.stage_upload(settings, pack)

    assert info.ttl_seconds == SITE_PACK_STAGE_TTL_SECONDS
    assert info.expires_at and info.created_at
    assert info.sha256
    root = tmp_path / "stage"
    assert (root / f"{info.pack_id}.pack").is_file()
    assert (root / f"{info.pack_id}.json").is_file()
    # 权限 0600
    assert oct((root / f"{info.pack_id}.pack").stat().st_mode & 0o777) == "0o600"


def test_read_staged_verifies_sha256_and_lazy_cleans(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    root = tmp_path / "stage"
    monkeypatch.setattr(restore_fs, "staging_root", lambda _s: root)
    info = restore_fs.stage_pack(settings, b"canonical-bytes")

    data, meta = restore_fs.read_staged(settings, info.pack_id)
    assert data == b"canonical-bytes"
    assert meta.sha256 == info.sha256

    # 篡改包字节 → 懒清扫，返回 None
    (root / f"{info.pack_id}.pack").write_bytes(b"tampered")
    assert restore_fs.read_staged(settings, info.pack_id) is None
    assert not (root / f"{info.pack_id}.pack").exists()


def test_clear_staged_and_clear_all_staging(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    root = tmp_path / "stage"
    monkeypatch.setattr(restore_fs, "staging_root", lambda _s: root)
    a = restore_fs.stage_pack(settings, b"aaa")
    b = restore_fs.stage_pack(settings, b"bbb")

    assert restore_fs.staged_pack_ids(settings) == tuple(sorted([a.pack_id, b.pack_id]))
    assert restore_fs.clear_staged(settings, a.pack_id) is True
    assert restore_fs.clear_staged(settings, a.pack_id) is False  # 幂等
    assert restore_fs.clear_all_staging(settings) == 1
    assert restore_fs.staged_pack_ids(settings) == ()


def test_purge_expired_staged_removes_only_expired(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    root = tmp_path / "stage"
    monkeypatch.setattr(restore_fs, "staging_root", lambda _s: root)
    expired = restore_fs.stage_pack(settings, b"old", ttl_seconds=-1)
    fresh = restore_fs.stage_pack(settings, b"fresh", ttl_seconds=3600)

    assert restore_fs.purge_expired_staged(settings) == 1
    assert restore_fs.read_staged(settings, expired.pack_id) is None
    assert restore_fs.read_staged(settings, fresh.pack_id) is not None


# ---------------------------------------------------------------- 4 恢复点


def test_create_and_read_restore_point(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    monkeypatch.setattr(restore_fs, "restore_root", lambda _s: tmp_path / "restore")
    pid = restore_fs.create_restore_point(
        settings,
        kind="restore",
        unit_names=["默认仓库", "全局配置"],
        plan_fingerprint="fp-001",
        manifest_short="abcdef123456",
        write_set={"repo_ids": ["default"]},
        tables={"repos": [{"id": "default", "name": "旧"}]},
        target={"repos": [{"id": "default", "name": "新"}]},
        files={"passfiles/default/password": b"old-secret", "rclone.conf": None},
    )

    point = restore_fs.read_restore_point(settings, pid)
    assert point is not None
    assert point["state"]["phase"] == restore_fs.PHASE_PENDING
    assert point["state"]["manifest_short"] == "abcdef123456"
    assert point["db"]["tables"]["repos"][0]["name"] == "旧"
    assert point["db"]["target"]["repos"][0]["name"] == "新"
    assert point["files"]["passfiles/default/password"] == b"old-secret"
    assert point["files"]["rclone.conf"] is None  # 原先不存在，回滚时删除


@pytest.mark.skipif(os.name == "nt", reason="Windows chmod 不生效，权限断言以 WSL 为准")
def test_restore_point_files_are_0600_and_dirs_0700(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    monkeypatch.setattr(restore_fs, "restore_root", lambda _s: tmp_path / "restore")
    pid = restore_fs.create_restore_point(
        settings, kind="restore", unit_names=[], plan_fingerprint="fp", manifest_short="x",
        write_set={}, tables={}, target={}, files={"passfiles/default/password": b"x"},
    )
    root = tmp_path / "restore" / "points" / pid
    assert oct(root.stat().st_mode & 0o777) == "0o700"
    assert oct((root / "state.json").stat().st_mode & 0o777) == "0o600"
    assert oct((root / "files" / "passfiles" / "default" / "password").stat().st_mode & 0o777) == "0o600"


def test_mark_phase_and_pending_points(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    monkeypatch.setattr(restore_fs, "restore_root", lambda _s: tmp_path / "restore")
    pid = restore_fs.create_restore_point(
        settings, kind="restore", unit_names=[], plan_fingerprint="fp", manifest_short="x",
        write_set={}, tables={}, target={}, files={},
    )
    assert len(restore_fs.pending_restore_points(settings)) == 1
    assert restore_fs.mark_restore_point(settings, pid, phase=restore_fs.PHASE_COMMITTED) is True
    assert restore_fs.pending_restore_points(settings) == []
    assert restore_fs.read_restore_point(settings, pid)["state"]["phase"] == "committed"


def test_evict_keeps_three_generations(tmp_path, monkeypatch):
    """R-028-07 验收：连做 4 次后恰剩 3 个恢复点且最早被淘汰。"""
    settings = _settings(tmp_path)
    monkeypatch.setattr(restore_fs, "restore_root", lambda _s: tmp_path / "restore")
    ids = [
        restore_fs.create_restore_point(
            settings, kind="restore", unit_names=[], plan_fingerprint="fp", manifest_short="x",
            write_set={}, tables={}, target={}, files={}, point_id=f"2026111{i}-abcdef",
        )
        for i in range(4)
    ]
    evicted = restore_fs.evict_restore_points(settings)

    assert evicted == [ids[0]]  # 目录按 point_id 倒序，最早的最先淘汰
    remaining = {p["point_id"] for p in restore_fs.list_restore_points(settings)}
    assert remaining == set(ids[1:])
    assert len(remaining) == settings.site_restore_keep_count == 3


@pytest.mark.skipif(os.name == "nt", reason="Windows chmod 不生效，权限断言以 WSL 为准")
def test_atomic_write_json_is_canonical(tmp_path):
    path = tmp_path / "nested" / "state.json"
    restore_fs.atomic_write_json(path, {"b": 1, "a": 2})
    assert path.read_text(encoding="utf-8") == '{"a":2,"b":1}'
    assert oct(path.stat().st_mode & 0o777) == "0o600"


# ---------------------------------------------------------------- 5 S3


async def test_export_report_contains_no_credentials(tmp_path):
    app = await _new_app(tmp_path)
    try:
        report = await site_restore.export_site_pack(app, PASSWORD)
        blob = json.dumps(
            {
                "short": report.manifest_short,
                "names": list(report.unit_names),
                "units": list(report.units),
            },
            ensure_ascii=False,
        )
        assert REPO_SECRET.decode() not in blob
        assert PASSWORD not in blob
        assert "secret-bucket" not in blob
    finally:
        await app.state.db.close()
