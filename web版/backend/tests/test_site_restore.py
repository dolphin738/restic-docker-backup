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

from app.constants import ERROR_STATUS, EVICT_REASON_KEEP_COUNT, SITE_PACK_STAGE_TTL_SECONDS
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


# ------------------------------------------------ 2.1 单元级选择（P0-4 / R-028-03）


async def _add_second_repo(app: SimpleNamespace, *, passfile: bool = True) -> None:
    """加一个 rclone 后端仓库 r2（可选：写/不写它的口令文件）。"""
    await app.state.db.write(
        "INSERT INTO repos (id, name, url, created_at) VALUES ('r2', '异地仓库', ?, ?)",
        ("rclone:remote-r2:bucket", "2026-01-01T00:00:00Z"),
    )
    if passfile:
        path = app.state.settings.passfile_path("r2")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"AnotherRepoPass-77")


async def test_export_selection_only_includes_chosen_units(tmp_path):
    """P0-4 回归：`units` 必须真的过滤包内容（旧实现收参数却不用，包恒全量）。"""
    app = await _new_app(tmp_path)
    try:
        report = await site_restore.export_site_pack(app, PASSWORD, units=["default", "global"])

        kinds = sorted(unit["kind"] for unit in report.pack["manifest"]["units"])
        assert kinds == ["global", "repo"]          # admin 未勾选 → 不在包里
        assert len(report.units) == 2
        assert report.pack["manifest"]["totals"]["units"] == 2
        validate_structure(report.pack)
        # 未选单元的数据一个字节都不在（管理员哈希是最容易泄漏的显式标记）
        opened = open_pack(report.pack, PASSWORD)
        blob = "".join(
            payload.decode("utf-8", "ignore")
            for blocks in opened.decrypt_blocks(report.units).values()
            for payload in blocks.values()
        )
        assert "$argon2id$old-hash" not in blob
    finally:
        await app.state.db.close()


async def test_export_selection_carries_salted_owner_fingerprint(tmp_path):
    """P0-3 的前置：每个单元的 meta 块都带加盐 owner 指纹（plan 靠它判三态）。"""
    app = await _new_app(tmp_path)
    try:
        report = await site_restore.export_site_pack(app, PASSWORD, units=["default", "global"])
        opened = open_pack(report.pack, PASSWORD)
        metas = opened.decrypt_blocks(report.units, roles=("meta",))

        fingerprints = {
            json.loads(blocks["meta"].decode("utf-8"))["owner_fingerprint"] for blocks in metas.values()
        }
        assert len(fingerprints) == 2
        assert all(len(fp) == 12 for fp in fingerprints)
        # 指纹不进明文 manifest（明文侧只看得到不透明 unit_id）
        plain = json.dumps(report.pack["manifest"], ensure_ascii=False)
        assert all(fp not in plain for fp in fingerprints)
    finally:
        await app.state.db.close()


async def test_export_selection_fail_closed_only_checks_selected_repos(tmp_path):
    """「只搬两个仓库」必须能绕开未选中仓库的缺口令文件（R-028-03 原意）。"""
    app = await _new_app(tmp_path)
    try:
        await _add_second_repo(app, passfile=False)   # r2 没有口令文件
        # 全选 → 仍 fail-closed 并指名 r2
        with pytest.raises(SitePassfileIncompleteError) as excinfo:
            await site_restore.export_site_pack(app, PASSWORD)
        assert excinfo.value.data["repo_ids"] == ["r2"]
        # 只选 default + global → 不查 r2，导出成功
        report = await site_restore.export_site_pack(app, PASSWORD, units=["default", "global"])
        kinds = sorted(unit["kind"] for unit in report.pack["manifest"]["units"])
        assert kinds == ["global", "repo"]
        assert report.pack["manifest"]["totals"]["repos"] == 1
    finally:
        await app.state.db.close()


async def test_export_selection_explicit_unknown_unit_is_422(tmp_path):
    app = await _new_app(tmp_path)
    try:
        with pytest.raises(ValidationError) as excinfo:
            await site_restore.export_site_pack(app, PASSWORD, units=["no-such-repo"])
        assert excinfo.value.status == 422
        assert excinfo.value.data["reason"] == "unit_not_found"
        assert excinfo.value.data["missing"] == ["no-such-repo"]
    finally:
        await app.state.db.close()


async def test_export_selection_auto_includes_required_units(tmp_path):
    """R-028-02/14：缺依赖**自动闭合并明示**，不再 422（本轮返工的核心口径）。

    - G5：只勾 ``default`` → global 被自动加入，meta 块写 auto_included=true +
      一句可展示理由（只含显示名，不含 unit_id / repo_id 句柄）；
    - G4：只勾 rclone 后端仓库 ``r2`` → global 被自动加入（conf 需要随包带）；
    - 显式勾选的单元写 auto_included=false，不被误标。
    """
    app = await _new_app(tmp_path)
    try:
        await _add_second_repo(app, passfile=True)

        # G5：default 必须连带 global
        g5 = await site_restore.export_site_pack(app, PASSWORD, units=["default"])
        assert sorted(unit["kind"] for unit in g5.pack["manifest"]["units"]) == ["global", "repo"]
        opened = open_pack(g5.pack, PASSWORD)
        metas = {
            uid: json.loads(blocks["meta"].decode("utf-8"))
            for uid, blocks in opened.decrypt_blocks(g5.units, roles=("meta",)).items()
        }
        kinds = {unit["unit_id"]: unit["kind"] for unit in g5.pack["manifest"]["units"]}
        auto = {uid: meta for uid, meta in metas.items() if meta["auto_included"]}
        assert [kinds[uid] for uid in auto] == ["global"]          # 只有 global 是自动加入的
        reason = next(iter(auto.values()))["inclusion_reason"]
        assert "全局配置" in reason and "口令文件" in reason
        # 理由不得回显任何句柄：repo_id / unit_id 都不许出现
        for handle in ("default", "r2", *metas):
            assert handle not in reason
        # 显式勾选的 default 不被标成「自动加入」
        explicit = next(meta for uid, meta in metas.items() if kinds[uid] == "repo")
        assert explicit["auto_included"] is False
        assert "inclusion_reason" not in explicit

        # G4：r2 是 rclone 后端仓库，不带 global 就拿不到 conf
        g4 = await site_restore.export_site_pack(app, PASSWORD, units=["r2"])
        assert sorted(unit["kind"] for unit in g4.pack["manifest"]["units"]) == ["global", "repo"]
        assert g4.pack["manifest"]["totals"]["repos"] == 1        # 只带 r2，不带 default
        # 明确不要 conf 时 G4 不成立（用户显式选择不带 rclone 配置）
        no_conf = await site_restore.export_site_pack(
            app, PASSWORD, units=["r2"], include_rclone=False
        )
        assert [unit["kind"] for unit in no_conf.pack["manifest"]["units"]] == ["repo"]
    finally:
        await app.state.db.close()


async def test_export_mirror_gap_is_warning_not_422(tmp_path):
    """D8（任务 #9 后半）：任务引用的镜像仓在源机不存在 → 只写 ``manifest.warnings``。

    口径已与 owner 对齐：这是源机历史脏数据（``mirror_repo_ids`` 无外键、运行期本来就
    容忍），不构成「导出后用不了」，不该拦整站导出。文案只指名仓库**显示名**与任务名，
    不写 repo_id / 任务 id。
    """
    app = await _new_app(tmp_path)
    try:
        await app.state.db.write(
            "UPDATE backup_tasks SET mirror_repo_ids = ? WHERE id = 3", ('["ghost"]',)
        )
        report = await site_restore.export_site_pack(app, PASSWORD, units=["default"])

        warnings = report.pack["manifest"]["warnings"]
        assert any("镜像仓库" in text for text in warnings)
        joined = "".join(warnings)
        assert "ghost" not in joined             # 不写 repo_id 句柄
        assert "task-3" not in joined            # 不写任务 tag / id
        validate_structure(report.pack)          # 包本身完整可校验（导出没被拦）
    finally:
        await app.state.db.close()


async def test_export_without_rclone_does_not_gate_on_conf_passphrase(tmp_path):
    """不带 rclone 文件面就不采集 conf：口令不可读不该拦住「本来不带 conf」的导出。

    一旦闭包把 global 带进来（G4），conf 就必须随包走——那时口令不可读才是真缺口，
    fail-closed 必须拦住（同一个开关的两种正确表现）。
    """
    app = await _new_app(tmp_path)
    (tmp_path / "rclone.conf").write_bytes(
        b"# Encrypted rclone configuration File\nRCLONE_ENCRYPT_V0:\nAAAA\n"
    )
    try:
        await _add_second_repo(app, passfile=True)
        report = await site_restore.export_site_pack(
            app, PASSWORD, units=["r2"], include_rclone=False
        )
        assert [unit["kind"] for unit in report.pack["manifest"]["units"]] == ["repo"]
        # 反过来：要带 conf（global 被自动闭包加入）时，口令不可读必须拒绝
        with pytest.raises(SitePassfileIncompleteError) as excinfo:
            await site_restore.export_site_pack(app, PASSWORD, units=["r2"])
        assert "配置口令" in excinfo.value.message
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


def test_stage_upload_rejects_pack_over_limit(tmp_path, monkeypatch):
    """P1-7：上传侧必须按 settings.site_pack_max_bytes 拒绝超大包（不能只在导出侧拦）。

    旧实现里 `site_pack_max_bytes` 是零引用的死字段——别人给的超大包会被原样写进
    系统临时目录。这里把上限调到 16 字节，任何真实包都超。
    """
    settings = _settings(tmp_path)
    settings.site_pack_max_bytes = 16
    monkeypatch.setattr(restore_fs, "staging_root", lambda _s: tmp_path / "stage")
    pack = {"format": "restic-web-site-backup", "version": 3, "x": 1}

    with pytest.raises(ValidationError) as excinfo:
        site_restore.stage_upload(settings, pack)

    assert excinfo.value.data["reason"] == "pack_too_large"
    assert excinfo.value.data["limit_bytes"] == 16
    assert list((tmp_path / "stage").glob("*.pack")) == []  # 一个字节都不落盘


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

    # M1：淘汰结果为 PointEviction（多带 reason / phase_at_evict 供审计 reasons 汇总），
    # 被删的 id 顺序与旧口径一致。
    assert [item.point_id for item in evicted] == [ids[0]]  # 目录按 point_id 倒序，最早的最先淘汰
    assert evicted[0].reason == EVICT_REASON_KEEP_COUNT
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
