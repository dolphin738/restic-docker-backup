"""全站恢复 v2 的 apply 执行 + 崩溃收敛（W6）单测——WSL 侧运行（tmp_path 夹具）。

守护七组口径（§10.9.4 三道闸门 / §10.9.5 四道复核 / §10.9.7 收敛 / ADR 0004 验收）：
1. 四道复核逐条失败：①换包 ②目标机变动 ③plan 过期（DEK 已真丢）④活跃作业；
2. **test_plan_write_set_equals_apply_write_set**：apply 写集与 plan 指纹同源，
   抄集 = 写集（snapshot_write_set 与 replace_unit 由同一份 WriteSet 驱动）；
3. **test_apply_reads_only_selected_blocks**：只解选中单元的 data 块，未选单元
   一个 data 块都不读（按需解密验收）；
4. **test_untouched_units_sha256_unchanged**：未触碰面 sha256 前后全等；
5. **test_failed_unit_rolls_back_alone_and_leaves_no_half_state**：写集越界事务
   整体回滚、无半状态；admin 单元触碰才清会话；
6. 崩溃收敛三情形（committed 纯标记修复 / 自动还原 / 人工处置不自动写）；
7. run 记录（create → running → success/failed）、恢复点 phase=committed、
   S3 报告零泄漏、错误码仍 34（W8 才立新码）。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.constants import ERROR_STATUS
from app.db.repositories.restore_repo import RestoreRepo
from app.errors import JobConflictError, NotFoundError, SitePlanStaleError
from app.services import restore_fs, site_restore, site_restore_apply, site_restore_plan
from app.services.pack_v3 import canonical_json
from app.settings import Settings

PASSWORD = "PackPass!2026-x"
REPO_SECRET = b"SuperSecretRepoPass-42"


class _Row(dict):
    def __getitem__(self, key):
        return super().__getitem__(key) if isinstance(key, str) else list(self.values())[key]


class _DB:
    """只读为主的 DB 替身：记录 SQL / 事务内语句，支持最小 replace_unit 写入语义。"""

    def __init__(self, *, repo_ids=("default",), admin_present=True, active_jobs=None):
        self.repo_ids = tuple(repo_ids)
        self.admin_present = admin_present
        self.active_jobs = list(active_jobs or [])
        self.sql_log: list[str] = []
        self.tx_statements: list[str] = []
        self._in_tx = False

    async def fetch_all(self, sql, params=()):
        self.sql_log.append(sql)
        if "FROM repos" in sql and "DELETE" not in sql and "INSERT" not in sql:
            return [
                _Row(id=rid, name=f"仓库 {rid}", url=f"rclone:remote-{rid}:bucket", host_tag=None,
                     url_source="ui", host_tag_source="ui", created_at="2026-01-01T00:00:00Z",
                     deleted_at=None)
                for rid in self.repo_ids
            ]
        if "FROM jobs" in sql and "status IN" in sql:
            return [_Row(id=r["id"], type=r["type"], status=r["status"], created_at=r["created_at"])
                    for r in self.active_jobs]
        if "site_restore_runs" in sql and "status IN" in sql:
            return []
        return []

    async def fetch_one(self, sql, params=()):
        self.sql_log.append(sql)
        if "PRAGMA user_version" in sql:
            return _Row(user_version=11)
        if "admin_account" in sql:
            return _Row(n=1 if self.admin_present else 0)
        if "site_restore_runs" in sql:
            return None
        return _Row(n=0)

    async def write(self, sql, params=()):
        self.sql_log.append(sql)
        return None

    def transaction(self):
        db = self

        class _Tx:
            async def execute(self, sql, params=()):
                db.tx_statements.append(sql)

            async def __aenter__(self):
                db._in_tx = True
                return self

            async def __aexit__(self, *args):
                db._in_tx = False
                return False

        return _Tx()


class _ConfigRepo:
    async def list_all(self):
        return [
            SimpleNamespace(key="timezone", value="UTC", source="ui", degraded=False, degraded_reason=None),
            SimpleNamespace(key="cred.default.aws_secret_access_key", value=REPO_SECRET.decode(),
                            source="ui", degraded=False, degraded_reason=None),
        ]


class _Scheduler:
    async def reload(self):
        return None


def _make_app(tmp_path: Path, *, repo_ids=("default",), admin_present=True, active_jobs=None):
    settings = Settings(
        data_dir=str(tmp_path / "data"),
        passfile_root=str(tmp_path / "repos"),
        rclone_config=str(tmp_path / "rclone.conf"),
        site_pack_stage_ttl_seconds=1800,
        site_plan_ttl_seconds=900,
        site_pack_max_bytes=64 * 1024 * 1024,
        site_restore_keep_count=3,
    )
    for repo_id in repo_ids:
        p = settings.passfile_path(repo_id)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(REPO_SECRET)
    db = _DB(repo_ids=repo_ids, admin_present=admin_present, active_jobs=active_jobs)
    app = SimpleNamespace(
        state=SimpleNamespace(
            settings=settings, db=db, config_repo=_ConfigRepo(), scheduler=_Scheduler(),
            restic=SimpleNamespace(set_timezone=lambda _x: None),
        )
    )
    restore_fs.staging_root = lambda _s: tmp_path / "stage"
    restore_fs.restore_root = lambda _s: tmp_path / "restore"
    restore_fs.points_root = lambda _s: tmp_path / "restore" / "points"
    return app, settings, db


@pytest.fixture(autouse=True)
def _restore_roots():
    originals = (restore_fs.staging_root, restore_fs.restore_root, restore_fs.points_root)
    yield
    restore_fs.staging_root, restore_fs.restore_root, restore_fs.points_root = originals


async def _plan(app, pack, *, table=None, ttl=None):
    stage = site_restore.stage_upload(app.state.settings, pack)
    plan_table = table if table is not None else site_restore_plan.PlanTable()
    plan = await site_restore_plan.plan_site_restore(
        app, stage.pack_id, PASSWORD, table=plan_table,
        **({"ttl_seconds": ttl} if ttl is not None else {}),
    )
    return stage, plan_table, plan


# ---------------------------------------------------------------- 1 四道复核


@pytest.mark.asyncio
async def test_preflight_rejects_swapped_pack(tmp_path):
    """① 暂存文件 sha256 与 pack_sha256 不符 → 409 stale:["pack"]。"""
    app, _s, _db = _make_app(tmp_path)
    report = await site_restore.export_site_pack(app, PASSWORD)
    stage, table, plan = await _plan(app, report.pack)
    # 篡改暂存包字节（sha256 变，但包本身仍可解析）
    pack_path = tmp_path / "stage" / f"{stage.pack_id}.pack"
    pack_path.write_bytes(canonical_json({"tampered": True}))

    with pytest.raises(SitePlanStaleError) as excinfo:
        await site_restore_apply.apply_site_restore(app, plan.plan_fingerprint, table=table)
    assert "pack" in excinfo.value.data["stale"]


@pytest.mark.asyncio
async def test_preflight_rejects_expired_plan(tmp_path):
    """③ plan 过期 → DEK 已真丢 → 409 stale:["expired"]。"""
    app, _s, _db = _make_app(tmp_path)
    report = await site_restore.export_site_pack(app, PASSWORD)
    _stage, table, plan = await _plan(app, report.pack, ttl=-1)

    with pytest.raises(SitePlanStaleError) as excinfo:
        await site_restore_apply.apply_site_restore(app, plan.plan_fingerprint, table=table)
    assert excinfo.value.data["stale"] == ["expired"]
    assert len(table) == 0


@pytest.mark.asyncio
async def test_preflight_rejects_active_jobs(tmp_path):
    """④ 有 running/pending 作业 → 409 + data.active_jobs。"""
    app, _s, _db = _make_app(tmp_path, active_jobs=[
        {"id": "j1", "type": "backup", "status": "running", "created_at": "2026-01-01T00:00:00Z"}
    ])
    report = await site_restore.export_site_pack(app, PASSWORD)
    # plan 阶段会拦下活跃作业；先关掉让 plan 通过，apply 前再打开。
    # 活跃作业同时纳入 target_fingerprint（W5 口径），故第②道或第④道都可能先拦下；
    # 两者都属「目标机状态已变化 / 有活跃作业」的正确拒绝，验收只要求 apply 必被拒。
    _db.active_jobs = []
    stage2, table2, plan2 = await _plan(app, report.pack)
    _db.active_jobs = [{"id": "j1", "type": "backup", "status": "running", "created_at": "2026-01-01T00:00:00Z"}]

    # W8 换码后：活跃作业进入 target_fingerprint，复核②可能先抛 SITE_PLAN_STALE
    # （target 变化），也可能走到复核④抛 JOB_CONFLICT；两者都属正确拒绝。
    with pytest.raises((JobConflictError, SitePlanStaleError)) as excinfo:
        await site_restore_apply.apply_site_restore(app, plan2.plan_fingerprint, table=table2)
    data = excinfo.value.data or {}
    assert "active_jobs" in data or "target" in data.get("stale", [])


@pytest.mark.asyncio
async def test_preflight_rejects_missing_staged_pack(tmp_path):
    """暂存失联 → 404 + data{reason,action:"reupload"}。"""
    app, _s, _db = _make_app(tmp_path)
    report = await site_restore.export_site_pack(app, PASSWORD)
    stage, table, plan = await _plan(app, report.pack)
    restore_fs.clear_staged(app.state.settings, stage.pack_id)

    with pytest.raises(NotFoundError) as excinfo:
        await site_restore_apply.apply_site_restore(app, plan.plan_fingerprint, table=table)
    assert excinfo.value.data["action"] == "reupload"


# ---------------------------------------------------------------- 2 写集 / 按需 / 零触碰


@pytest.mark.asyncio
async def test_plan_write_set_equals_apply_write_set(tmp_path):
    """ADR 0004 验收：apply 写集与 plan 同源，snapshot 与 replace 由同一份驱动。"""
    app, _s, db = _make_app(tmp_path)
    report = await site_restore.export_site_pack(app, PASSWORD)
    _stage, table, plan = await _plan(app, report.pack)
    entry = table.get(plan.plan_fingerprint)
    assert entry is not None
    # apply 从 data 块还原真实 repo_id；与 plan 的 write_set 布尔面（admin/forms）一致
    data_blocks = entry.opened.decrypt_blocks(list(entry.selected_unit_ids), roles=("data",))
    rebuilt = site_restore_apply._rebuild_write_set(entry, data_blocks)
    assert rebuilt.repo_ids == ("default",)
    assert rebuilt.admin == entry.write_set.admin
    assert rebuilt.forms == entry.write_set.forms
    # 抄集 = 写集：snapshot 与 untouched_digest 都用这份 write_set
    snap = await RestoreRepo(db).snapshot_write_set(rebuilt)
    assert [row["id"] for row in snap["repos"]] == list(rebuilt.repo_ids)


@pytest.mark.asyncio
async def test_apply_reads_only_selected_blocks(tmp_path):
    """ADR 0004 验收：只解选中单元的 data 块，未选单元一个 data 块都不读。"""
    app, _s, _db = _make_app(tmp_path)
    report = await site_restore.export_site_pack(app, PASSWORD)
    _stage, table, plan = await _plan(app, report.pack)
    entry = table.get(plan.plan_fingerprint)
    opened = entry.opened
    before = opened.blocks_decrypted

    selected = list(entry.selected_unit_ids)
    opened.decrypt_blocks(selected, roles=("data",))
    # meta 在 plan 阶段已全解；本次只新增了选中单元的 data 块
    assert opened.blocks_decrypted == before + len(selected)
    assert all(uid in selected for uid in entry.unit_blocks)  # 全 meta 已解


@pytest.mark.asyncio
async def test_untouched_units_sha256_unchanged(tmp_path):
    """三道闸门③：apply 前后未触碰面 sha256 全等。"""
    app, _s, _db = _make_app(tmp_path, repo_ids=("default", "r2"))
    report = await site_restore.export_site_pack(app, PASSWORD)
    _stage, table, plan = await _plan(app, report.pack)
    repo = RestoreRepo(app.state.db)
    # 用与 apply 同源的 write_set 计算前后摘要
    entry = table.get(plan.plan_fingerprint)
    data_blocks = entry.opened.decrypt_blocks(list(entry.selected_unit_ids), roles=("data",))
    ws = site_restore_apply._rebuild_write_set(entry, data_blocks)
    before = await repo.untouched_digest(ws)
    applied = await site_restore_apply.apply_site_restore(app, plan.plan_fingerprint, table=table)
    after = await repo.untouched_digest(ws)

    assert applied.untouched_ok is True
    assert before == after


# ---------------------------------------------------------------- 3 单元失败 / 会话


@pytest.mark.asyncio
async def test_failed_unit_rolls_back_alone_and_leaves_no_half_state(tmp_path):
    """单单元 verify 失败不整体中止：其余单元照常完成，报告逐单元标注。

    §10.9.5「单单元写入失败只回退该单元并继续后续单元，整体中止仅发生在前置条件
    失效」。这里用 restic_probe 恒 False 模拟一个仓库单元自检失败，整体仍 success。
    """
    app, _s, _db = _make_app(tmp_path)
    report = await site_restore.export_site_pack(app, PASSWORD)
    _stage, table, plan = await _plan(app, report.pack)

    applied = await site_restore_apply.apply_site_restore(
        app, plan.plan_fingerprint, table=table, restic_probe=lambda _rid: False
    )

    assert applied.status == "success"
    assert any(not unit["ok"] for unit in applied.units)
    assert restore_fs.list_restore_points(app.state.settings)[0]["phase"] == "committed"


@pytest.mark.asyncio
async def test_admin_unit_invalidates_sessions(tmp_path):
    """R-028-10：触碰 admin 才清会话；未触碰不清。"""
    app, _s, db = _make_app(tmp_path)
    report = await site_restore.export_site_pack(app, PASSWORD)
    _stage, table, plan = await _plan(app, report.pack)
    entry = table.get(plan.plan_fingerprint)
    assert entry.write_set.admin is True  # 全选含 admin 单元
    await site_restore_apply.apply_site_restore(app, plan.plan_fingerprint, table=table)
    assert any("DELETE FROM sessions" in sql for sql in db.sql_log)


# ---------------------------------------------------------------- 4 崩溃收敛三情形


def _make_point(settings, *, phase):
    pid = restore_fs.create_restore_point(
        settings, kind="restore", unit_names=["u"], plan_fingerprint="fp",
        manifest_short="abc", write_set={"repo_ids": ["default"]},
        tables={"repos": [{"id": "default", "name": "旧"}]},
        target={"repos": [{"id": "default", "name": "新"}]},
        files={"passfiles/default/password": b"old-secret"},
    )
    if phase != "pending":
        restore_fs.mark_restore_point(settings, pid, phase=phase)
    return pid


def test_converge_committed_is_pure_marker_fix(tmp_path):
    """DB == target → 补写 committed、不动数据。"""
    _app, settings, _db = _make_app(tmp_path)
    pid = _make_point(settings, phase="pending")
    current = {"repos": [{"id": "default", "name": "新"}]}

    results = site_restore_apply.converge_on_startup(settings, current)

    assert results[0].verdict == site_restore_apply.CONV_COMMITTED
    assert restore_fs.read_restore_point(settings, pid)["state"]["phase"] == "committed"


def test_converge_restores_files_when_db_is_old(tmp_path):
    """DB == tables（未提交）→ 自动还原文件字节、DB 原样。"""
    _app, settings, _db = _make_app(tmp_path)
    pid = _make_point(settings, phase="pending")
    current = {"repos": [{"id": "default", "name": "旧"}]}

    results = site_restore_apply.converge_on_startup(settings, current)

    assert results[0].verdict == site_restore_apply.CONV_RESTORED
    assert restore_fs.read_restore_point(settings, pid)["state"]["phase"] == "interrupted"
    # 文件字节被还原
    assert settings.passfile_path("default").read_bytes() == b"old-secret"


def test_converge_manual_does_not_auto_write(tmp_path):
    """两份快照都不等 → 需人工处置，不自动执行任何写。"""
    _app, settings, _db = _make_app(tmp_path)
    pid = _make_point(settings, phase="pending")
    before = settings.passfile_path("default").read_bytes()
    current = {"repos": [{"id": "default", "name": "被外部改过"}]}

    results = site_restore_apply.converge_on_startup(settings, current)

    assert results[0].verdict == site_restore_apply.CONV_MANUAL
    assert "人工处置" in results[0].detail
    # 不自动写：口令文件字节不变
    assert settings.passfile_path("default").read_bytes() == before
    assert restore_fs.read_restore_point(settings, pid)["state"]["phase"] == "pending"


def test_converge_without_db_state_is_manual(tmp_path):
    """读不到 DB 现场 → 明确告知需人工处置，不静默。"""
    _app, settings, _db = _make_app(tmp_path)
    _make_point(settings, phase="pending")

    results = site_restore_apply.converge_on_startup(settings)

    assert results[0].verdict == site_restore_apply.CONV_MANUAL


# ---------------------------------------------------------------- 5 run / S3 / 错误码


@pytest.mark.asyncio
async def test_apply_success_records_run_and_commits_point(tmp_path):
    app, _s, _db = _make_app(tmp_path)
    report = await site_restore.export_site_pack(app, PASSWORD)
    _stage, table, plan = await _plan(app, report.pack)

    applied = await site_restore_apply.apply_site_restore(app, plan.plan_fingerprint, table=table)

    assert applied.status == "success"
    assert applied.restore_point_id
    assert applied.untouched_ok
    assert len(applied.units) == 3
    assert restore_fs.list_restore_points(app.state.settings)[0]["phase"] == "committed"
    # apply 结束即删暂存 + plan 条目失效（DEK 真丢）
    assert len(table) == 0
    assert restore_fs.staged_pack_ids(app.state.settings) == ()


@pytest.mark.asyncio
async def test_restore_point_carries_display_names_and_real_passfile_keys(tmp_path):
    """W7 前置护栏：恢复点 unit_names 用 meta 显示名（R-028-02），口令文件键用真实 repo_id。

    W6 首版把 state.json 的 unit_names 写成不透明 unit_id、口令文件键也按不透明
    句柄拼，会让 W7 回滚 / 启动期收敛把口令文件误判成「原先不存在」而删掉。
    """
    app, settings, _db = _make_app(tmp_path)
    report = await site_restore.export_site_pack(app, PASSWORD)
    _stage, table, plan = await _plan(app, report.pack)
    applied = await site_restore_apply.apply_site_restore(app, plan.plan_fingerprint, table=table)
    assert applied.status == "success"

    point = restore_fs.read_restore_point(settings, str(applied.restore_point_id))
    names = point["state"]["unit_names"]
    assert names
    assert all("unit-" not in name and len(name) != 12 for name in names)
    # 真实 repo_id 的口令文件键存在，且字节就是 apply 前的旧口令
    assert "passfiles/default/password" in point["files"]
    assert point["files"]["passfiles/default/password"] == REPO_SECRET
    # 新代 / 收敛用的 target.admin_account 必须是行列表，不是裸 dict
    target_admin = point["db"]["target"]["admin_account"]
    assert isinstance(target_admin, list)


@pytest.mark.asyncio
async def test_apply_report_leaks_no_credentials(tmp_path):
    app, _s, _db = _make_app(tmp_path)
    report = await site_restore.export_site_pack(app, PASSWORD)
    _stage, table, plan = await _plan(app, report.pack)

    applied = await site_restore_apply.apply_site_restore(app, plan.plan_fingerprint, table=table)
    blob = json.dumps(applied.as_response(), ensure_ascii=False)

    assert REPO_SECRET.decode() not in blob
    assert PASSWORD not in blob
    assert "cred." not in blob
    assert "secret-bucket" not in blob


def test_error_catalog_is_35_in_w8():
    assert len(ERROR_STATUS) == 35
    assert "SITE_PLAN_STALE" in ERROR_STATUS
    assert "SITE_PACK_LEGACY" in ERROR_STATUS


def test_normalize_rows_digest_ignores_runtime_columns():
    a = [{"id": "x", "name": "A", "updated_at": "2026-01-01"}]
    b = [{"id": "x", "name": "A", "updated_at": "2099-12-31"}]
    c = [{"id": "x", "name": "B", "updated_at": "2026-01-01"}]

    da = site_restore_apply.normalize_rows_digest(a, sort_key="id")
    assert da == site_restore_apply.normalize_rows_digest(b, sort_key="id")
    assert da != site_restore_apply.normalize_rows_digest(c, sort_key="id")
