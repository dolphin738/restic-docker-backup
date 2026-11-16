"""全站恢复 v2 数据层（W3）单测——A1/A5 事务纪律 + 域外零触碰 + 迁移幂等。

锁死七条不变量（方案 §10.9.4–10.9.7 / ADR 0004 D7·D8·验收表）：
① 迁移 0011 建 site_restore_runs 表、user_version 推进、幂等重跑零副作用；
② plan_probe 零写入、不写审计，返回同一时刻快照；
③ snapshot_write_set 与 replace_unit 由同一份 WriteSet 驱动（抄集 = 写集）；
   jobs 旧行必须抄（D8）；
④ replace_unit 按域先删后插、清表顺序不触外键（jobs → backup_tasks → repos）；
⑤ 未触碰面 sha256 前后全等（test_untouched_units_sha256_unchanged 的数据层版）；
⑥ write_set.assert_target 越界抛错（机器闸门①）；
⑦ site_restore_runs 的 create / get / active / update_report 与「不含凭据」纪律。

测试用 Database(tmp_path/...)，与 test_site_repo 同构；临时文件由 pytest tmp_path
夹具管理（WSL 侧运行，遵守工作区与同步约定）。
"""

from __future__ import annotations

import json

import pytest

from app.db.database import Database
from app.db.repositories.restore_repo import RUN_ACTIVE, RestoreRepo, WriteSet

ADMIN_HASH = "$argon2id$v=19$m=65536,t=3,p=4$packed-hash"
SECRET = "SuperSecretRepoPass-42"   # 不得出现在 site_restore_runs 任何列


async def _new_db(tmp_path, *, with_extra_repo: bool = True) -> Database:
    """建库并灌一份「目标机既有数据」（含跨表外键引用 + 未选中仓库 r2）。"""
    db = Database(tmp_path / "restore.db")
    await db.connect()
    await db.write("UPDATE repos SET url = ? WHERE id = 'default'", ("/repo/default",))
    if with_extra_repo:
        await db.write(
            "INSERT INTO repos (id, name, url, created_at) VALUES ('r2', '异地仓库', '/repo2', ?)",
            ("2026-01-01T00:00:00Z",),
        )
    await db.write(
        "INSERT INTO backup_tasks (id, repo_id, name, tag, sources, excludes, created_at, updated_at) "
        "VALUES (3, 'default', '既有任务', 'task-3', '[\"/sources/etc\"]', '[]', ?, ?)",
        ("2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
    )
    await db.write(
        "INSERT INTO backup_tasks (id, repo_id, name, tag, sources, excludes, created_at, updated_at) "
        "VALUES (4, 'r2', '异地任务', 'task-4', '[\"/sources/data\"]', '[]', ?, ?)",
        ("2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
    )
    await db.write(
        "INSERT INTO jobs (id, type, status, trigger, log_path, created_at, repo_id, task_id) "
        "VALUES ('j1', 'backup', 'success', 'manual', '/data/jobs/j1.log', ?, 'default', 3)",
        ("2026-01-01T00:00:00Z",),
    )
    await db.write(
        "INSERT INTO jobs (id, type, status, trigger, log_path, created_at, repo_id, task_id) "
        "VALUES ('j2', 'backup', 'success', 'manual', '/data/jobs/j2.log', ?, 'r2', 4)",
        ("2026-01-01T00:00:00Z",),
    )
    await db.write(
        "INSERT INTO config (key, value, source, updated_at) VALUES ('timezone', 'UTC', 'ui', ?)",
        ("2026-01-01T00:00:00Z",),
    )
    await db.write(
        "INSERT INTO config (key, value, source, updated_at) VALUES ('log.level', 'INFO', 'ui', ?)",
        ("2026-01-01T00:00:00Z",),
    )
    await db.write(
        "INSERT INTO admin_account (id, password_hash, must_change, bootstrap_shown, updated_at) "
        "VALUES (1, ?, 1, 0, ?)",
        ("$argon2id$old-hash", "2026-01-01T00:00:00Z"),
    )
    await db.write(
        "INSERT INTO rclone_credential_forms (remote, field, obscured, value_sha256, updated_at) "
        "VALUES ('backup', 'pass', 1, 'old-digest', ?)",
        ("2026-01-01T00:00:00Z",),
    )
    return db


def _state(*, repo_id: str = "default") -> dict:
    """一份最小可导入的 data 块内容（config 值已是存储形态）。"""
    return {
        "repos": [
            {
                "id": repo_id, "name": "搬来的仓库", "url": "/repo/new",
                "host_tag": None, "url_source": "ui", "host_tag_source": "ui",
                "created_at": "2026-11-10T00:00:00Z", "deleted_at": None,
            }
        ],
        "backup_tasks": [
            {
                "id": 3, "repo_id": repo_id, "name": "搬来的任务", "enabled": 1,
                "tag": "task-3", "sources": '["/sources/etc"]', "excludes": "[]",
                "created_at": "2026-11-10T00:00:00Z", "updated_at": "2026-11-10T00:00:00Z",
            }
        ],
        "config": [
            {"key": "timezone", "value": "Asia/Shanghai", "source": "env", "updated_at": "2026-11-10T00:00:00Z"},
        ],
        "rclone_credential_forms": [
            {"remote": "backup", "field": "pass", "obscured": 1,
             "value_sha256": "new-digest", "updated_at": "2026-11-10T00:00:00Z"},
        ],
        "admin_account": {"password_hash": ADMIN_HASH, "must_change": 0},
    }


def _codes_for_default() -> WriteSet:
    return WriteSet(
        repo_ids=("default",), config_keys=("timezone",), admin=True, forms=True,
    )


# ---------------------------------------------------------------- ① 迁移 0011


async def test_migration_0011_creates_table_and_advances_version(tmp_path):
    db = Database(tmp_path / "m.db")
    await db.connect()

    assert await db.user_version() == 13  # M1：0012 墓碑表推进 schema 版本
    tables = {
        str(row["name"])
        for row in await db.fetch_all("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert "site_restore_runs" in tables
    columns = {
        str(row["name"])
        for row in await db.fetch_all("PRAGMA table_info(site_restore_runs)")
    }
    assert {
        "id", "kind", "status", "plan_fingerprint", "write_set_json",
        "report_json", "restore_point_id", "error", "started_at", "finished_at", "created_at",
    } <= columns
    await db.close()


async def test_migration_0011_is_idempotent(tmp_path):
    db = Database(tmp_path / "m.db")
    await db.connect()
    assert await db.migrate() == 0
    assert await db.migrate() == 0
    assert await db.user_version() == 13  # M1：0012 墓碑表推进 schema 版本
    await db.close()


async def test_migration_0011_reconnect_does_not_reapply(tmp_path):
    path = tmp_path / "m.db"
    db1 = Database(path)
    await db1.connect()
    await db1.close()
    db2 = Database(path)
    await db2.connect()
    assert await db2.user_version() == 13
    assert await db2.migrate() == 0
    await db2.close()


async def test_migration_index_exists(tmp_path):
    db = Database(tmp_path / "m.db")
    await db.connect()
    indexes = {
        str(row["name"])
        for row in await db.fetch_all("SELECT name FROM sqlite_master WHERE type = 'index'")
    }
    assert "idx_site_restore_runs_status_created" in indexes
    await db.close()


async def test_migration_0012_creates_tombstone_table(tmp_path):
    """M1：墓碑表独立建表、字段齐全、重跑幂等（不写进 site_restore_runs）。"""
    db = Database(tmp_path / "m.db")
    await db.connect()
    assert await db.user_version() == 13
    tables = {
        str(row["name"])
        for row in await db.fetch_all("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert "site_restore_point_evictions" in tables
    columns = {
        str(row["name"])
        for row in await db.fetch_all("PRAGMA table_info(site_restore_point_evictions)")
    }
    assert {"point_id", "evicted_at", "reason", "phase_at_evict"} <= columns
    assert await db.migrate() == 0
    await db.close()


async def test_migration_0013_removes_dump_config_rows(tmp_path):
    """R-019 下架：0013 删除 dump.* 配置行，保留其它键且重跑幂等。"""
    db = Database(tmp_path / "m.db")
    await db.connect()
    for key, value in (("dump.enabled", "1"), ("dump.password", "plain"), ("notify.webhook.url", "https://hook")):
        await db.write(
            "INSERT INTO config (key, value, source, updated_at) VALUES (?, ?, 'ui', ?)",
            (key, value, "2026-11-17T00:00:00Z"),
        )
    # 回退版本游标到 12，模拟「从旧库升级」：下一轮 migrate 必须重放 0013 并删行。
    await db.write("PRAGMA user_version = 12")
    assert await db.migrate() == 1
    assert await db.user_version() == 13
    keys = {str(row["key"]) for row in await db.fetch_all("SELECT key FROM config")}
    assert "dump.enabled" not in keys and "dump.password" not in keys
    assert "notify.webhook.url" in keys
    await db.close()


# ---------------------------------------------------------------- ② plan_probe 零写入


async def test_plan_probe_returns_snapshot_with_zero_writes(tmp_path):
    db = await _new_db(tmp_path)
    repo = RestoreRepo(db)

    before = await repo.untouched_digest(WriteSet())
    snapshot = await repo.plan_probe()
    after = await repo.untouched_digest(WriteSet())

    assert before == after  # plan_probe 零业务写入
    assert snapshot["schema_version"] == 13  # plan_probe 直接读 PRAGMA user_version
    assert snapshot["counts"]["repos"] == 2
    assert snapshot["counts"]["backup_tasks"] == 2
    assert snapshot["counts"]["jobs"] == 2
    assert set(snapshot["repo_ids"]) == {"default", "r2"}
    assert snapshot["active_jobs"] == []
    assert snapshot["admin_present"] is True
    await db.close()


async def test_plan_probe_reports_active_jobs(tmp_path):
    db = await _new_db(tmp_path)
    await db.write(
        "INSERT INTO jobs (id, type, status, trigger, log_path, created_at, repo_id) "
        "VALUES ('j3', 'backup', 'running', 'manual', '/tmp/x.log', ?, 'default')",
        ("2026-01-03T00:00:00Z",),
    )
    snapshot = await RestoreRepo(db).plan_probe()

    assert [row["id"] for row in snapshot["active_jobs"]] == ["j3"]
    await db.close()


# ---------------------------------------------------------------- ③ 抄集 = 写集


async def test_snapshot_covers_exactly_write_set_and_includes_jobs(tmp_path):
    db = await _new_db(tmp_path)
    repo = RestoreRepo(db)
    write_set = _codes_for_default()

    snap = await repo.snapshot_write_set(write_set)

    assert [row["id"] for row in snap["repos"]] == ["default"]          # r2 不在
    assert [row["id"] for row in snap["backup_tasks"]] == [3]           # task-4 不在
    assert [row["key"] for row in snap["config"]] == ["timezone"]       # log.level 不在
    assert [row["id"] for row in snap["jobs"]] == ["j1"]                 # j2 不在（D8 必须抄 j1）
    assert len(snap["admin_account"]) == 1
    assert len(snap["rclone_credential_forms"]) == 1
    await db.close()


async def test_snapshot_empty_write_set_is_empty(tmp_path):
    db = await _new_db(tmp_path)
    snap = await RestoreRepo(db).snapshot_write_set(WriteSet())

    assert all(rows == [] for rows in snap.values())
    await db.close()


# ---------------------------------------------------------------- ④ 域内替换 / FK 安全


async def test_replace_unit_replaces_only_selected_domain(tmp_path):
    db = await _new_db(tmp_path)
    repo = RestoreRepo(db)
    write_set = _codes_for_default()

    async with db.transaction() as tx:
        counts = await repo.replace_unit(tx, write_set, _state())

    assert counts == {"repos": 1, "backup_tasks": 1, "config": 1, "forms": 1, "admin": 1}
    assert (await db.fetch_one("SELECT name FROM repos WHERE id = 'default'"))["name"] == "搬来的仓库"
    assert (await db.fetch_one("SELECT name FROM repos WHERE id = 'r2'"))["name"] == "异地仓库"
    assert (await db.fetch_one("SELECT name FROM backup_tasks WHERE id = 3"))["name"] == "搬来的任务"
    assert (await db.fetch_one("SELECT name FROM backup_tasks WHERE id = 4"))["name"] == "异地任务"
    assert (await db.fetch_one("SELECT value FROM config WHERE key = 'timezone'"))["value"] == "Asia/Shanghai"
    assert (await db.fetch_one("SELECT value FROM config WHERE key = 'log.level'"))["value"] == "INFO"
    assert (await db.fetch_one("SELECT password_hash FROM admin_account WHERE id = 1"))[0] == ADMIN_HASH
    await db.close()


async def test_replace_unit_deletes_selected_jobs_but_keeps_unselected(tmp_path):
    """jobs 只删选中仓库的行（外键要求），未选仓库的 jobs 行数不变（R-028-06）。"""
    db = await _new_db(tmp_path)
    repo = RestoreRepo(db)

    async with db.transaction() as tx:
        await repo.replace_unit(tx, _codes_for_default(), _state())

    remaining = [str(row["id"]) for row in await db.fetch_all("SELECT id FROM jobs ORDER BY id")]
    assert remaining == ["j2"]
    await db.close()


async def test_replace_unit_task_tag_is_recomputed_from_id(tmp_path):
    db = await _new_db(tmp_path)

    async with db.transaction() as tx:
        await RestoreRepo(db).replace_unit(tx, _codes_for_default(), _state())

    row = await db.fetch_one("SELECT id, tag FROM backup_tasks WHERE id = 3")
    assert row["tag"] == "task-3"
    await db.close()


async def test_replace_unit_runtime_columns_are_not_trusted(tmp_path):
    """dry_run_pending / last_run_at 属运行期列，不信任包内值（与 site_repo 同口径）。"""
    db = await _new_db(tmp_path)
    state = _state()
    state["backup_tasks"][0]["dry_run_pending"] = 1
    state["backup_tasks"][0]["last_run_at"] = "2099-01-01T00:00:00Z"

    async with db.transaction() as tx:
        await RestoreRepo(db).replace_unit(tx, _codes_for_default(), state)

    row = await db.fetch_one("SELECT dry_run_pending, last_run_at FROM backup_tasks WHERE id = 3")
    assert int(row["dry_run_pending"]) == 0
    assert row["last_run_at"] is None
    await db.close()


# ---------------------------------------------------------------- ⑤ 域外零触碰（机器闸门③）


async def test_untouched_units_sha256_unchanged(tmp_path):
    """ADR 0004 验收表同名用例的数据层版：未选单元的 DB 行 sha256 前后全等。"""
    db = await _new_db(tmp_path)
    repo = RestoreRepo(db)
    write_set = _codes_for_default()

    before = await repo.untouched_digest(write_set)
    async with db.transaction() as tx:
        await repo.replace_unit(tx, write_set, _state())
    after = await repo.untouched_digest(write_set)

    assert before == after, "域外零触碰被破坏：未选单元的 DB 行发生了变化"
    await db.close()


async def test_untouched_digest_changes_when_untouched_row_is_mutated(tmp_path):
    """反向护栏：摘要不是恒等函数——真的改了未触碰行必须被抓到。"""
    db = await _new_db(tmp_path)
    repo = RestoreRepo(db)
    write_set = _codes_for_default()

    before = await repo.untouched_digest(write_set)
    await db.write("UPDATE repos SET name = ? WHERE id = 'r2'", ("被偷偷改了",))
    after = await repo.untouched_digest(write_set)

    assert before["repos"] != after["repos"]
    await db.close()


# ---------------------------------------------------------------- ⑥ 写集越界（机器闸门①）


def test_write_set_assert_target_rejects_out_of_scope():
    write_set = WriteSet(repo_ids=("default",), config_keys=("timezone",))

    write_set.assert_target("repos", "default")  # 合法
    with pytest.raises(ValueError, match="写集越界"):
        write_set.assert_target("repos", "r2")
    with pytest.raises(ValueError, match="写集越界"):
        write_set.assert_target("config", "log.level")
    with pytest.raises(ValueError, match="写集越界"):
        write_set.assert_target("admin_account", "*")


async def test_replace_unit_refuses_out_of_scope_row_and_rolls_back(tmp_path):
    """state 里混入未勾选仓库 → assert_target 抛错 → **该单元**事务回滚，一条都不写。

    批次 2（P1-1）起 apply 是「逐单元独立事务」，整批不再共用一个事务：这里的
    「无任何半状态」只对本单元事务成立；单元之间的失败隔离（失败单元回滚、其余单元
    继续执行）由 test_apply_isolates_failed_unit_and_continues 覆盖。
    """
    db = await _new_db(tmp_path)
    repo = RestoreRepo(db)
    state = _state()
    state["repos"].append({"id": "r2", "name": "越界仓库"})
    before = await repo.untouched_digest(WriteSet())

    with pytest.raises(ValueError, match="写集越界"):
        async with db.transaction() as tx:
            await repo.replace_unit(tx, _codes_for_default(), state)

    after = await repo.untouched_digest(WriteSet())
    assert before == after  # 本单元事务整体回滚，无任何半状态
    assert (await db.fetch_one("SELECT name FROM repos WHERE id = 'default'"))["name"] != "搬来的仓库"
    await db.close()


def test_write_set_json_has_no_credentials():
    blob = _codes_for_default().as_json()

    assert SECRET not in blob
    assert "password" not in blob
    assert set(json.loads(blob)) == {"repo_ids", "config_keys", "admin", "forms"}


# ---------------------------------------------------------------- ⑦ site_restore_runs


async def test_create_get_and_active_runs(tmp_path):
    db = await _new_db(tmp_path)
    repo = RestoreRepo(db)

    run_id = await repo.create_run(
        kind="restore", plan_fingerprint="fp-001", write_set=_codes_for_default(),
        restore_point_id="20261110-abcdef",
    )
    row = await repo.get_run(run_id)

    assert row is not None
    assert row["status"] == "pending"
    assert row["kind"] == "restore"
    assert row["plan_fingerprint"] == "fp-001"
    assert row["restore_point_id"] == "20261110-abcdef"
    assert json.loads(row["write_set_json"])["repo_ids"] == ["default"]
    assert row["report_json"] == "{}"
    assert [active["id"] for active in await repo.active_runs()] == [run_id]
    # P0-2：E75 先建 pending 再复核，必须能排除自己那行，否则每次 apply 都自冲突
    assert await repo.active_runs(exclude_run_id=run_id) == []
    await db.close()


async def test_active_runs_excludes_only_itself(tmp_path):
    """排除自身不等于放开互斥：别的在跑作业仍要拦住（P0-2 的反向断言）。"""
    db = await _new_db(tmp_path)
    repo = RestoreRepo(db)
    mine = await repo.create_run(kind="restore", plan_fingerprint="fp-a", write_set=_codes_for_default())
    other = await repo.create_run(kind="restore", plan_fingerprint="fp-b", write_set=_codes_for_default())

    remaining = [row["id"] for row in await repo.active_runs(exclude_run_id=mine)]
    assert remaining == [other]
    await db.close()


async def test_run_record_contains_no_credentials(tmp_path):
    """S3：site_restore_runs 任何列不得含凭据值 / 口令 / 包原文。"""
    db = await _new_db(tmp_path)
    repo = RestoreRepo(db)
    run_id = await repo.create_run(kind="restore", plan_fingerprint="fp", write_set=_codes_for_default())

    raw = await db.fetch_one("SELECT * FROM site_restore_runs WHERE id = ?", (run_id,))
    blob = "|".join(str(value) for value in dict(raw).values())
    assert SECRET not in blob
    assert "enc:v2:" not in blob
    assert ADMIN_HASH not in blob
    await db.close()


async def test_get_run_missing_returns_none(tmp_path):
    db = await _new_db(tmp_path)
    assert await RestoreRepo(db).get_run("no-such-run") is None
    await db.close()


async def test_update_run_report_and_finish(tmp_path):
    db = await _new_db(tmp_path)
    repo = RestoreRepo(db)
    run_id = await repo.create_run(kind="restore", plan_fingerprint="fp", write_set=WriteSet())

    await repo.update_run_report(run_id, '{"units":[]}', status="running")
    row = await repo.get_run(run_id)
    assert row["status"] == "running"
    assert row["started_at"] is not None
    assert row["finished_at"] is None

    await repo.update_run_report(
        run_id, '{"units":[{"ok":true}]}', status="success",
        restore_point_id="20261110-xyz", finish=True,
    )
    row = await repo.get_run(run_id)
    assert row["status"] == "success"
    assert row["finished_at"] is not None
    assert row["restore_point_id"] == "20261110-xyz"
    assert await repo.active_runs() == []  # 终态不再是活跃作业
    await db.close()


async def test_active_runs_excludes_terminal_statuses(tmp_path):
    db = await _new_db(tmp_path)
    repo = RestoreRepo(db)
    r1 = await repo.create_run(kind="restore", plan_fingerprint="fp1", write_set=WriteSet())
    r2 = await repo.create_run(kind="rollback", plan_fingerprint="fp2", write_set=WriteSet())
    await repo.update_run_report(r1, "{}", status="success", finish=True)

    active = {row["id"] for row in await repo.active_runs()}
    assert r2 in active and r1 not in active
    assert RUN_ACTIVE == ("running", "pending")
    await db.close()


# ---------------------------------------------------------------- A5 事务纪律


async def test_replace_unit_cannot_call_write_inside_transaction(tmp_path):
    """A5：事务进行中调用 Database.write() 必须抛错（防事务静默腰斩）。"""
    db = await _new_db(tmp_path)

    with pytest.raises(RuntimeError, match="事务进行中禁止调用 write"):
        async with db.transaction():
            await db.write("UPDATE repos SET name = 'x' WHERE id = 'r2'")
    await db.close()
