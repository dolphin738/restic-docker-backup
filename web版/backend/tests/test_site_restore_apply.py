"""全站恢复 v2 的 apply 执行 + 崩溃收敛（W6）单测——WSL 侧运行（tmp_path 夹具）。

守护七组口径（§10.9.4 三道闸门 / §10.9.5 四道复核 / §10.9.7 收敛 / ADR 0004 验收）：
1. 四道复核逐条失败：①换包 ②目标机变动 ③plan 过期（DEK 已真丢）④活跃作业；
2. **test_plan_write_set_equals_apply_write_set**：apply 写集与 plan 指纹同源，
   抄集 = 写集（snapshot_write_set 与 replace_unit 由同一份 WriteSet 驱动）；
3. **test_apply_reads_only_selected_blocks**：只解选中单元的 data 块，未选单元
   一个 data 块都不读（按需解密验收）；
4. **test_untouched_units_sha256_unchanged**：未触碰面 sha256 前后全等；
5. **test_apply_with_failed_verify_unit_marks_run_failed_but_keeps_rollback**：写集越界
   事务整体回滚、无半状态；任一单元自检失败 → run 记 failed 但恢复点仍可回滚；admin
   单元触碰才清会话；
6. 崩溃收敛三情形（committed 纯标记修复 / 自动还原 / 人工处置不自动写）；
7. run 记录（create → running → success/failed）、恢复点 phase=committed、
   S3 报告零泄漏、错误码仍 34（W8 才立新码）。
"""

from __future__ import annotations

import asyncio
import json
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.constants import ERROR_STATUS, FAILURE_KIND_PASSWORD
from app.db.repositories.restore_repo import RestoreRepo, WriteSet
from app.errors import JobConflictError, NotFoundError, SitePlanStaleError
from app.services import restore_fs, site_restore, site_restore_apply, site_restore_plan
from app.services.pack_v3 import canonical_json
from app.services.rclone_crypto import resolve_pass_path
from app.settings import Settings

PASSWORD = "PackPass!2026-x"
REPO_SECRET = b"SuperSecretRepoPass-42"
ADMIN_HASH = "$argon2id$v=19$m=65536,t=3,p=4$packed-admin-hash"


class _Row(dict):
    def __getitem__(self, key):
        return super().__getitem__(key) if isinstance(key, str) else list(self.values())[key]


class _DB:
    """只读为主的 DB 替身：记录 SQL / 事务内语句，支持最小 replace_unit 写入语义。

    admin_account 的行形状必须与真实列一致（含 password_hash）：``admin_password_hash``
    直取 ``row["password_hash"]``，替身缺列会把 P0-5 的「admin 只比 hash」自检变成
    静默跳过——这正是核查 §8「单测注入 ≠ 生产接线」要防的那类假绿灯。
    """

    def __init__(
        self,
        *,
        repo_ids=("default",),
        admin_present=True,
        active_jobs=None,
        admin_hash=ADMIN_HASH,
    ):
        self.repo_ids = tuple(repo_ids)
        self.admin_present = admin_present
        self.admin_hash = admin_hash
        self.active_jobs = list(active_jobs or [])
        self.sql_log: list[str] = []
        self.tx_statements: list[str] = []
        self.run_writes: list[tuple[str, tuple]] = []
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
            # n 必须在首位：_scalar 的 COUNT(*) 走 row[0] 取值
            return _Row(n=1 if self.admin_present else 0,
                        password_hash=self.admin_hash, must_change=0)
        if "site_restore_runs" in sql:
            return None
        return _Row(n=0)

    async def write(self, sql, params=()):
        self.sql_log.append(sql)
        # run 记录的真实终态只能从 UPDATE 语句里读出来（替身不存行）：按 SET 子句的
        # 列顺序取 status 的参数，才能断言「run 终态是 failed 而不是 success」。
        if "site_restore_runs" in sql:
            self.run_writes.append((sql, tuple(params)))
        return None

    def run_statuses(self) -> list[str]:
        """按写入顺序回放 site_restore_runs.status（替身侧的 run 终态真值）。"""
        out: list[str] = []
        for sql, params in self.run_writes:
            set_clause = sql.split("SET", 1)[-1].split("WHERE", 1)[0]
            columns = [part.split("=")[0].strip() for part in set_clause.split(",")]
            if "status" in columns and columns.index("status") < len(params):
                out.append(str(params[columns.index("status")]))
        return out

    def last_run_report(self) -> dict:
        """最后一次写进 report_json 的报告（逐单元明细就在这里）。"""
        for sql, params in reversed(self.run_writes):
            if "report_json" in sql and params:
                return json.loads(params[0])
        return {}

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

    @staticmethod
    def encode_for_storage(key: str, value: str | None) -> str | None:
        """测试替身：无加密组件，存储形态 = 原文（与「无 EncryptionState 即明文」同口径）。"""
        return value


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
async def test_apply_with_failed_verify_unit_marks_run_failed_but_keeps_rollback(tmp_path):
    """R-028-08：任一单元自检失败 → run 记 **failed**（不是 success），恢复点仍可回滚。

    失败的是「这台机器恢复后能不能用」（仓库连不上 / 管理员哈希不一致），不是「写了
    半截」：数据已按单元原子写入、`report.units[]` 保留逐条明细与分类文案，恢复点仍是
    ``phase=committed`` / ``status=available``，整体回滚只损失一次恢复点操作。
    """
    app, settings, db = _make_app(tmp_path)
    report = await site_restore.export_site_pack(app, PASSWORD)
    _stage, table, plan = await _plan(app, report.pack)

    def _probe(_repo_id: str, _url: str) -> site_restore_apply.ProbeOutcome:
        """模拟「仓库口令错」这一类失败（P0-5 的三分类之一）。"""
        return site_restore_apply.ProbeOutcome(
            False, site_restore_apply.probe_failure_reason(FAILURE_KIND_PASSWORD)
        )

    applied = await site_restore_apply.apply_site_restore(
        app, plan.plan_fingerprint, table=table, restic_probe=_probe,
        run_id="run-verify-failed",
    )

    # ① run 终态是 failed，且落库的 report_json 里保留失败单元明细
    assert applied.status == "failed"
    assert db.run_statuses()[-1] == "failed"
    assert "failed" in db.run_statuses()
    stored = db.last_run_report()
    assert stored["status"] == "failed"
    assert any(unit["status"] == "failed" for unit in stored["units"])
    # ② 失败原因是分类文案，不是笼统「校验失败」
    failed = [unit for unit in applied.units if unit["status"] == "failed"]
    assert failed and "口令" in failed[0]["reason"]
    assert applied.error and "自检未通过" in applied.error
    # ②b D7 三态：global 单元没有可比对象 → skipped（不再写成成功），ok 兼容字段为 False
    skipped = [unit for unit in applied.units if unit["status"] == "skipped"]
    assert skipped and skipped[0]["ok"] is False
    assert "可自检的对象" in skipped[0]["reason"]
    assert all(set(unit) >= {"unit_id", "status", "ok", "reason"} for unit in applied.units)
    # ③ 恢复点仍 committed / available（可整体回滚）
    point = restore_fs.list_restore_points(settings)[0]
    assert point["phase"] == "committed"
    assert point["status"] == "available"
    # ④ 口令错误不等于鉴权失败：没有 401，也没有任何凭据 / 哈希泄漏
    blob = json.dumps(applied.as_response(), ensure_ascii=False)
    assert "401" not in blob
    assert REPO_SECRET.decode() not in blob
    assert PASSWORD not in blob
    assert "argon2id" not in blob
    assert "cred." not in blob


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
    """两份快照都不等 → manual：落人工处置态、不自动执行任何写、重扫不再重复判定（D3）。"""
    _app, settings, _db = _make_app(tmp_path)
    pid = _make_point(settings, phase="pending")
    before = settings.passfile_path("default").read_bytes()
    current = {"repos": [{"id": "default", "name": "被外部改过"}]}

    results = site_restore_apply.converge_on_startup(settings, current)

    assert results[0].verdict == site_restore_apply.CONV_MANUAL
    assert "人工处置" in results[0].detail
    # 不自动写：口令文件字节不变
    assert settings.passfile_path("default").read_bytes() == before
    # D3：manual 是**终态**——必须落盘，否则恢复点永远 pending（UI 说不出「需人工处置」）
    state = restore_fs.read_restore_point(settings, pid)["state"]
    assert state["phase"] == restore_fs.PHASE_MANUAL
    # 幂等：再启动一次不再把它当「未判定」重扫（不产生重复判定 / 重复日志噪音）
    assert site_restore_apply.converge_on_startup(settings, current) == []


def test_converge_without_db_state_is_manual(tmp_path):
    """读不到 DB 现场 → 明确告知需人工处置，不静默。"""
    _app, settings, _db = _make_app(tmp_path)
    _make_point(settings, phase="pending")

    results = site_restore_apply.converge_on_startup(settings)

    assert results[0].verdict == site_restore_apply.CONV_MANUAL


# ------------------------------------------------ 4.1 启动期收敛（P0-6，真实 DB）

async def _converge_app(tmp_path, *, admin_present=True) -> tuple[SimpleNamespace, object, object]:
    """真实 Database + 被 patch 的恢复点根目录（收敛要真读真写，替身撑不住）。"""
    from app.db.database import Database

    settings = Settings(
        data_dir=str(tmp_path / "data"),
        passfile_root=str(tmp_path / "repos"),
        rclone_config=str(tmp_path / "rclone.conf"),
        site_pack_stage_ttl_seconds=1800,
        site_plan_ttl_seconds=900,
        site_pack_max_bytes=64 * 1024 * 1024,
        site_restore_keep_count=3,
    )
    (tmp_path / "repos" / "default").mkdir(parents=True, exist_ok=True)
    settings.passfile_path("default").write_bytes(b"old-secret")
    restore_fs.staging_root = lambda _s: tmp_path / "stage"
    restore_fs.restore_root = lambda _s: tmp_path / "restore"
    restore_fs.points_root = lambda _s: tmp_path / "restore" / "points"
    db = Database(tmp_path / "converge.db")
    await db.connect()
    await db.write(
        "UPDATE repos SET url = ? WHERE id = 'default'", ("/repo/default",)
    )
    if admin_present:
        await db.write(
            "INSERT INTO admin_account (id, password_hash, must_change, bootstrap_shown, updated_at) "
            "VALUES (1, ?, 0, 0, ?)",
            ("$argon2id$old-hash", "2026-01-01T00:00:00Z"),
        )
    app = SimpleNamespace(state=SimpleNamespace(settings=settings, db=db))
    return app, settings, db


async def _seed_point(settings, db, *, committed: bool) -> tuple[str, str]:
    """造一个未收敛恢复点 + 绑定它的 running run；返回 (point_id, run_id)。"""
    repo = RestoreRepo(db)
    ws = WriteSet(repo_ids=("default",))
    await db.write("UPDATE repos SET name = ? WHERE id = 'default'", ("旧",))
    old_rows = await repo.snapshot_write_set(ws)
    await db.write("UPDATE repos SET name = ? WHERE id = 'default'", ("新",))
    target_rows = await repo.snapshot_write_set(ws)
    if not committed:  # 模拟「事务没提交」：DB 现场停在旧行
        await db.write("UPDATE repos SET name = ? WHERE id = 'default'", ("旧",))
    pid = restore_fs.create_restore_point(
        settings, kind="restore", unit_names=["默认仓库"], plan_fingerprint="fp",
        manifest_short="abc123def456", write_set=json.loads(ws.as_json()),
        tables=old_rows, target=target_rows,
        files={"passfiles/default/password": b"old-secret"},
    )
    run_id = await repo.create_run(
        kind="restore", plan_fingerprint="fp", write_set=ws, restore_point_id=pid
    )
    await repo.update_run_report(
        run_id, json.dumps({"run_id": run_id, "status": "running"}),
        status="running", restore_point_id=pid,
    )
    return pid, run_id


@pytest.mark.asyncio
async def test_converge_async_confirms_committed_and_settles_run(tmp_path):
    """DB == target → 纯标记修复 committed，并把 run 从 running 落 success（P0-6）。"""
    app, settings, db = await _converge_app(tmp_path)
    pid, run_id = await _seed_point(settings, db, committed=True)
    try:
        results = await site_restore_apply.converge_on_startup_async(app)

        assert [(r.point_id, r.verdict) for r in results] == [
            (pid, site_restore_apply.CONV_COMMITTED)
        ]
        assert restore_fs.read_restore_point(settings, pid)["state"]["phase"] == "committed"
        run = await RestoreRepo(db).get_run(run_id)
        assert run["status"] == "success"
        assert run["finished_at"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_converge_async_restores_uncommitted_and_settles_run(tmp_path):
    """DB == tables（未提交）→ 自动还原文件字节、phase=interrupted、run 不得留 running。"""
    app, settings, db = await _converge_app(tmp_path)
    pid, run_id = await _seed_point(settings, db, committed=False)
    settings.passfile_path("default").write_bytes(b"tampered-during-crash")
    try:
        results = await site_restore_apply.converge_on_startup_async(app)

        assert results[0].verdict == site_restore_apply.CONV_RESTORED
        assert restore_fs.read_restore_point(settings, pid)["state"]["phase"] == "interrupted"
        assert settings.passfile_path("default").read_bytes() == b"old-secret"
        run = await RestoreRepo(db).get_run(run_id)
        assert run["status"] == "interrupted"
        assert run["finished_at"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_converge_async_interrupts_run_without_restore_point(tmp_path):
    """崩在「建 run 之后、建恢复点之前」也要落终态，否则永久占住互斥位（P0-2 同源）。"""
    app, _settings, db = await _converge_app(tmp_path)
    try:
        repo = RestoreRepo(db)
        run_id = await repo.create_run(
            kind="restore", plan_fingerprint="fp",
            write_set=WriteSet(repo_ids=("default",)),
        )
        await repo.update_run_report(
            run_id, json.dumps({"run_id": run_id, "status": "pending"}), status="pending"
        )

        results = await site_restore_apply.converge_on_startup_async(app)

        assert results == []
        run = await repo.get_run(run_id)
        assert run["status"] == "interrupted"
        assert "启动期收敛" in (run["error"] or "")
        assert await repo.active_runs() == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_converge_async_keeps_manual_and_reports_reason(tmp_path):
    """两份快照都不等 → manual：恢复点落人工处置态、run 落 failed 并写明需人工处置。"""
    app, settings, db = await _converge_app(tmp_path)
    pid, run_id = await _seed_point(settings, db, committed=True)
    # 把 DB 改成与 target / tables 都不同的第三种现场
    await db.write("UPDATE repos SET name = ? WHERE id = 'default'", ("被外部改过",))
    try:
        results = await site_restore_apply.converge_on_startup_async(app)

        assert results[0].verdict == site_restore_apply.CONV_MANUAL
        assert "人工处置" in results[0].detail
        state = restore_fs.read_restore_point(settings, pid)["state"]
        assert state["phase"] == restore_fs.PHASE_MANUAL
        run = await RestoreRepo(db).get_run(run_id)
        assert run["status"] == "failed"
        assert "需人工处置" in (run["error"] or "")
        # D3 幂等：第二次启动不再重复判定（manual 已是终态）
        assert await site_restore_apply.converge_on_startup_async(app) == []
    finally:
        await db.close()


# ---------------------------------------------------------------- 4.1 凭据落盘（P0-1）

@pytest.mark.asyncio
async def test_write_restored_files_takes_rclone_files_from_pack_and_envelope(tmp_path):
    """§13.1 裁决：conf 取 global 的 data 块、rclone.pass 取 envelope，口令文件取信封。

    断言落到「文件字节」而不是「函数被调用」：先让源机 conf 是 A，导出后把目标机
    conf 改成 B，apply 之后必须是 A（证明 conf 真的被包内字节覆写，而不是原样没动）。
    """
    app, settings, _db = _make_app(tmp_path)
    conf = Path(settings.rclone_config)
    conf.write_bytes(b"[remote-a]\ntype = s3\n")
    report = await site_restore.export_site_pack(app, PASSWORD)
    _stage, table, plan = await _plan(app, report.pack)
    entry = table.get(plan.plan_fingerprint)
    data_blocks = entry.opened.decrypt_blocks(list(entry.selected_unit_ids), roles=("data",))
    entry.rclone_pass = b"envelope-rclone-pass"      # 只有加密配置才带口令
    conf.write_bytes(b"[remote-b]\ntype = local\n")  # 目标机现状与包内不同

    written = site_restore_apply.write_restored_files(settings, entry, data_blocks)

    assert written == {"passfiles": 1, "conf": 1, "rclone_pass": 1}
    assert settings.passfile_path("default").read_bytes() == REPO_SECRET
    assert stat.S_IMODE(settings.passfile_path("default").stat().st_mode) == 0o600
    assert conf.read_bytes() == b"[remote-a]\ntype = s3\n"
    assert resolve_pass_path(settings).read_bytes() == b"envelope-rclone-pass"


@pytest.mark.asyncio
async def test_write_restored_files_fails_closed_when_repo_unit_unmapped(tmp_path):
    """口令映射不上就 422，绝不静默跳过（静默跳过 = 旧 P0-1 的「有行无密码文件」）。"""
    from app.errors import SitePackInvalidError

    app, settings, _db = _make_app(tmp_path)
    report = await site_restore.export_site_pack(app, PASSWORD)
    _stage, table, plan = await _plan(app, report.pack)
    entry = table.get(plan.plan_fingerprint)
    broken = {uid: {"data": b'{"backup_tasks": []}'} for uid in entry.selected_unit_ids}

    with pytest.raises(SitePackInvalidError) as excinfo:
        site_restore_apply.write_restored_files(settings, entry, broken)

    assert excinfo.value.data["reason"] == "repo_passphrase_unmapped"
    assert settings.passfile_path("default").read_bytes() == REPO_SECRET  # 一个字节都没写坏


@pytest.mark.asyncio
async def test_admin_hash_mismatch_flags_admin_unit(tmp_path):
    """P0-5：admin 只比 password_hash；不一致必须判该单元失败（否则恢复出登录不了的账户）。"""
    app, _s, db = _make_app(tmp_path)
    report = await site_restore.export_site_pack(app, PASSWORD)
    _stage, table, plan = await _plan(app, report.pack)
    db.admin_hash = "$argon2id$v=19$m=65536,t=3,p=4$different-hash"

    applied = await site_restore_apply.apply_site_restore(app, plan.plan_fingerprint, table=table)

    # D7：只挑**失败**的单元（skipped 的 ok 也是 False，但它不是失败）
    failed = [unit for unit in applied.units if unit["status"] == "failed"]
    assert failed and "管理员口令哈希" in failed[0]["reason"]
    # 只比哈希：报告里不得出现任何一个哈希值
    assert "argon2id" not in json.dumps(applied.as_response(), ensure_ascii=False)


@pytest.mark.asyncio
async def test_preflight_reprobes_target_machine_between_plan_and_apply(tmp_path):
    """复核②必须重探测目标机（旧实现复用 plan 时的 present_units，等于自己比自己）。"""
    app, _s, db = _make_app(tmp_path)
    report = await site_restore.export_site_pack(app, PASSWORD)
    _stage, table, plan = await _plan(app, report.pack)
    db.repo_ids = ("r2",)  # plan 之后目标机上那个仓库没了（存在性变了）

    with pytest.raises(SitePlanStaleError) as excinfo:
        await site_restore_apply.apply_site_restore(app, plan.plan_fingerprint, table=table)

    assert excinfo.value.data["stale"] == ["target"]


@pytest.mark.asyncio
async def test_apply_cancellation_is_not_swallowed(tmp_path):
    """取消必须是取消：落 interrupted 并原样抛出（旧实现包成 InternalError → 记成 failed）。"""
    app, _s, _db = _make_app(tmp_path)
    report = await site_restore.export_site_pack(app, PASSWORD)
    _stage, table, plan = await _plan(app, report.pack)

    async def _cancelled(_repo_id: str, _url: str):
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await site_restore_apply.apply_site_restore(
            app, plan.plan_fingerprint, table=table, restic_probe=_cancelled
        )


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
    # 短码五处同源（P0-8）：报告 / 恢复点 / 审计与导出取同一个 manifest 指纹前缀
    assert applied.manifest_short == report.manifest_short
    assert len(applied.manifest_short) == 12
    assert applied.manifest_short != report.pack["manifest"]["created_at"][:12]
    assert restore_fs.list_restore_points(app.state.settings)[0]["phase"] == "committed"
    # apply 结束即删暂存 + plan 条目失效（DEK 真丢）
    assert len(table) == 0
    assert restore_fs.staged_pack_ids(app.state.settings) == ()


@pytest.mark.asyncio
async def test_apply_writes_passfiles_and_rclone_files(tmp_path):
    """P0-1：恢复必须把凭据文件真正落盘（0600），否则仓库全连不上。

    现场先删掉口令文件（等价于旧实现的产出：只有 DB 行、没有密码文件），apply 后
    必须按 envelope 的口令重建；rclone.conf 取 global 的 data 块、rclone.pass 取
    envelope（§13.1 裁决），两者同样要回来。
    """
    app, settings, _db = _make_app(tmp_path)
    conf = Path(settings.rclone_config)
    conf.write_bytes(b"[remote-default]\ntype = s3\n")
    pass_path = settings.passfile_path("default")

    report = await site_restore.export_site_pack(app, PASSWORD)
    _stage, table, plan = await _plan(app, report.pack)

    # 模拟「目标机上没有口令文件」——P0-1 修复前 apply 就是这种产出（只剩 DB 行）
    pass_path.unlink()
    # conf 也换成别的内容：否则「apply 后 conf 仍等于原值」这条断言是恒真的
    conf.write_bytes(b"[remote-other]\ntype = local\n")

    applied = await site_restore_apply.apply_site_restore(app, plan.plan_fingerprint, table=table)

    assert applied.status == "success"
    assert pass_path.read_bytes() == REPO_SECRET
    assert stat.S_IMODE(pass_path.stat().st_mode) == 0o600
    assert conf.read_bytes() == b"[remote-default]\ntype = s3\n"


@pytest.mark.asyncio
async def test_apply_keeps_rclone_pass_when_pack_does_not_carry_it(tmp_path):
    """包内未携带 rclone.pass（conf 未加密）时不得删除目标机既有口令文件。

    「没带」和「该删」是两件事：把缺省当成删除会让源机 conf 未加密的场景把目标机
    的 conf 口令抹掉（§13.1 裁决只在包内带了口令时落盘）。
    """
    app, settings, _db = _make_app(tmp_path)
    Path(settings.rclone_config).write_bytes(b"[remote-default]\ntype = s3\n")
    rclone_pass = resolve_pass_path(settings)
    rclone_pass.write_bytes(b"keep-me")

    report = await site_restore.export_site_pack(app, PASSWORD)
    _stage, table, plan = await _plan(app, report.pack)
    applied = await site_restore_apply.apply_site_restore(app, plan.plan_fingerprint, table=table)

    assert applied.status == "success"
    assert rclone_pass.read_bytes() == b"keep-me"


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


# ---------------------------------------------------------------- 6 批次 2：正确性与安全
# P1-1 逐单元失败隔离 / P1-2 失败也清理 / P1-4 热生效四钩子 / P1-6 conf 按写集
# 过滤 / P0-7 两码文案拆分 / 崩溃收敛「部分单元已写」中间态。


@pytest.mark.asyncio
async def test_apply_isolates_failed_unit_and_continues(tmp_path, monkeypatch):
    """P1-1：一个单元写入失败只回退该单元，其余单元继续执行、报告逐单元留痕。

    变异验证的目标用例：把逐单元事务改回「单事务整批」或让失败直接中止，
    本用例必须跑红（见 CHANGELOG 的批次 2 变异验证记录）。
    """
    from app.db.repositories import restore_repo as rr

    app, settings, _db = _make_app(tmp_path, repo_ids=("default", "r2"))
    report = await site_restore.export_site_pack(app, PASSWORD)
    stage, table, plan = await _plan(app, report.pack)
    entry = table.get(plan.plan_fingerprint)
    total_units = len(entry.selected_unit_ids)
    assert total_units >= 4  # 2 个 repo 单元 + global + admin

    original = rr.RestoreRepo.replace_unit
    calls: list[WriteSet] = []

    async def _flaky(self, tx, ws, state):
        calls.append(ws)
        if len(calls) == 2:
            # 异常原文故意带 config key 名：S3 要求它绝不进报告 / 审计 / 日志。
            raise ValueError("写集越界：config:secret_key 不在本次选中单元内")
        return await original(self, tx, ws, state)

    monkeypatch.setattr(rr.RestoreRepo, "replace_unit", _flaky)

    applied = await site_restore_apply.apply_site_restore(
        app, plan.plan_fingerprint, table=table
    )

    assert len(calls) == total_units              # 失败之后仍把剩余单元跑完
    assert applied.status == "failed"
    assert len(applied.units) == total_units      # 逐单元报告齐全（含失败单元）
    failed = [unit for unit in applied.units if unit["status"] == "failed"]
    assert len(failed) == 1
    assert "写入失败" in failed[0]["reason"]
    blob = json.dumps(applied.as_response(), ensure_ascii=False)
    assert "secret_key" not in blob and "写集越界" not in blob   # S3 零泄漏
    # owner 裁决：写入已按单元原子完成 → 恢复点仍可整体回滚
    assert restore_fs.list_restore_points(settings)[0]["phase"] == "committed"
    # P1-2：失败也删暂存 / plan（DEK 真丢），P0-7：登记为「已清除」
    assert len(table) == 0
    assert restore_fs.staged_pack_ids(settings) == ()
    assert table.was_cleared(stage.pack_id)


@pytest.mark.asyncio
async def test_apply_cancellation_also_clears_staging_and_plan(tmp_path, monkeypatch):
    """P1-2：取消也是终态，CancelledError 原样抛出且暂存 / plan 不留 DEK。"""
    app, _settings, _db = _make_app(tmp_path)
    report = await site_restore.export_site_pack(app, PASSWORD)
    stage, table, plan = await _plan(app, report.pack)

    from app.db.repositories import restore_repo as rr

    async def _cancel(*_args, **_kwargs):
        raise asyncio.CancelledError

    # CancelledError 是 BaseException，不会被逐单元循环的 except Exception 吞掉，
    # 会一路传到 apply 的取消分支 → finally 仍必须完成清理。
    monkeypatch.setattr(rr.RestoreRepo, "replace_unit", _cancel)
    with pytest.raises(asyncio.CancelledError):
        await site_restore_apply.apply_site_restore(app, plan.plan_fingerprint, table=table)
    assert len(table) == 0
    assert restore_fs.staged_pack_ids(app.state.settings) == ()
    assert table.was_cleared(stage.pack_id)


def test_restore_point_files_does_not_touch_conf_when_global_not_selected(tmp_path):
    """P1-6 反向 sha256 断言：未选 global 时 conf 字节前后全等（R-028-06）。"""
    import hashlib

    _app, settings, _db = _make_app(tmp_path)
    conf = Path(settings.rclone_config)
    conf.write_bytes(b"[target]\ntype = s3\n")
    before = hashlib.sha256(conf.read_bytes()).hexdigest()
    point = {
        "state": {
            "file_faces": {
                "passfiles": ["default"], "conf": False, "rclone_pass": False,
            }
        },
        "files": {
            "rclone.conf": b"[from-pack]\ntype = local\n",
            "rclone.pass": b"pack-secret",
            "passfiles/default/password": b"old-secret",
        },
    }

    site_restore_apply._restore_point_files(settings, point)

    assert hashlib.sha256(conf.read_bytes()).hexdigest() == before
    # 写集内的口令文件仍照常还原
    assert settings.passfile_path("default").read_bytes() == b"old-secret"


@pytest.mark.asyncio
async def test_hot_reload_rebuilds_all_runtime_channels(tmp_path, monkeypatch):
    """P1-4：日志级别 / busy_timeout / 时区 / conf 加密态四通道全部重建。"""
    from app.services import log_control, rclone_crypto
    from app.services import rclone as rclone_mod

    app, settings, _db = _make_app(tmp_path)
    state = app.state
    calls: dict[str, object] = {}
    values = {
        "timezone": "Asia/Shanghai",
        "log.level": "DEBUG",
        "db.busy_timeout_ms": "4321",
    }

    async def _get(key):
        return values.get(key)

    async def _busy(value):
        calls["busy_timeout"] = value

    state.config_repo.get_value = _get
    state.db.apply_busy_timeout = _busy
    state.restic.set_timezone = lambda value: calls.__setitem__("timezone", value)
    monkeypatch.setattr(
        log_control, "apply_log_level", lambda value: calls.__setitem__("log_level", value)
    )
    monkeypatch.setattr(rclone_mod, "conf_encrypted", lambda _path: True)
    pass_path = tmp_path / "rclone.pass"
    pass_path.write_bytes(b"pass")
    monkeypatch.setattr(rclone_crypto, "resolve_pass_path", lambda _s: pass_path)
    monkeypatch.setattr(
        rclone_crypto, "set_password_command_env",
        lambda path: calls.__setitem__("conf_channel", str(path)),
    )
    monkeypatch.setattr(
        rclone_crypto, "clear_password_command_env",
        lambda: calls.__setitem__("conf_channel", "cleared"),
    )

    assert set(site_restore_apply._hot_reload_factories(app.state)) == set(
        site_restore_apply.HOT_RELOAD_HOOKS
    )
    await site_restore_apply._hot_reload(app, WriteSet())

    assert calls["timezone"] == "Asia/Shanghai"
    assert calls["log_level"] == "DEBUG"
    assert calls["busy_timeout"] == 4321
    assert calls["conf_channel"] == str(pass_path)

    # conf 回到明文态 → 通道必须清掉，不能沿用旧口令命令
    monkeypatch.setattr(rclone_mod, "conf_encrypted", lambda _path: False)
    await site_restore_apply._hot_reload(app, WriteSet())
    assert calls["conf_channel"] == "cleared"


def test_staged_loss_splits_cleared_and_expired():
    """P0-7：TTL 到期 / 显式清除两个 404 原因可区分（不新增错误码）。"""
    table = site_restore_plan.PlanTable()
    message, reason = site_restore_plan.staged_loss(table, "pack-1")
    assert reason == "staged_expired" and "重新上传" in message

    table.mark_cleared("pack-1")
    message, reason = site_restore_plan.staged_loss(table, "pack-1")
    assert reason == "staged_cleared" and "重新上传" in message
    # 未登记清除的其它包仍是「过期」，不因全局状态被串味
    assert site_restore_plan.staged_loss(table, "pack-2")[1] == "staged_expired"


def test_plan_expiry_message_asks_for_password_again():
    """P0-7：plan 过期文案补全「重输包口令 + 通常不必重新上传文件」。"""
    expired = SitePlanStaleError(stale=["expired"])
    assert "重新输入包口令" in expired.message
    assert "通常不必重新上传文件" in expired.message
    assert expired.data["stale"] == ["expired"]
    swapped = SitePlanStaleError(stale=["pack"])
    assert "重新输入包口令" not in swapped.message


def test_source_text_has_no_hardcoded_plan_minutes():
    """R-028-11〔v1.4〕：源码文案里「15 + 分钟」组合出现次数 = 0。"""
    import re

    from app import constants

    text = Path(constants.__file__).read_text(encoding="utf-8")
    assert re.search(r"15\s*(?:min|分钟)", text, re.IGNORECASE) is None


def test_unit_convergence_detects_partial_state():
    """P1-1 硬约束：_db_matches 语义比对能判「部分单元已写」中间态。"""
    unit_write_sets = [
        {"repo_ids": ["default"], "config_keys": [], "admin": False, "forms": False},
        {"repo_ids": ["r2"], "config_keys": [], "admin": False, "forms": False},
    ]
    target = {"repos": [
        {"id": "default", "name": "新-default"}, {"id": "r2", "name": "新-r2"},
    ]}
    tables = {"repos": [
        {"id": "default", "name": "旧-default"}, {"id": "r2", "name": "旧-r2"},
    ]}
    snapshot = {"target": target, "tables": tables}

    assert site_restore_apply._unit_convergence(
        {"repos": list(target["repos"])}, snapshot, unit_write_sets
    ) == "committed"
    assert site_restore_apply._unit_convergence(
        {"repos": list(tables["repos"])}, snapshot, unit_write_sets
    ) == "restored"
    # 混合态必须判 partial（旧整批比对会误判成 manual → 退回人工处置）
    mixed = {"repos": [
        {"id": "default", "name": "新-default"}, {"id": "r2", "name": "旧-r2"},
    ]}
    assert site_restore_apply._unit_convergence(
        mixed, snapshot, unit_write_sets
    ) == "partial"
    tampered = {"repos": [
        {"id": "default", "name": "被外部改过"}, {"id": "r2", "name": "旧-r2"},
    ]}
    assert site_restore_apply._unit_convergence(
        tampered, snapshot, unit_write_sets
    ) == "manual"


@pytest.mark.asyncio
async def test_converge_async_auto_restores_partial(tmp_path):
    """P1-1：崩在逐单元事务之间 → 启动期确定性收敛到操作前（不落人工处置）。"""
    app, settings, db = await _converge_app(tmp_path)
    try:
        repo = RestoreRepo(db)
        ws = WriteSet(repo_ids=("default",), admin=True)
        await db.write("UPDATE repos SET name = ? WHERE id = 'default'", ("旧",))
        await db.write("UPDATE admin_account SET password_hash = ? WHERE id = 1", ("old-hash",))
        old_rows = await repo.snapshot_write_set(ws)
        await db.write("UPDATE repos SET name = ? WHERE id = 'default'", ("新",))
        await db.write("UPDATE admin_account SET password_hash = ? WHERE id = 1", ("new-hash",))
        target_rows = await repo.snapshot_write_set(ws)
        # 混合现场：repo 单元已写、admin 单元还没写
        await db.write("UPDATE admin_account SET password_hash = ? WHERE id = 1", ("old-hash",))

        target = {
            "repos": target_rows["repos"],
            "admin_account": target_rows["admin_account"],
        }
        pid = restore_fs.create_restore_point(
            settings, kind="restore", unit_names=["默认仓库", "管理员账户"],
            plan_fingerprint="fp-partial", manifest_short="abc123def456",
            write_set=json.loads(ws.as_json()), tables=old_rows, target=target,
            files={},
            unit_write_sets=[
                json.loads(WriteSet(repo_ids=("default",)).as_json()),
                json.loads(WriteSet(admin=True).as_json()),
            ],
            file_faces={"passfiles": [], "conf": False, "rclone_pass": False},
        )
        run_id = await repo.create_run(
            kind="restore", plan_fingerprint="fp-partial", write_set=ws,
            restore_point_id=pid,
        )
        await repo.update_run_report(
            run_id, json.dumps({"run_id": run_id, "status": "running"}),
            status="running", restore_point_id=pid,
        )

        results = await site_restore_apply.converge_on_startup_async(app)

        assert results[0].verdict == site_restore_apply.CONV_RESTORED
        assert "部分单元已写入" in results[0].detail
        assert restore_fs.read_restore_point(settings, pid)["state"]["phase"] == "interrupted"
        row = await db.fetch_one("SELECT name FROM repos WHERE id = 'default'")
        assert row["name"] == "旧"
        admin = await db.fetch_one("SELECT password_hash FROM admin_account WHERE id = 1")
        assert admin["password_hash"] == "old-hash"
        run = await repo.get_run(run_id)
        assert run["status"] == "interrupted"
        assert run["finished_at"]
        # _unit_convergence 的输入确实被写进恢复点（不是靠测试注入的临时状态）
        assert len(restore_fs.read_restore_point(settings, pid)["state"]["unit_write_sets"]) == 2
    finally:
        await db.close()


def test_normalize_rows_digest_composite_key_order_independent():
    """等价基线①：复合排序键下，同主键多行的输入顺序不影响摘要。

    表单类数据以 (remote, field) 为复合唯一键；崩溃收敛恒传 tuple 键。
    若合并后的实现把 tuple 塌成单键，同 remote 多行会顺序不定 → 误判 partial。
    """
    a = [
        {"remote": "r1", "field": "a", "value": "1"},
        {"remote": "r1", "field": "b", "value": "2"},
        {"remote": "r2", "field": "a", "value": "3"},
    ]
    b = [a[2], a[0], a[1]]
    changed = [dict(row) for row in a]
    changed[1]["value"] = "CHANGED"

    key = ("remote", "field")
    da = site_restore_apply.normalize_rows_digest(a, sort_key=key)
    assert da == site_restore_apply.normalize_rows_digest(b, sort_key=key)
    assert da != site_restore_apply.normalize_rows_digest(changed, sort_key=key)


def test_normalize_rows_digest_tolerates_empty_and_none_rows():
    """等价基线②：空列表与空行容忍，恢复点快照含 None 时不崩溃且结果确定。"""
    empty = site_restore_apply.normalize_rows_digest([], sort_key="id")
    none_list = site_restore_apply.normalize_rows_digest(None, sort_key="id")
    assert empty == none_list, "None 列表应等价于空列表"
    with_none_row = site_restore_apply.normalize_rows_digest(
        [{"id": "x", "name": "A"}, None], sort_key="id"
    )
    assert isinstance(with_none_row, str) and len(with_none_row) == 64
    assert with_none_row == site_restore_apply.normalize_rows_digest(
        [None, {"id": "x", "name": "A"}], sort_key="id"
    ), "None 行参与排序后结果须确定"


def test_normalize_rows_digest_str_key_equals_single_tuple_key():
    """等价基线③：单字符串键与单元素元组键产出相同摘要。

    前后比对门传单字符串键、崩溃收敛传 tuple；合并后统一实现下两者必须等价，
    否则闸门③ 的既有判定会漂移。
    """
    rows = [
        {"id": "b", "name": "B"},
        {"id": "a", "name": "A"},
    ]
    as_str = site_restore_apply.normalize_rows_digest(rows, sort_key="id")
    as_tuple = site_restore_apply.normalize_rows_digest(rows, sort_key=("id",))
    assert as_str == as_tuple


def test_normalize_rows_digest_golden_value():
    """等价基线④：钉住旧实现产出的真实摘要值（独立真源，非关系断言）。

    前三条只断言「关系」（顺序无关 / 空值确定 / 键形态等价），若有人改了
    json.dumps 参数或哈希算法仍会全绿。本条用拆分前实现在固定输入上算出的
    字面量作锚，任何序列化/算法漂移都会变红。
    """
    rows = [
        {"id": "b", "name": "B", "updated_at": "2026-01-01"},
        {"id": "a", "name": "A", "updated_at": "2099-12-31", "last_run_at": "x"},
    ]
    assert (
        site_restore_apply.normalize_rows_digest(rows, sort_key="id")
        == "11467b6a5b7ecc245fae96bde53d9b238d45c3bab747dada607e54bbb78e7e04"
    )
