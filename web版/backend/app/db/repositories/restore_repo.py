"""全站恢复 v2 的数据层（W3，A1 唯一 SQL 出口 / A5 全部写经 Database.transaction）。

职责（方案 §10.9.4–10.9.7、ADR 0004 D7/D8）：本模块只碰 DB，不读也不写任何文件
（口令文件 / rclone.conf / rclone.pass 由 W4 的 restore_fs 在事务外处理）。四种能力：

- plan_probe()：**零写入**读目标机现状（schema / 计数 / 活跃作业），供 W5 组装
  target_fingerprint；不写审计（援 restore.preview 先例）。
- snapshot_write_set(write_set)：按**同一份 write_set** 抄下将被覆盖的旧行，供恢复点
  db.json.tables（ADR 0003「抄集 = 写集」不变量，机器闸门②）。jobs 旧行必须抄。
- replace_unit(tx, write_set, state)：按域先删后插（机器闸门①：每次写前
  write_set.assert_target，越界抛错由调用方回退该单元）。调用方负责开事务，本方法
  事务内**只有 SQL、无非 SQL await**（A5）。
- untouched_digest(write_set)：未触碰面 DB 行的规范化 sha256（机器闸门③，报告
  untouched[].digest_ok 由自动化测试断言前后全等）。
- run 记录：site_restore_runs 表（迁移 0011）的 create / get / update_report /
  active，供 W6 apply 的异步作业与互斥双保险。

列清单单一真源：backup_tasks 复用 task_repo._COLUMNS / _SEED_DEFAULTS / _serialize /
TaskRepo.generate_tag（W11 不删 task_repo）；repos / config / forms / admin / jobs 的列
在本模块定义（W11 起本模块为唯一持有者，故不构成第二份真源）。

归属判定不在这里：write_set.config_keys 由调用方按 services/crypto.py 的 owner_of() /
is_sensitive() 派生（§10.9.4 唯一实现点），本模块不手抄 cred. 前缀、不复制判定。

S3：write_set_json / report_json 只记单元标识、显示名、计数与结果；仓储层不校验内容，
但**绝不**把口令、凭据值、包原文写进 site_restore_runs（该表也不进全站包）。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from app.constants import ACTIVE_JOB_STATUSES
from app.db.database import Database, Tx
from app.db.repositories import task_repo
from app.db.repositories.task_repo import TaskRepo
from app.utils.time import utc_iso
from app.utils.ulid import new_ulid

__all__ = [
    "RUN_ACTIVE",
    "RUN_TERMINAL",
    "WriteSet",
    "RestoreRepo",
]

# site_restore_runs.status：与 JobRunner 六态同形（不含 cancelled——apply 不提供 cancel，
# §10.9.5）。活跃态用于互斥冲突判定，终态用于 SSE 收流。
RUN_STATUSES = ("pending", "running", "success", "failed", "interrupted")
RUN_ACTIVE = ("running", "pending")
RUN_TERMINAL = ("success", "failed", "interrupted")

# 六张纳入表（§1.1）；jobs 只抄不恢复（不进全站包），但外键要求 apply 先删它。
_REPO_COLUMNS = (
    "id", "name", "url", "host_tag", "url_source", "host_tag_source", "created_at", "deleted_at",
)
_CONFIG_COLUMNS = ("key", "value", "source", "updated_at")
_FORM_COLUMNS = ("remote", "field", "obscured", "value_sha256", "updated_at")
_ADMIN_COLUMNS = ("password_hash", "must_change")
_JOB_SELECT = (
    "SELECT id, type, status, trigger, repo_id, created_at, started_at FROM jobs ORDER BY id"
)
# jobs 旧行的完整列清单（snapshot_write_set 抄录与 W7 restore_jobs 回写共用，单一真源）
_JOB_COLUMNS = (
    "id", "type", "status", "trigger", "repo_id", "policy_id", "task_id",
    "snapshot_id", "bytes_done", "files_done", "skipped_count",
    "last_event_id", "log_path", "summary", "started_at", "finished_at",
    "exit_code", "created_at",
)

# 快照规范化忽略的运行期列：这些列在 apply 前后本就会变（ADR 0004 崩溃收敛判定口径
# 「忽略 updated_at 之外的运行期列」）。比对只针对业务内容，避免假差异。
_VOLATILE_COLUMNS = frozenset({"updated_at", "last_run_at", "last_seen_at", "dry_run_pending"})


def _rows_digest(rows: Sequence[Mapping[str, Any]], *, sort_key: str) -> str:
    """规范化 sha256：行按主键排序、忽略运行期列、json 键排序无空白（比对口径唯一真源）。"""
    normalized = [
        {key: value for key, value in sorted(row.items()) if key not in _VOLATILE_COLUMNS}
        for row in sorted(rows, key=lambda row: str(row.get(sort_key, "")))
    ]
    payload = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class WriteSet:
    """本次 apply 的写集（域外零触碰的**单一真源**）。

    同一份 write_set 必须同时驱动 snapshot_write_set 的 SELECT、replace_unit 的
    DELETE/INSERT 与 untouched_digest 的过滤——ADR 0003「抄集 = 写集」不变量。

    Attributes:
        repo_ids: 选中的 repo 单元对应的仓库标识；其 backup_tasks / jobs 由此外键派生
            （不在选择面里，避免第二份真源）。
        config_keys: global 单元持有的配置键清单（由调用方按 crypto.owner_of 派生）。
        admin: 是否触碰 admin 单元（仅触碰时清会话，由 W6 编排）。
        forms: 是否触碰 rclone_credential_forms（global 单元的整表替换）。
    """

    repo_ids: tuple[str, ...] = ()
    config_keys: tuple[str, ...] = ()
    admin: bool = False
    forms: bool = False

    def targets(self) -> frozenset[str]:
        """计划内会被 DELETE/INSERT 触及的目标（诊断 / 指纹用；不含凭据值）。"""
        out = {f"repo:{repo_id}" for repo_id in self.repo_ids}
        out |= {f"config:{key}" for key in self.config_keys}
        if self.admin:
            out.add("admin:*")
        if self.forms:
            out.add("rclone_credential_forms:*")
        return frozenset(out)

    def as_json(self) -> str:
        """写集的可存档形态（site_restore_runs.write_set_json；不含凭据）。"""
        return json.dumps(
            {"repo_ids": list(self.repo_ids), "config_keys": list(self.config_keys),
             "admin": self.admin, "forms": self.forms},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        )

    def assert_target(self, table: str, key: str) -> None:
        """机器闸门①：写前断言目标落在写集内，越界抛 ValueError（调用方据此回退该单元）。

        每次 DELETE/INSERT 前调用，保证「勾了什么 = 动了什么」不是口头承诺。
        """
        if table in ("repos", "backup_tasks", "jobs"):
            allowed = set(self.repo_ids)
        elif table == "config":
            allowed = set(self.config_keys)
        elif table == "rclone_credential_forms":
            allowed = {"*"} if self.forms else set()
        elif table == "admin_account":
            allowed = {"*"} if self.admin else set()
        else:
            allowed = set()
        if key not in allowed:
            raise ValueError(f"写集越界：{table}:{key} 不在本次选中单元内（域外零触碰）")


class RestoreRepo:
    """全站恢复 v2 的数据层仓储（六张纳入表 + site_restore_runs 作业记录）。"""

    def __init__(self, db: Database) -> None:
        """绑定进程内唯一写连接。"""
        self._db = db

    # ---------------------------------------------------------------- plan_probe（零写入）

    async def plan_probe(self) -> dict[str, Any]:
        """目标机现状（供 W5 组装 target_fingerprint；**零写入、不写审计**）。

        用 transaction 包住多次 SELECT，保证返回的计数与活跃作业属于同一时刻
        （沿用 W11 迁入本模块的 dump_state 一致快照口径）。

        P0-3 追加两项「覆盖项能不能说出被替换了什么」的原料（都只有计数 / 键名，
        不含任何凭据值）：``repo_stats``（每仓库的任务数与历史作业数）与
        ``config_keys_with_value``（**有值**的配置键名，供上层用 ``crypto.owner_of``
        归桶——归属判定不在本模块，避免第二份 cred 前缀实现）。

        批次 9 / R-028-12 追加 ``repo_task_names``：每仓库的**任务显示名**（只有名字，
        不含任务 id / 源路径 / 策略字段）。名称只供 plan 响应展示层做并排差异，绝不进
        ``present_units`` / ``target_fingerprint``；键名与凭据值仍不出本模块。
        """
        async with self._db.transaction():
            version_row = await self._db.fetch_one("PRAGMA user_version")
            counts = {
                "repos": await self._scalar("SELECT COUNT(*) FROM repos"),
                "backup_tasks": await self._scalar("SELECT COUNT(*) FROM backup_tasks"),
                "config": await self._scalar("SELECT COUNT(*) FROM config"),
                "jobs": await self._scalar("SELECT COUNT(*) FROM jobs"),
                "rclone_credential_forms": await self._scalar(
                    "SELECT COUNT(*) FROM rclone_credential_forms"
                ),
            }
            repo_ids = [
                str(row["id"])
                for row in await self._db.fetch_all("SELECT id FROM repos ORDER BY id")
            ]
            placeholders = ", ".join("?" * len(ACTIVE_JOB_STATUSES))
            active_rows = await self._db.fetch_all(
                f"SELECT id, type, status, created_at FROM jobs WHERE status IN ({placeholders}) "
                "ORDER BY created_at",
                tuple(ACTIVE_JOB_STATUSES),
            )
            admin_present = await self._scalar("SELECT COUNT(*) FROM admin_account") > 0
            repo_stats = await self._per_repo_counts()
            config_keys_with_value = tuple(
                str(row["key"])
                for row in await self._db.fetch_all(
                    "SELECT key FROM config WHERE value IS NOT NULL AND value != '' ORDER BY key"
                )
            )
            task_names: dict[str, list[str]] = {}
            for row in await self._db.fetch_all(
                "SELECT repo_id, name FROM backup_tasks ORDER BY repo_id, id"
            ):
                task_names.setdefault(str(row["repo_id"]), []).append(str(row["name"] or ""))
        return {
            "schema_version": int(version_row[0]) if version_row else 0,
            "counts": counts,
            "repo_ids": tuple(repo_ids),
            "repo_stats": repo_stats,
            "repo_task_names": task_names,
            "config_keys_with_value": config_keys_with_value,
            "active_jobs": [dict(row) for row in active_rows],
            "admin_present": admin_present,
        }

    async def _per_repo_counts(self) -> dict[str, dict[str, int]]:
        """每仓库的任务数 / 历史作业数（覆盖项「将被替换：N 任务」的原料）。"""
        stats: dict[str, dict[str, int]] = {}
        for table, bucket in (("backup_tasks", "tasks"), ("jobs", "jobs")):
            rows = await self._db.fetch_all(
                f"SELECT repo_id, COUNT(*) AS n FROM {table} GROUP BY repo_id"
            )
            for row in rows:
                repo_id = str(row["repo_id"])
                stats.setdefault(repo_id, {"tasks": 0, "jobs": 0})[bucket] = int(row["n"])
        return stats

    async def _scalar(self, sql: str) -> int:
        row = await self._db.fetch_one(sql)
        return int(row[0]) if row else 0

    async def repo_ids(self) -> tuple[str, ...]:
        """在用仓库标识清单（导出侧「勾选是否落在真实仓库上」的前置校验，零写入）。

        只读 id 一列：导出要在读口令文件**之前**就判掉未知标识，否则「勾了一个不存在
        的仓库」会被下游误报成「该仓库缺口令文件」。
        """
        async with self._db.transaction():
            rows = await self._db.fetch_all("SELECT id FROM repos ORDER BY id")
        return tuple(str(row["id"]) for row in rows)

    async def dump_state(self) -> dict[str, Any]:
        """导出侧一致快照（W11：从旧 SiteRepo 迁入，v2 唯一只读快照入口）。

        事务内取 schema_version / config / repos / tasks / admin / forms，保证五张表
        属于同一时刻；tasks 是原始行（含运行期列），剔除策略由 W4 编排层处理。
        """
        task_select = (
            "SELECT " + ", ".join(task_repo._COLUMNS) + " FROM backup_tasks ORDER BY id"
        )
        repo_select = "SELECT " + ", ".join(_REPO_COLUMNS) + " FROM repos ORDER BY id"
        form_select = (
            "SELECT remote, field, obscured, value_sha256, updated_at "
            "FROM rclone_credential_forms ORDER BY remote, field"
        )
        async with self._db.transaction():
            config = [
                dict(row)
                for row in await self._db.fetch_all(
                    "SELECT key, value, source FROM config ORDER BY key"
                )
            ]
            repos = [dict(row) for row in await self._db.fetch_all(repo_select)]
            tasks = [dict(row) for row in await self._db.fetch_all(task_select)]
            admin_row = await self._db.fetch_one(
                "SELECT password_hash, must_change FROM admin_account WHERE id = 1"
            )
            forms = [dict(row) for row in await self._db.fetch_all(form_select)]
            version_row = await self._db.fetch_one("PRAGMA user_version")
        return {
            "schema_version": int(version_row[0]) if version_row else 0,
            "config": config,
            "repos": repos,
            "tasks": tasks,
            "admin": dict(admin_row) if admin_row is not None else None,
            "forms": forms,
        }

    # ---------------------------------------------------------------- 写集快照（抄集 = 写集）

    async def snapshot_write_set(self, write_set: WriteSet) -> dict[str, Any]:
        """按 write_set 抄下将被覆盖的旧行（恢复点 db.json.tables；机器闸门②）。

        返回六张表的旧行列表（repos / backup_tasks / config / admin_account /
        rclone_credential_forms / jobs）。**jobs 旧行必须抄**：apply 会删选中仓库的 jobs
        行（外键要求），不抄则「回滚到本次之前」丢执行历史（ADR 0004 D8）。
        """
        repo_ids = list(write_set.repo_ids)
        config_keys = list(write_set.config_keys)
        async with self._db.transaction():
            repos = await self._fetch_in("repos", "id", repo_ids, _REPO_COLUMNS)
            tasks = await self._fetch_in(
                "backup_tasks", "repo_id", repo_ids, task_repo._COLUMNS
            )
            config = await self._fetch_in("config", "key", config_keys, _CONFIG_COLUMNS)
            admin = (
                [dict(row) for row in await self._db.fetch_all(
                    "SELECT password_hash, must_change FROM admin_account WHERE id = 1"
                )]
                if write_set.admin
                else []
            )
            forms = (
                [dict(row) for row in await self._db.fetch_all(
                    "SELECT remote, field, obscured, value_sha256, updated_at "
                    "FROM rclone_credential_forms ORDER BY remote, field"
                )]
                if write_set.forms
                else []
            )
            jobs = await self._fetch_in("jobs", "repo_id", repo_ids, _JOB_COLUMNS)
        return {
            "repos": repos,
            "backup_tasks": tasks,
            "config": config,
            "admin_account": admin,
            "rclone_credential_forms": forms,
            "jobs": jobs,
        }

    async def _fetch_in(
        self, table: str, key_column: str, keys: Sequence[str], columns: Sequence[str]
    ) -> list[dict[str, Any]]:
        """按主键/外键集合取行（SQL 字面量拼装，值全走 ? 占位符）。空集返回 []。"""
        if not keys:
            return []
        placeholders = ", ".join("?" * len(keys))
        sql = (
            f"SELECT {', '.join(columns)} FROM {table} "
            f"WHERE {key_column} IN ({placeholders}) ORDER BY {key_column}, 1"
        )
        return [dict(row) for row in await self._db.fetch_all(sql, tuple(keys))]

    # ---------------------------------------------------------------- 域内替换（唯一写入口）

    async def replace_unit(
        self, tx: Tx, write_set: WriteSet, state: Mapping[str, Any]
    ) -> dict[str, int]:
        """按域先删后插（单事务；提交/回滚由调用方的 transaction() 负责）。

        机器闸门①：每次 DELETE/INSERT 前 write_set.assert_target，越界抛 ValueError，
        调用方据此回退该单元并继续后续单元（§10.9.5）。事务内**只有 SQL**（A5）。

        Args:
            tx: 事务句柄（本方法不提交）。
            write_set: 本次写集（与 snapshot_write_set 同一份）。
            state: 已解密的 data 块内容，键为 repos / backup_tasks / config /
                admin_account / rclone_credential_forms。config[].value 必须是**存储形态**
                （明文/密文由调用方在事务外用 ConfigRepo.encode_for_storage 算好）。
                jobs 不在 state 内（不进包、不恢复），只删不插。

        Returns:
            各表写入行数：repos / backup_tasks / config / forms / admin。
        """
        now = utc_iso()
        repo_ids = list(write_set.repo_ids)
        config_keys = list(write_set.config_keys)

        # ---- 先删（外键安全顺序）：jobs → backup_tasks → repos → config → forms ----
        # jobs.repo_id NOT NULL REFERENCES repos(id) 无 ON DELETE 级联，不先删就删不掉 repos。
        for table, key_column, keys in (
            ("jobs", "repo_id", repo_ids),
            ("backup_tasks", "repo_id", repo_ids),
            ("repos", "id", repo_ids),
            ("config", "key", config_keys),
        ):
            for key in keys:
                write_set.assert_target(table, key)
            if keys:
                placeholders = ", ".join("?" * len(keys))
                await tx.execute(
                    f"DELETE FROM {table} WHERE {key_column} IN ({placeholders})", tuple(keys)
                )
        if write_set.forms:
            write_set.assert_target("rclone_credential_forms", "*")
            await tx.execute("DELETE FROM rclone_credential_forms")

        # ---- 后插（FK 安全顺序）：repos → backup_tasks → config → forms → admin ----
        repos = 0
        for row in state.get("repos") or ():
            repo_id = str(row.get("id") or "")
            write_set.assert_target("repos", repo_id)
            await tx.execute(
                "INSERT INTO repos (id, name, url, host_tag, url_source, host_tag_source, "
                "created_at, deleted_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    repo_id, str(row.get("name") or repo_id), row.get("url"),
                    row.get("host_tag"), str(row.get("url_source") or "ui"),
                    str(row.get("host_tag_source") or "ui"),
                    str(row.get("created_at") or now), row.get("deleted_at"),
                ),
            )
            repos += 1

        tasks = 0
        for row in state.get("backup_tasks") or ():
            repo_id = str(row.get("repo_id") or "")
            write_set.assert_target("backup_tasks", repo_id)
            values = _task_values(row)
            columns = list(values)
            placeholders = ", ".join("?" * len(columns))
            await tx.execute(
                f"INSERT INTO backup_tasks ({', '.join(columns)}) VALUES ({placeholders})",
                tuple(task_repo._serialize(values[key]) for key in columns),
            )
            tasks += 1

        config = 0
        for row in state.get("config") or ():
            key = str(row.get("key") or "")
            write_set.assert_target("config", key)
            await tx.execute(
                "INSERT INTO config (key, value, source, updated_at) VALUES (?, ?, ?, ?)",
                (key, row.get("value"), str(row.get("source") or "ui"), now),
            )
            config += 1

        forms = 0
        if write_set.forms:
            for row in state.get("rclone_credential_forms") or ():
                await tx.execute(
                    "INSERT INTO rclone_credential_forms "
                    "(remote, field, obscured, value_sha256, updated_at) VALUES (?, ?, ?, ?, ?)",
                    (
                        str(row.get("remote") or ""), str(row.get("field") or ""),
                        1 if row.get("obscured") else 0,
                        str(row.get("value_sha256") or ""), str(row.get("updated_at") or now),
                    ),
                )
                forms += 1

        admin = 0
        if write_set.admin:
            write_set.assert_target("admin_account", "*")
            row = state.get("admin_account")
            if row:
                await tx.execute(
                    "UPDATE admin_account SET password_hash = ?, must_change = ?, "
                    "bootstrap_shown = 1, bootstrap_password_hash = NULL, "
                    "failed_attempts = 0, lock_level = 0, locked_until = NULL, "
                    "updated_at = ? WHERE id = 1",
                    (
                        str(row.get("password_hash") or ""),
                        1 if row.get("must_change") else 0, now,
                    ),
                )
                admin += 1

        return {
            "repos": repos, "backup_tasks": tasks, "config": config,
            "forms": forms, "admin": admin,
        }

    async def restore_jobs(
        self, tx: Tx, write_set: WriteSet, rows: Sequence[Mapping[str, Any]]
    ) -> int:
        """回滚专用：把 ``jobs`` 旧行插回写集内（ADR 0004 D8）。

        apply 会删选中仓库的 jobs 行（外键要求），故「回滚到本次之前」必须连同
        执行历史一起恢复，否则回滚承诺不成立。列清单与 ``snapshot_write_set``
        共用 ``_JOB_COLUMNS``，不另写第二份。

        调用方须与 ``replace_unit`` 同事务、且在其**之后**执行：那时 backup_tasks
        已按旧行插好，jobs.task_id 的外键才成立。每行写入前过写集白名单断言。

        Returns:
            插回的行数。
        """
        count = 0
        for row in rows:
            repo_id = str(row.get("repo_id") or "")
            write_set.assert_target("jobs", repo_id)
            columns = [key for key in _JOB_COLUMNS if key in row]
            placeholders = ", ".join("?" * len(columns))
            await tx.execute(
                f"INSERT INTO jobs ({', '.join(columns)}) VALUES ({placeholders})",
                tuple(row[key] for key in columns),
            )
            count += 1
        return count

    # ---------------------------------------------------------------- 未触碰面对账（机器闸门③）

    async def untouched_digest(self, write_set: WriteSet) -> dict[str, str]:
        """未触碰面 DB 行的规范化 sha256（报告 untouched[].digest_ok；机器闸门③）。

        apply 前后各调一次，逐表断言全等即证明「域外零触碰」。过滤口径与
        snapshot_write_set 同源：写集内的行排除，写集外的行按主键排序后取摘要。
        """
        excluded_repos = set(write_set.repo_ids)
        excluded_keys = set(write_set.config_keys)
        async with self._db.transaction():
            repos = [
                dict(row) for row in await self._db.fetch_all(
                    "SELECT id, name, url, host_tag, url_source, host_tag_source, "
                    "created_at, deleted_at FROM repos ORDER BY id"
                )
                if str(row["id"]) not in excluded_repos
            ]
            tasks = [
                dict(row) for row in await self._db.fetch_all(
                    "SELECT " + ", ".join(task_repo._COLUMNS) + " FROM backup_tasks ORDER BY id"
                )
                if str(row["repo_id"]) not in excluded_repos
            ]
            config = [
                dict(row) for row in await self._db.fetch_all(
                    "SELECT key, value, source, updated_at FROM config ORDER BY key"
                )
                if str(row["key"]) not in excluded_keys
            ]
            jobs = [
                dict(row) for row in await self._db.fetch_all(_JOB_SELECT)
                if str(row["repo_id"]) not in excluded_repos
            ]
            forms = (
                []
                if write_set.forms
                else [
                    dict(row) for row in await self._db.fetch_all(
                        "SELECT remote, field, obscured, value_sha256, updated_at "
                        "FROM rclone_credential_forms ORDER BY remote, field"
                    )
                ]
            )
            admin = (
                []
                if write_set.admin
                else [
                    dict(row) for row in await self._db.fetch_all(
                        "SELECT password_hash, must_change FROM admin_account WHERE id = 1"
                    )
                ]
            )
        return {
            "repos": _rows_digest(repos, sort_key="id"),
            "backup_tasks": _rows_digest(tasks, sort_key="id"),
            "config": _rows_digest(config, sort_key="key"),
            "jobs": _rows_digest(jobs, sort_key="id"),
            "rclone_credential_forms": _rows_digest(forms, sort_key="remote"),
            "admin_account": _rows_digest(admin, sort_key="password_hash"),
        }

    # ---------------------------------------------------------------- site_restore_runs

    async def create_run(
        self,
        *,
        kind: str,
        plan_fingerprint: str,
        write_set: WriteSet,
        restore_point_id: str | None = None,
    ) -> str:
        """新建一条 apply 作业记录，返回 run_id（ULID）。"""
        run_id = new_ulid()
        await self._db.write(
            "INSERT INTO site_restore_runs "
            "(id, kind, status, plan_fingerprint, write_set_json, report_json, "
            "restore_point_id, error, started_at, finished_at, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id, kind, "pending", plan_fingerprint, write_set.as_json(), "{}",
                restore_point_id, None, None, None, utc_iso(),
            ),
        )
        return run_id

    async def get_run(self, run_id: str) -> dict[str, Any] | None:
        """按 id 读一条作业记录（刷新页面靠它拿完整现状，SSE 只是加速）。"""
        row = await self._db.fetch_one(
            "SELECT id, kind, status, plan_fingerprint, write_set_json, report_json, "
            "restore_point_id, error, started_at, finished_at, created_at "
            "FROM site_restore_runs WHERE id = ?",
            (run_id,),
        )
        return dict(row) if row is not None else None

    async def active_runs(self, *, exclude_run_id: str | None = None) -> list[dict[str, Any]]:
        """活跃作业（互斥双保险之表内 status='running' / pending；JOB_CONFLICT 用）。

        Args:
            exclude_run_id: 要排除的作业 id。E75 的执行路径是「先建 pending run 再
                跑 apply」，不复核时排除自己就会命中自身、每次 apply 都 409 并留下
                永远 pending 的幽灵行（P0-2）；调用方必须传本次 run_id。
        """
        placeholders = ", ".join("?" * len(RUN_ACTIVE))
        sql = (
            "SELECT id, kind, status, created_at FROM site_restore_runs "
            f"WHERE status IN ({placeholders})"
        )
        params: list[Any] = list(RUN_ACTIVE)
        if exclude_run_id:
            sql += " AND id != ?"
            params.append(exclude_run_id)
        rows = await self._db.fetch_all(sql + " ORDER BY created_at", tuple(params))
        return [dict(row) for row in rows]

    async def finish_run_for_point(
        self,
        restore_point_id: str,
        *,
        status: str,
        report_json: str,
        error: str | None = None,
    ) -> int:
        """把绑定到该恢复点的活跃 run 置终态（崩溃收敛 P0-6：不许残留 pending/running）。

        只动 ``status IN RUN_ACTIVE`` 的行：已经是终态的行（例如 apply 成功后的
        success）不被启动期收敛改写。

        Returns:
            受影响行数（0 = 没有活跃 run 绑定该恢复点，调用方可走二级关联）。
        """
        placeholders = ", ".join("?" * len(RUN_ACTIVE))
        row = await self._db.fetch_one(
            f"SELECT COUNT(*) AS n FROM site_restore_runs "
            f"WHERE restore_point_id = ? AND status IN ({placeholders})",
            (restore_point_id, *RUN_ACTIVE),
        )
        if not row or not int(row["n"]):
            return 0
        await self._db.write(
            "UPDATE site_restore_runs SET status = ?, report_json = ?, error = ?, "
            f"finished_at = ? WHERE restore_point_id = ? AND status IN ({placeholders})",
            (status, report_json, error, utc_iso(), restore_point_id, *RUN_ACTIVE),
        )
        return int(row["n"])

    async def finish_runs_for_fingerprint(
        self,
        plan_fingerprint: str,
        *,
        status: str,
        report_json: str,
        error: str | None = None,
        restore_point_id: str | None = None,
    ) -> int:
        """按 ``plan_fingerprint`` 把活跃 run 置终态（崩溃收敛的**二级关联**，D4）。

        为什么需要它：主关联是 ``restore_point_id``，但真机取证出现过「恢复点已落盘、
        run 行还没绑上 point」的窗口（连线回写晚于建点）。run 行与恢复点 ``state.json``
        都有 ``plan_fingerprint``，崩溃后按它接管这条 run；顺带把连线补上（调用方传
        ``restore_point_id`` 时回写），让 UI 能从 run 跳到恢复点。

        互斥保证归因正确：同一 plan 同一时刻只有一个 apply，故「存在该指纹的恢复点」时，
        同指纹的活跃 run 只可能是创建该点的那条，不会被张冠李戴。

        Returns:
            受影响行数（0 = 没有需要接管的 run）。
        """
        placeholders = ", ".join("?" * len(RUN_ACTIVE))
        row = await self._db.fetch_one(
            f"SELECT COUNT(*) AS n FROM site_restore_runs "
            f"WHERE plan_fingerprint = ? AND status IN ({placeholders})",
            (plan_fingerprint, *RUN_ACTIVE),
        )
        if not row or not int(row["n"]):
            return 0
        assignments = "status = ?, report_json = ?, error = ?, finished_at = ?"
        params: list[Any] = [status, report_json, error, utc_iso()]
        if restore_point_id:
            assignments += ", restore_point_id = ?"
            params.append(restore_point_id)
        await self._db.write(
            f"UPDATE site_restore_runs SET {assignments} "
            f"WHERE plan_fingerprint = ? AND status IN ({placeholders})",
            (*params, plan_fingerprint, *RUN_ACTIVE),
        )
        return int(row["n"])

    async def interrupt_stale_runs(self, *, report_json: str, error: str) -> None:
        """启动期把**没有恢复点可对应**的活跃 run 置 interrupted（P0-6 兜底）。

        plan 表与后台任务都在进程内存里，进程退出即无存活执行者 —— 启动期看到的
        pending/running 行必然是上一次进程的残留，若不清掉会永久阻塞后续 apply
        （P0-2 的同源后果）。

        D4：只动 ``restore_point_id`` 为空的 run。有连线的 run 必须由收敛按恢复点的判决
        落终态（committed→success / 自动收敛→interrupted / manual→failed），否则
        「恢复点确实存在且已判定」会被写成「未执行任何写」，运维据此处置必错。
        """
        placeholders = ", ".join("?" * len(RUN_ACTIVE))
        await self._db.write(
            "UPDATE site_restore_runs SET status = 'interrupted', report_json = ?, "
            f"error = ?, finished_at = ? WHERE status IN ({placeholders}) "
            "AND (restore_point_id IS NULL OR restore_point_id = '')",
            (report_json, error, utc_iso(), *RUN_ACTIVE),
        )

    # ---------------------------------------------------------------- M1 存储清理（批次 6）

    async def purge_runs_older_than(self, cutoff: str, *, dry_run: bool = False) -> list[str]:
        """按 ``created_at`` 清理超期的**终态**作业行，返回被删的 run id（M1 缺口 ①）。

        活跃态（``running`` / ``pending``）永不删——与 ``JobRepo.purge_older_than``
        对 jobs 的口径一致：病态老化的运行中作业也不能被保留期抹掉。删除语句带
        二次状态谓词，防止「读到 id」与「真正删」之间状态被改成活跃。

        本方法是 ``site_restore_runs`` 的**唯一受控删除出口**（A1：SQL 不散到服务层）；
        ``retention.site_restore_runs_days <= 0`` 的不启用判定在调用方，不在本层。
        """
        rows = await self._db.fetch_all(
            "SELECT id FROM site_restore_runs WHERE created_at < ? "
            "AND status NOT IN (?, ?) ORDER BY created_at",
            (cutoff, *RUN_ACTIVE),
        )
        ids = [str(row["id"]) for row in rows]
        if not ids:
            return []
        if not dry_run:
            # M3 dry-run：候选 SELECT 共用，只跳过 DELETE（活跃态二次谓词仍属删除路径）
            placeholders = ", ".join("?" * len(ids))
            await self._db.write(
                f"DELETE FROM site_restore_runs WHERE id IN ({placeholders}) "
                "AND status NOT IN (?, ?)",
                (*ids, *RUN_ACTIVE),
            )
        return ids

    async def record_point_evictions(self, rows: Sequence[Mapping[str, Any]]) -> None:
        """写恢复点淘汰墓碑（迁移 0012）；同一点重复淘汰幂等，不产生第二行。

        ``rows`` 每项含 ``point_id / evicted_at / reason / phase_at_evict``；调用方
        已把 reason 归一到 ``constants.EVICT_REASON_*`` 短码，本层不校验内容但绝不
        接受凭据、目录路径或包原文（S3）。
        """
        for row in rows:
            await self._db.write(
                "INSERT OR IGNORE INTO site_restore_point_evictions "
                "(point_id, evicted_at, reason, phase_at_evict) VALUES (?, ?, ?, ?)",
                (
                    str(row["point_id"]), str(row["evicted_at"]),
                    str(row["reason"]), str(row["phase_at_evict"]),
                ),
            )

    async def list_point_evictions(self) -> list[dict[str, Any]]:
        """列出全部墓碑（按淘汰时间倒序），供恢复点列表派生 ``evicted`` 行。

        本表**不参与任何保留期清理**（M0 统一框架已落地，但按设计 §7 仍不引入
        墓碑自身的清理语义），故返回全量；墓碑行只有四个短码字段，体积可忽略。
        """
        rows = await self._db.fetch_all(
            "SELECT point_id, evicted_at, reason, phase_at_evict "
            "FROM site_restore_point_evictions ORDER BY evicted_at DESC"
        )
        return [dict(row) for row in rows]

    async def admin_password_hash(self) -> str | None:
        """当前管理员口令哈希（apply 自检只比 hash，永不比明文）。

        列名直取 ``row["password_hash"]``（sqlite3.Row 支持键取值）：用 ``dict(row).get``
        兜底会把「SQL 选错列」这类真实缺陷变成静默 None，进而让 admin 自检永远跳过。
        """
        row = await self._db.fetch_one(
            "SELECT password_hash FROM admin_account WHERE id = 1"
        )
        if row is None:
            return None
        value = row["password_hash"]
        return str(value) if value else None

    async def read_point_state(self, write_set: WriteSet) -> dict[str, Any]:
        """按恢复点写集读**当前** DB 行（崩溃收敛 P0-6 的读侧，只读零写入）。

        与 :meth:`snapshot_write_set` 同源同口径（同一份 write_set → 同一批行），
        故 ``converge_on_startup`` 可以把返回值与恢复点的 ``db.json.tables`` /
        ``db.json.target`` 直接逐表比对：抄集 = 写集 = 比对集。
        """
        return await self.snapshot_write_set(write_set)

    async def clear_sessions(self) -> None:
        """触碰 admin 单元时清空会话（R-028-10；A1 唯一 SQL 出口）。

        未触碰管理员单元时 W6 不调用本方法，会话保持、不登出。
        """
        await self._db.write("DELETE FROM sessions")

    async def update_run_report(
        self,
        run_id: str,
        report_json: str,
        *,
        status: str | None = None,
        error: str | None = None,
        restore_point_id: str | None = None,
        finish: bool = False,
    ) -> None:
        """每单元开始/结束覆盖 report_json；finish=True 时补终态与 finished_at。"""
        now = utc_iso()
        assignments = ["report_json = ?"]
        params: list[Any] = [report_json]
        if status is not None:
            assignments.append("status = ?")
            params.append(status)
        if error is not None:
            assignments.append("error = ?")
            params.append(error)
        if restore_point_id is not None:
            assignments.append("restore_point_id = ?")
            params.append(restore_point_id)
        if finish:
            assignments.append("finished_at = ?")
            params.append(now)
        else:
            assignments.append("started_at = COALESCE(started_at, ?)")
            params.append(now)
        params.append(run_id)
        await self._db.write(
            f"UPDATE site_restore_runs SET {', '.join(assignments)} WHERE id = ?",
            tuple(params),
        )


def _task_values(row: Mapping[str, Any]) -> dict[str, Any]:
    """把包内任务行整理成 backup_tasks 列字典（复用 task_repo 单一真源）。

    白名单 + 缺列补默认 + tag 按 id 重算 + 运行期列（dry_run_pending /
    last_run_at）不信包内值；W11 起本函数是 backup_tasks 恢复侧唯一整理点。
    """
    values = {key: row[key] for key in task_repo._COLUMNS if key in row}
    for key, default in task_repo._SEED_DEFAULTS.items():
        values.setdefault(key, default)
    values["dry_run_pending"] = 0
    values["last_run_at"] = None
    raw_id = values.get("id")
    if raw_id is None:
        raise ValueError("全站包任务缺少 id（任务 id 是快照 tag 的来源，§1.6-3）")
    task_id = int(raw_id)
    values["id"] = task_id
    values["tag"] = TaskRepo.generate_tag(task_id)
    return values
