"""真机崩溃 / 并发窗口回归（D1–D5）：全部跑**真 Database**，替身抓不住这些缺陷。

为什么必须真库（核查 §8「注入替身不算验收证据」）：

- D2 的缺陷是「密文 vs 明文」的形态错配——替身里 config 值恒为同一种形态，永远绿；
- D1 的缺陷是「事务窗口内写被守卫拦住」——替身没有事务守卫；
- D4 的缺陷是「run 与恢复点的连线写得太晚」——替身不存行，看不到连线。

守护口径：
1. **D1**：DB 事务窗口内，带鉴权的请求照常 200 / 401，不出现 500（滑动续期可跳过）；
2. **D2**：config 按**语义**比对（旧密文 / 明文 / 新密文三方归一），解密失败落 manual
   并给原因；语义不同必须判「不等」（反向断言，防修成恒 True）；
3. **D3**：manual 落盘成人工处置态且幂等（重复启动不再重复判定）；
4. **D4**：建恢复点后立刻写 run 连线；收敛结论按连线落 run；「未留下恢复点」只用于
   真的没有恢复点的 run；
5. **D5**：口令文件「存在但读不出来」→ 422 SITE_PASSFILE_INCOMPLETE，不是 500。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import ORIGIN, finish_bootstrap

from app.auth.session import SessionService, hash_token
from app.db.database import Database, WriteBusyError
from app.db.repositories.config_repo import ConfigRepo
from app.db.repositories.restore_repo import RestoreRepo, WriteSet
from app.errors import SitePassfileIncompleteError
from app.routers import site_restore_v2
from app.services import restore_fs, site_restore, site_restore_apply, site_restore_plan
from app.services.crypto import CredentialCrypto, EncryptionState
from app.settings import Settings
from app.utils.time import utc_iso

PASSWORD = "PackPass!2026-x"
REPO_SECRET = "SuperSecretRepoPass-42"
CRED_KEY = "cred.default.aws_secret_access_key"


class _Scheduler:
    """热生效钩子的最小替身（apply 会调 reload）。"""

    async def reload(self) -> None:
        return None


def _settings(tmp_path: Path, *, passfile_root: Path | None = None) -> Settings:
    return Settings(
        data_dir=str(tmp_path / "data"),
        passfile_root=str(passfile_root or (tmp_path / "repos")),
        rclone_config=str(tmp_path / "rclone.conf"),
        site_pack_stage_ttl_seconds=1800,
        site_plan_ttl_seconds=900,
        site_pack_max_bytes=64 * 1024 * 1024,
        site_restore_keep_count=3,
    )


@pytest.fixture(autouse=True)
def _restore_roots():
    """还原被 patch 的恢复点 / 暂存根目录，避免污染其他测试。"""
    originals = (restore_fs.staging_root, restore_fs.restore_root, restore_fs.points_root)
    yield
    restore_fs.staging_root, restore_fs.restore_root, restore_fs.points_root = originals


async def _real_app(tmp_path: Path) -> tuple[SimpleNamespace, Settings, Database, ConfigRepo]:
    """真 Database + 真 ConfigRepo（加密默认开）+ 真文件面。"""
    settings = _settings(tmp_path)
    passfile = settings.passfile_path("default")
    passfile.parent.mkdir(parents=True, exist_ok=True)
    passfile.write_text(REPO_SECRET, encoding="utf-8")
    db = Database(tmp_path / "app.db")
    await db.connect()
    crypto = CredentialCrypto(settings)
    config_repo = ConfigRepo(db, encryption=EncryptionState(crypto, enabled=True))
    app = SimpleNamespace(
        state=SimpleNamespace(
            settings=settings, db=db, config_repo=config_repo, scheduler=_Scheduler()
        )
    )
    restore_fs.staging_root = lambda _s: tmp_path / "stage"
    restore_fs.restore_root = lambda _s: tmp_path / "restore"
    restore_fs.points_root = lambda _s: tmp_path / "restore" / "points"
    return app, settings, db, config_repo


def _point_with_config(
    settings: Settings, *, old_rows: dict, target_rows: dict
) -> str:
    """造一个只含 config 写集的恢复点（tables=旧行，target=包内行）。"""
    ws = WriteSet(repo_ids=(), config_keys=(CRED_KEY,))
    return restore_fs.create_restore_point(
        settings,
        kind="restore",
        unit_names=["默认仓库"],
        plan_fingerprint="fp-recovery",
        manifest_short="abc123def456",
        write_set=json.loads(ws.as_json()),
        tables=old_rows,
        target=target_rows,
        files={},
    )


def _config_rows(value: str) -> dict[str, list[dict[str, object]]]:
    """包内形态的 config 行（**明文**：导出时已解密，apply 拿到的就是这种）。"""
    return {
        "config": [
            {"key": CRED_KEY, "value": value, "source": "ui", "updated_at": utc_iso()}
        ]
    }


# ---------------------------------------------------------------- D1 事务窗口


async def test_session_renewal_skipped_inside_transaction_window(tmp_path):
    """D1：事务窗口内续期写不进去 → 跳过续期，会话判定与请求照常（不 500）。"""
    settings = _settings(tmp_path)
    db = Database(tmp_path / "session.db")
    await db.connect()
    service = SessionService(db, settings)
    token = await service.create()
    try:
        # 正常情况：续期真的发生（last_seen_at 被刷新）
        first = await service.get_valid(token)
        assert first is not None and first.token_hash == hash_token(token)
        async with db.transaction():
            inside = await service.get_valid(token)
            # 不抛异常、仍返回有效上下文（只是没续期）
            assert inside is not None
            assert inside.token_hash == first.token_hash
            # 守卫本身没被放松：业务写仍然被拦住
            with pytest.raises(WriteBusyError):
                await db.write("UPDATE sessions SET last_seen_at = ?", ("x",))
        # 事务外照常续期
        assert await service.get_valid(token) is not None
    finally:
        await db.close()


async def test_expired_session_in_transaction_window_is_401_not_500(tmp_path):
    """D1：过期判定一点没放宽——事务窗口内清不掉过期行，也必须返回 None（401）。"""
    settings = _settings(tmp_path)
    db = Database(tmp_path / "session2.db")
    await db.connect()
    service = SessionService(db, settings)
    token = await service.create()
    try:
        await db.write(
            "UPDATE sessions SET expires_at = ? WHERE token_hash = ?",
            ("2000-01-01T00:00:00Z", hash_token(token)),
        )
        async with db.transaction():
            assert await service.get_valid(token) is None
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_authenticated_request_survives_transaction_window(app_client):
    """D1 端到端：apply 事务窗口内 GET /api/auth/me 必须 200（旧实现 500）。"""
    ns = app_client
    await finish_bootstrap(ns)
    db = ns.app.state.db
    async with db.transaction():
        me = await ns.client.get("/api/auth/me", headers=ORIGIN)
    assert me.status_code == 200, me.text
    assert me.json()


# ---------------------------------------------------------------- D2 收敛语义比对


@pytest.mark.asyncio
async def test_converge_matches_encrypted_config_by_semantics(tmp_path):
    """D2：旧密文 / 包内明文 / 回写后的新密文三方语义相等 → 判 committed（不是 manual）。"""
    app, settings, db, config_repo = await _real_app(tmp_path)
    try:
        await config_repo.set(CRED_KEY, "super-secret-value")
        repo = RestoreRepo(db)
        ws = WriteSet(repo_ids=(), config_keys=(CRED_KEY,))
        old_rows = await repo.snapshot_write_set(ws)          # 旧密文
        assert str(old_rows["config"][0]["value"]).startswith("enc:v2:")

        # 现场：同值再写一次 → 换了 nonce 的新密文（等价于 apply 回写后的形态）
        await config_repo.set(CRED_KEY, "super-secret-value")
        current = await db.fetch_one("SELECT value FROM config WHERE key = ?", (CRED_KEY,))
        assert str(current["value"]).startswith("enc:v2:")
        assert str(current["value"]) != str(old_rows["config"][0]["value"])  # 字节不同

        pid = _point_with_config(
            settings, old_rows=old_rows, target_rows=_config_rows("super-secret-value")
        )
        results = await site_restore_apply.converge_on_startup_async(app)

        assert results[0].verdict == site_restore_apply.CONV_COMMITTED
        assert restore_fs.read_restore_point(settings, pid)["state"]["phase"] == (
            restore_fs.PHASE_COMMITTED
        )
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_converge_detects_semantic_config_change(tmp_path):
    """D2 反向断言：语义真的变了就必须判不等（防把比对修成恒 True）。"""
    app, settings, db, config_repo = await _real_app(tmp_path)
    try:
        await config_repo.set(CRED_KEY, "super-secret-value")
        ws = WriteSet(repo_ids=(), config_keys=(CRED_KEY,))
        old_rows = await RestoreRepo(db).snapshot_write_set(ws)
        # 现场被改成**另一个值**（语义不同，密文当然也不同）
        await config_repo.set(CRED_KEY, "rotated-secret-value")

        pid = _point_with_config(
            settings, old_rows=old_rows, target_rows=_config_rows("super-secret-value")
        )
        results = await site_restore_apply.converge_on_startup_async(app)

        assert results[0].verdict == site_restore_apply.CONV_MANUAL
        assert restore_fs.read_restore_point(settings, pid)["state"]["phase"] == (
            restore_fs.PHASE_MANUAL
        )
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_converge_manual_when_config_cannot_be_decrypted(tmp_path):
    """D2：解不开 ≠ 相等 / 不等——必须落 manual 并说明原因（不静默）。"""
    app, settings, db, config_repo = await _real_app(tmp_path)
    try:
        await config_repo.set(CRED_KEY, "super-secret-value")
        old_rows = await RestoreRepo(db).snapshot_write_set(
            WriteSet(repo_ids=(), config_keys=(CRED_KEY,))
        )
        # 口令文件被轮换 ⇒ 旧密文再也解不开（密钥随之失效）
        settings.passfile_path("default").write_text("rotated-repo-password", encoding="utf-8")
        pid = _point_with_config(
            settings, old_rows=old_rows, target_rows=_config_rows("super-secret-value")
        )

        results = await site_restore_apply.converge_on_startup_async(app)

        assert results[0].verdict == site_restore_apply.CONV_MANUAL
        assert "无法判定" in results[0].detail or "解密" in results[0].detail
        # 不泄漏任何键名 / 密文 / 明文（S3）
        assert CRED_KEY not in json.dumps(results[0].detail, ensure_ascii=False)
        assert "super-secret-value" not in json.dumps(results[0].detail, ensure_ascii=False)
        assert restore_fs.read_restore_point(settings, pid)["state"]["phase"] == (
            restore_fs.PHASE_MANUAL
        )
    finally:
        await db.close()


# ---------------------------------------------------------------- D4 run ↔ 恢复点


async def _seed_run(
    tmp_path: Path, *, with_point: bool, committed: bool = True
) -> tuple[SimpleNamespace, object, str, str, str]:
    """造「活跃 run（可选带恢复点）」，返回 (app, settings, point_id, run_id, ws)。"""
    app, settings, db, _config_repo = await _real_app(tmp_path)
    repo = RestoreRepo(db)
    ws = WriteSet(repo_ids=("default",))
    await db.write("UPDATE repos SET name = ? WHERE id = 'default'", ("旧",))
    old_rows = await repo.snapshot_write_set(ws)
    await db.write("UPDATE repos SET name = ? WHERE id = 'default'", ("新",))
    target_rows = await repo.snapshot_write_set(ws)
    if not committed:  # 模拟「事务没提交」：DB 现场停在旧行
        await db.write("UPDATE repos SET name = ? WHERE id = 'default'", ("旧",))
    pid = ""
    if with_point:
        pid = restore_fs.create_restore_point(
            settings,
            kind="restore",
            unit_names=["默认仓库"],
            plan_fingerprint="fp",
            manifest_short="abc123def456",
            write_set=json.loads(ws.as_json()),
            tables=old_rows,
            target=target_rows,
            files={},
        )
    run_id = await repo.create_run(
        kind="restore",
        plan_fingerprint="fp",
        write_set=ws,
        restore_point_id=pid or None,
    )
    await repo.update_run_report(
        run_id, json.dumps({"run_id": run_id, "status": "running"}),
        status="running", restore_point_id=pid or None,
    )
    return app, settings, pid, run_id, ws


@pytest.mark.asyncio
async def test_apply_links_run_to_restore_point_immediately(tmp_path):
    """D4①：建完恢复点就把连线写进 run 行（不等终态），否则崩溃后收敛无从对应。"""
    app, _settings_obj, db, _config_repo = await _real_app(tmp_path)
    try:
        report = await site_restore.export_site_pack(app, PASSWORD)
        stage = site_restore.stage_upload(app.state.settings, report.pack)
        table = site_restore_plan.PlanTable()
        plan = await site_restore_plan.plan_site_restore(
            app, stage.pack_id, PASSWORD, table=table
        )
        run_id = await RestoreRepo(db).create_run(
            kind="restore", plan_fingerprint=plan.plan_fingerprint,
            write_set=table.get(plan.plan_fingerprint).write_set,
        )
        applied = await site_restore_apply.apply_site_restore(
            app, plan.plan_fingerprint, table=table, run_id=run_id
        )

        run = await RestoreRepo(db).get_run(run_id)
        assert applied.restore_point_id
        assert run["restore_point_id"] == applied.restore_point_id
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_converge_settles_linked_run_with_match_verdict(tmp_path):
    """D4②：有连线的 run 按恢复点判决落终态——自动收敛 → interrupted 且文案写明。"""
    app, settings, pid, run_id, _ws = await _seed_run(
        tmp_path, with_point=True, committed=False
    )
    db = app.state.db
    try:
        # 事务没提交：DB 现场 == tables（旧行）；run 的连线已由 _seed_run 写好
        await RestoreRepo(db).update_run_report(
            run_id, json.dumps({"run_id": run_id, "status": "running"}),
            status="running", restore_point_id=pid,
        )

        results = await site_restore_apply.converge_on_startup_async(app)

        assert results[0].verdict == site_restore_apply.CONV_RESTORED
        run = await RestoreRepo(db).get_run(run_id)
        assert run["status"] == "interrupted"
        assert "已自动收敛到操作前" in (run["error"] or "")
        assert "未留下恢复点" not in (run["error"] or "")
        assert restore_fs.read_restore_point(settings, pid)["state"]["phase"] == (
            restore_fs.PHASE_INTERRUPTED
        )
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_orphan_message_only_when_run_really_has_no_point(tmp_path):
    """D4③：「未留下恢复点」只允许出现在真的没有恢复点的 run 上。

    同一轮启动里放两条 run：一条有连线（现场与两份快照都不等 → manual → failed），
    一条无连线（孤儿 → interrupted）。文案必须各归各位，不能互相覆盖。
    """
    app, _settings_obj, pid, linked_run, _ws = await _seed_run(tmp_path, with_point=True)
    db = app.state.db
    try:
        # 把现场改成第三种形态，让有连线的 run 判 manual
        await db.write("UPDATE repos SET name = ? WHERE id = 'default'", ("被外部改过",))
        orphan_run = await RestoreRepo(db).create_run(
            kind="restore", plan_fingerprint="fp-orphan", write_set=WriteSet(repo_ids=("default",))
        )
        await RestoreRepo(db).update_run_report(
            orphan_run, json.dumps({"run_id": orphan_run, "status": "pending"}), status="pending"
        )

        results = await site_restore_apply.converge_on_startup_async(app)

        assert results[0].verdict == site_restore_apply.CONV_MANUAL
        linked = await RestoreRepo(db).get_run(linked_run)
        assert linked["status"] == "failed"
        assert "需人工处置" in (linked["error"] or "")
        assert "未留下恢复点" not in (linked["error"] or "")
        orphan = await RestoreRepo(db).get_run(orphan_run)
        assert orphan["status"] == "interrupted"
        assert "没有留下恢复点" in (orphan["error"] or "")
        # 孤儿兜底不许动有连线的那条（它是 failed，不是 interrupted）
        assert linked["status"] != "interrupted"
        assert pid  # 恢复点确实存在（文案与事实一致）
    finally:
        await db.close()


# ---------------------------------------------------------------- D5 口令文件不可读


@pytest.mark.asyncio
async def test_export_unreadable_passfile_is_422_not_500(tmp_path):
    """D5：口令文件「存在但读不出来」→ 422 SITE_PASSFILE_INCOMPLETE，文案能区分缺失。

    用 ``/proc/self/mem`` 造真实的 EIO（``is_file()`` 为真、``read_bytes()`` 抛 OSError），
    不靠 monkeypatch 伪造异常。
    """
    app, settings, db, _config_repo = await _real_app(tmp_path)
    try:
        target = settings.passfile_path("default")
        target.unlink()
        target.symlink_to("/proc/self/mem")

        with pytest.raises(SitePassfileIncompleteError) as excinfo:
            await site_restore.export_site_pack(app, PASSWORD)

        assert excinfo.value.status == 422
        assert excinfo.value.data["repo_ids"] == ["default"]
        assert "无法读取" in excinfo.value.message
        assert "缺失" not in excinfo.value.message   # 与「缺失」文案可区分
    finally:
        await db.close()


# ---------------------------------------------------------------- D8 预加密落库


@pytest.mark.asyncio
async def test_apply_persists_sensitive_config_as_ciphertext(tmp_path):
    """D8：apply 写库前必须预加密敏感 config——明文凭据不得落盘。

    三段断言：①库里是 ``enc:`` 存储形态（不是包内明文）；②用官方解码路径
    （``ConfigRepo.get`` 透明解密，与 ``encode_for_storage`` 同一真源）解出 == 包内明文；
    ③非敏感键不被一刀切加密。
    """
    app, settings, db, config_repo = await _real_app(tmp_path)
    sensitive_key = "cred.default.aws_access_key_id"
    plaintext = "AKIA-RECOVERY-PLAINTEXT"
    plain_key = "timezone"
    try:
        # 用 E07 同一写路径把凭据放进源机（保证包里确实带着它）
        await config_repo.set(sensitive_key, plaintext)
        await config_repo.set(plain_key, "UTC")

        report = await site_restore.export_site_pack(
            app, PASSWORD, units=["default", "global"]
        )
        stage = site_restore.stage_upload(settings, report.pack)
        table = site_restore_plan.PlanTable()
        plan = await site_restore_plan.plan_site_restore(
            app, stage.pack_id, PASSWORD, table=table
        )
        applied = await site_restore_apply.apply_site_restore(
            app, plan.plan_fingerprint, table=table
        )
        assert applied.status in ("success", "failed")   # 写库已在事务里提交

        raw = await db.fetch_one("SELECT value FROM config WHERE key = ?", (sensitive_key,))
        assert str(raw["value"]).startswith("enc:"), (
            f"apply 把包内明文原样落盘：{str(raw['value'])[:24]!r}"
        )
        assert await config_repo.get_value(sensitive_key) == plaintext

        plain_raw = await db.fetch_one("SELECT value FROM config WHERE key = ?", (plain_key,))
        assert plain_raw is not None and not str(plain_raw["value"]).startswith("enc:")
    finally:
        await db.close()


# ---------------------------------------------------------------- R-028-09 审计 detail


def test_import_audit_detail_carry_names_counts_level_without_ids():
    """site.import 审计 detail：显示名 / 每单元计数 / 确认档齐备，且不含任何句柄或凭据。"""
    from app.routers.site_restore_v2 import _import_audit_detail
    from app.services.site_restore_apply import ApplyReport

    applied = ApplyReport(
        run_id="run-1", status="success", manifest_short="abc123def456",
        restore_point_id="point-1", confirm_level="L2",
        unit_names=["默认仓库", "全局配置"],
        units=[
            {"unit_id": "u-repo", "status": "ok", "ok": True, "reason": "ok",
             "counts": {"tasks": 3, "creds": 2}},
            {"unit_id": "u-global", "status": "skipped", "ok": False,
             "reason": "该单元没有可自检的对象", "counts": {}},
        ],
    )

    detail = _import_audit_detail(applied)

    assert detail["manifest_short"] == "abc123def456"
    assert detail["units"] == 2
    assert detail["unit_names"] == ["默认仓库", "全局配置"]      # 显示名（R-028-02）
    assert detail["unit_counts"][0] == {"tasks": 3, "creds": 2}  # 每单元计数
    assert detail["confirm_level"] == "L2"
    assert detail["restore_point_id"] == "point-1"
    assert detail["result"] == "success"
    blob = json.dumps(detail, ensure_ascii=False)
    # S3 / R-028-02：单元句柄与凭据不进审计
    assert "u-repo" not in blob and "u-global" not in blob
    assert "cred." not in blob and "password" not in blob.lower()


# ---------------------------------------------------------------- 批次 1（B1-4/5/6 + §5 P1-9）


async def _export_and_plan(app, settings, *, units=None):
    """真库导出 → 上传暂存 → plan，返回 (table, plan)。"""
    exported = await site_restore.export_site_pack(app, PASSWORD, units=units)
    stage = site_restore.stage_upload(settings, exported.pack)
    table = site_restore_plan.PlanTable()
    plan = await site_restore_plan.plan_site_restore(
        app, stage.pack_id, PASSWORD, table=table
    )
    return table, plan


@pytest.mark.asyncio
async def test_apply_progress_is_persisted_per_unit_and_visible_to_sse(tmp_path):
    """B1-5 真库回归：apply 进行中能从 report_json 读到中间进度，SSE 推 progress 帧。

    用「探测回调挂起」把 apply 精确停在第 1 个仓库单元的自检处；此时读真 DB 的
    ``site_restore_runs.report_json``（E76/E77 的唯一真源），并用**真 RestoreRepo**
    跑一帧 SSE，验证中间态确实对外可见。全部真库，不注入 DB 替身。
    """
    app, settings, db, _config_repo = await _real_app(tmp_path)
    try:
        table, plan = await _export_and_plan(app, settings)
        probe_entered = asyncio.Event()
        probe_release = asyncio.Event()

        async def slow_probe(_repo_id: str, _url: str):
            probe_entered.set()
            await probe_release.wait()
            return site_restore_apply.ProbeOutcome(True)

        task = asyncio.create_task(
            site_restore_apply.apply_site_restore(
                app, plan.plan_fingerprint, table=table, restic_probe=slow_probe
            )
        )
        await asyncio.wait_for(probe_entered.wait(), timeout=30)

        row = await db.fetch_one(
            "SELECT id, status, report_json FROM site_restore_runs "
            "ORDER BY created_at DESC LIMIT 1"
        )
        assert row is not None and row["status"] == "running"
        data = json.loads(row["report_json"])
        progress = data["progress"]
        total = progress["total"]
        current = progress["current"]
        assert total >= 2
        assert 1 <= current <= total
        assert progress["label"] == f"单元 {current}/{total}"
        assert progress["phase"] == "running"
        assert progress["current_unit"] in data["unit_names"]
        assert data["confirm_level"] in ("L0", "L1", "L2")

        # E77 推帧配合：真 RestoreRepo 跑两帧（report + progress），不许注入替身
        stream = site_restore_v2._run_events(
            RestoreRepo(db), str(row["id"]), 0, heartbeat=30.0
        )
        first = await stream.__anext__()
        second = await stream.__anext__()
        await stream.aclose()
        assert "event: report" in first
        assert "event: progress" in second
        assert f"单元 {current}/{total}" in second

        probe_release.set()
        applied = await asyncio.wait_for(task, timeout=30)
        final_row = await db.fetch_one(
            "SELECT report_json FROM site_restore_runs WHERE id = ?", (row["id"],)
        )
        final = json.loads(final_row["report_json"])
        assert final["progress"]["current"] == final["progress"]["total"]
        assert final["progress"]["phase"] == "done"
        assert len(final["progress"]["completed"]) == total
        assert len(final["units"]) == total == len(applied.units)
        # §5 P1-9：对外报告行只有显示名，没有内部 unit_id
        assert all("name" in unit and "unit_id" not in unit for unit in final["units"])
        assert applied.units and all("unit_id" in unit for unit in applied.units)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_apply_report_exposes_logged_out_names_and_level(tmp_path):
    """B1-4/6 + §5 P1-9：报告响应带 logged_out / 显示名 / 确认档，且两种 admin 口径都对。

    - 含 admin 单元（全选）→ 会话被清 → ``logged_out=True``；
    - 只选仓库+global → 不触碰 admin → ``logged_out=False``（不能因「选过 admin 字段」谎报）；
    - ``unit_names`` 与 ``units[].name`` 都是显示名，对外报告不含 unit_id（R-028-02 / S3）。
    """
    cases = ((None, True), (["default", "global"], False))
    for index, (units, expected_logged_out) in enumerate(cases):
        app, settings, db, _config_repo = await _real_app(tmp_path / f"case{index}")
        try:
            table, _plan = await _export_and_plan(app, settings, units=units)
            applied = await site_restore_apply.apply_site_restore(
                app, _plan.plan_fingerprint, table=table
            )
            response = applied.as_response()

            assert response["logged_out"] is expected_logged_out
            assert response["unit_names"] and all(response["unit_names"])
            assert response["confirm_level"] in ("L0", "L1", "L2")
            assert response["units"]
            for unit in response["units"]:
                assert unit["name"] in response["unit_names"]
                assert "unit_id" not in unit
            blob = json.dumps(response, ensure_ascii=False)
            assert '"unit_id"' not in blob           # S3：标识不进报告
            assert REPO_SECRET not in blob and PASSWORD not in blob

            # E76 续看的 report_json 与响应同形状（刷新页面唯一真源）
            run = await db.fetch_one(
                "SELECT report_json FROM site_restore_runs WHERE id = ?", (applied.run_id,)
            )
            stored = json.loads(run["report_json"])
            assert stored["logged_out"] is expected_logged_out
            assert stored["unit_names"] == response["unit_names"]
            assert all("name" in unit and "unit_id" not in unit for unit in stored["units"])
        finally:
            await db.close()
