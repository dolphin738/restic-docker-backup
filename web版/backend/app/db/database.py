"""SQLite 访问层（§7.7 / R-010）：aiosqlite 单例 + WAL + user_version 幂等迁移器。

工程约定（方案 §5）：
- ``journal_mode=WAL`` + ``busy_timeout``（默认 5000ms，可经 ``settings.db_busy_timeout_ms`` 覆盖）+
  ``foreign_keys=ON``；
- 单写连接：全部写操作经 :meth:`Database.write` 串行化（SQLite 单写多读，规避 SQLITE_BUSY）；
- schema 版本由 ``PRAGMA user_version`` 记录，启动时按序执行 ``migrations/000N_*.sql``，
  每个文件一个事务、幂等可重复执行；
- 多语句原子性只经 :meth:`Database.transaction`（候选 1）：单写连接是全局排他的，
  事务内**不得** await 任何 IO/子进程；事务中调用 :meth:`Database.write` 会抛
  ``WriteBusyError``（``RuntimeError`` 子类，那会把事务静默腰斩），须改用
  :meth:`Tx.execute` 或给仓储方法传 ``tx``；「尽力而为」的写（会话滑动续期）可以
  捕获它跳过本次写，业务写不许吞。
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import aiosqlite

from app.constants import DB_BUSY_TIMEOUT_MS

logger = logging.getLogger(__name__)

_MIGRATIONS_DIR = Path(__file__).parent / "migrations"

_DB_INSTANCE: Database | None = None


class WriteBusyError(RuntimeError):
    """事务窗口内禁止 ``write()``（**受控**的“写不进去”，可以被调用方跳过）。

    与裸 ``RuntimeError`` 分开的理由（D1）：**尽力而为**的写（会话滑动续期、过期会话
    行清理）撞上事务窗口时应当“跳过本次写、请求照常放行”，而不是把一次带鉴权的读请求
    变成 500。守卫本身一个字都不放松：该抛还是抛，只是抛得可识别。

    注意：业务写（建会话、审计、业务数据）**不得**吞掉本异常——那等于静默丢写。
    """


class Database:
    """aiosqlite 单例封装：唯一持有连接的对象。"""

    def __init__(
        self,
        db_path: str | Path,
        migrations_dir: str | Path | None = None,
        busy_timeout_ms: int | None = None,
    ) -> None:
        """构造数据库对象（尚未建立连接）。

        Args:
            db_path: SQLite 文件路径，如 ``/data/restic.db``。
            migrations_dir: 迁移脚本目录；缺省为本模块同级 ``migrations/``。
            busy_timeout_ms: 锁等待超时（毫秒）；缺省取 ``settings.db_busy_timeout_ms``
                （该字段默认取 ``constants.DB_BUSY_TIMEOUT_MS``）。留 ``None`` 以便
                测试直接 ``Database(path)`` 构造时无需注入 settings。
        """
        self.db_path = Path(db_path)
        self.migrations_dir = Path(migrations_dir) if migrations_dir else _MIGRATIONS_DIR
        self._busy_timeout_ms = busy_timeout_ms
        self._conn: aiosqlite.Connection | None = None
        self._in_transaction = False
        # 事务归属任务：区分「同任务嵌套」（必须拒绝）与「跨任务并发」（按锁串行）。
        # asyncio.Lock 不可重入且无 owner，单靠标志会把并发事务误判成嵌套（D9 回归发现）。
        self._tx_owner: asyncio.Task | None = None
        # 事务入口互斥：单写连接上并发 BEGIN 会直接 OperationalError
        # （实测：两条并发事务的第二条报 "cannot start a transaction within a transaction"）。
        # 与 A5 同精神——写本来就串行，事务更不允许重叠。
        self._tx_lock = asyncio.Lock()

    @property
    def busy_timeout_ms(self) -> int:
        """实际生效的锁等待超时；未显式注入时读 settings（失败则回退常量）。"""
        if self._busy_timeout_ms is not None:
            return self._busy_timeout_ms
        try:
            from app.settings import get_settings

            return int(get_settings().db_busy_timeout_ms)
        except Exception:  # noqa: BLE001 - 启动早期或测试裸构造时回退默认值
            # 回退本身合理，但要留痕：settings 存在却读失败属于配置错误，
            # 静默吞掉会让"改了环境变量没生效"这类问题无从排查。
            logger.warning("settings.db_busy_timeout_ms 读取失败，回退默认值 %sms", DB_BUSY_TIMEOUT_MS)
            return DB_BUSY_TIMEOUT_MS

    async def apply_busy_timeout(self, value: int) -> None:
        """运行期刷新锁等待超时（E07 ``db.busy_timeout_ms`` 热生效）。

        PRAGMA busy_timeout 是**连接级**设置，故已连接时对当前连接重放一遍；
        新连接（重连后）取 property 的同一份值，前后一致。

        Args:
            value: 锁等待毫秒数（调用方已做值域校验，此处只信 int）。
        """
        self._busy_timeout_ms = value
        if self._conn is not None:
            # value 为 int，f-string 无注入面；与 connect() 的 PRAGMA 同一写法
            await self._conn.execute(f"PRAGMA busy_timeout={value}")
            await self._conn.commit()

    # ---------------------------------------------------------------- 生命周期

    async def connect(self) -> None:
        """建立连接、应用 PRAGMA 并执行迁移（幂等）。"""
        if self._conn is not None:
            return
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        # WAL 与 busy_timeout 为库级持久化设置；foreign_keys 为连接级，须每次连接开启
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")
        await conn.execute("PRAGMA foreign_keys=ON")
        await conn.commit()
        self._conn = conn
        applied = await self.migrate()
        if applied:
            logger.info("数据库迁移完成：应用 %d 个脚本，当前 user_version=%d", applied, await self.user_version())

    async def close(self) -> None:
        """关闭连接（幂等）。"""
        if self._conn is None:
            return
        await self._conn.close()
        self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        """返回已建立的连接；未连接时抛错。"""
        if self._conn is None:
            raise RuntimeError("Database 尚未连接，请先调用 connect()")
        return self._conn

    # ---------------------------------------------------------------- 迁移器

    async def user_version(self) -> int:
        """返回当前 schema 版本（``PRAGMA user_version``）。"""
        row = await self.fetch_one("PRAGMA user_version")
        return int(row[0]) if row else 0

    async def migrate(self) -> int:
        """按序执行未应用的迁移脚本。

        Returns:
            本次实际应用的脚本数量（0 表示已是最新）。
        """
        current = await self.user_version()
        scripts = sorted(
            self.migrations_dir.glob("*.sql"),
            key=lambda p: _script_index(p.name),
        )
        applied = 0
        for script in scripts:
            version = _script_index(script.name)
            if version <= current:
                continue
            sql = script.read_text(encoding="utf-8")
            # 每个脚本包在一个事务内：BEGIN … COMMIT（DDL 均以 IF NOT EXISTS 书写，可重复执行）
            await self.conn.executescript(f"BEGIN;\n{sql}\nCOMMIT;")
            await self.conn.execute(f"PRAGMA user_version = {version}")
            await self.conn.commit()
            logger.info("已应用迁移脚本 %s（user_version=%d）", script.name, version)
            applied += 1
        return applied

    # ---------------------------------------------------------------- 事务（候选 1）

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[Tx]:
        """多语句原子写（候选 1 批次 0）：``BEGIN IMMEDIATE`` … ``COMMIT`` / ``ROLLBACK``。

        单写连接是**全局排他**的，故事务必须短：事务内禁止 await 任何 IO/子进程，
        只允许连续发 SQL。事务期间 :meth:`write` 抛 ``WriteBusyError``（防静默腰斩），
        仓储方法须走 :meth:`Tx.execute` 或接收 ``tx`` 参数。

        D9：``_in_transaction`` 在 ``BEGIN IMMEDIATE`` **之前**置位。旧实现先
        ``await conn.execute("BEGIN IMMEDIATE")`` 再置标志，这个 await 窗口里并发的
        ``write()`` 能通过标志检查——轻则 BEGIN 撞 "cannot start a transaction within
        a transaction"（apply 被打死），重则 write 的 ``commit()`` 把事务提前提交
        （静默腰斩）。置位提前 + write 持锁重查（见下）把「检查-执行」整体原子化。

        Yields:
            :class:`Tx`：事务内的执行句柄（只执行，不提交）。

        Raises:
            RuntimeError: 同一任务内嵌套调用（跨任务并发事务按锁串行，不在此列）。
        """
        current = asyncio.current_task()
        if self._in_transaction and self._tx_owner is current:
            # 先查标志再抢锁：嵌套会死锁（asyncio.Lock 不可重入），必须显式报错。
            # owner 判定（D9 回归发现）：跨任务的并发事务是合法排队，不得误判成嵌套。
            raise RuntimeError("已有事务在进行中，不支持嵌套事务")
        async with self._tx_lock:
            conn = self.conn
            self._in_transaction = True
            self._tx_owner = current
            try:
                # BEGIN 若本身失败（外部干扰），finally 仍会把标志复位；rollback 对
                # 无活动事务的连接是 no-op，不会误伤
                await conn.execute("BEGIN IMMEDIATE")
                yield Tx(conn)
            except BaseException:
                await conn.rollback()
                raise
            else:
                await conn.commit()
            finally:
                self._in_transaction = False
                self._tx_owner = None

    async def write(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        """执行写语句并提交（全部写经此方法串行化）。

        事务进行中调用本方法抛 ``WriteBusyError``——write 的 ``commit()`` 会把事务
        静默腰斩，且**不报错**，属于只在生产才暴露的隐性 bug（候选 1 决策 2）。

        D9：检查-执行必须原子。旧实现「查标志（不持锁）→ execute → commit」与
        ``transaction()`` 的 BEGIN/置位存在两种致命交错：①write 的隐式 BEGIN 先落，
        事务的 ``BEGIN IMMEDIATE`` 报错；②事务 BEGIN 完成但标志未置位的窗口里 write
        通过检查，其 ``commit()`` 把事务提前提交。修法：**快路径**（事务体内直接拒，
        不拿锁——asyncio.Lock 不可重入，先拿锁会把「事务内误用 write」变成死锁）
        + **持锁后重查**（真正的检查-执行原子化）。守卫语义不变：该拦的照拦。

        Args:
            sql: 带 ``?`` 占位符的 SQL。
            params: 绑定参数。

        Raises:
            WriteBusyError: 处于 :meth:`transaction` 之中（``RuntimeError`` 子类；
                **尽力而为**的写可以捕获它跳过本次写，业务写不许吞）。
        """
        if self._in_transaction:
            # 快路径：事务体内必拒。不拿锁（不可重入），否则这里会死锁而不是报错。
            raise WriteBusyError(
                "事务进行中禁止调用 write()（会把事务静默腰斩），请用 Tx.execute"
            )
        async with self._tx_lock:
            # 持锁后重查（D9）：拿到锁只说明没有并发事务「正在 BEGIN」，还要排除
            # 「检查之后、拿锁之前」标志被置位的交错——重查让检查-执行整体原子。
            if self._in_transaction:
                raise WriteBusyError(
                    "事务进行中禁止调用 write()（会把事务静默腰斩），请用 Tx.execute"
                )
            conn = self.conn
            await conn.execute(sql, params)
            await conn.commit()

    async def fetch_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        """执行查询并返回全部行（无匹配时返回空列表）。"""
        async with self.conn.execute(sql, params) as cursor:
            rows = await cursor.fetchall()
        return list(rows)

    async def fetch_one(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        """执行查询并返回首行（无匹配时返回 None）。"""
        async with self.conn.execute(sql, params) as cursor:
            return await cursor.fetchone()

    async def last_insert_id(self) -> int:
        """返回最近一次 INSERT 的自增 id（audit_logs 写入后取用）。"""
        row = await self.fetch_one("SELECT last_insert_rowid() AS id")
        return int(row["id"]) if row else 0


class Tx:
    """事务内的执行句柄：只执行，不提交（提交/回滚由 :meth:`Database.transaction` 负责）。

    仓储写方法统一接受可选 ``tx: Tx | None``：给了走 :meth:`execute`，不给走
    :meth:`Database.write`（各自提交）。仓储层仍是唯一 SQL 出口（A7 不破）。
    """

    def __init__(self, conn: aiosqlite.Connection) -> None:
        """绑定到已开启事务的连接。

        Args:
            conn: 已 ``BEGIN`` 的连接。
        """
        self._conn = conn

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        """在事务内执行一条写语句（不提交）。

        Args:
            sql: 带 ``?`` 占位符的 SQL。
            params: 绑定参数。
        """
        await self._conn.execute(sql, params)


def _script_index(filename: str) -> int:
    """从迁移脚本文件名提取版本号（``0001_init.sql`` → 1）。"""
    return int(filename.split("_", 1)[0])


async def init_database(db_path: str | Path | None = None) -> Database:
    """初始化（或复用）进程内数据库单例并建立连接。

    Args:
        db_path: 数据库文件路径；缺省取 ``settings.db_path``。

    Returns:
        已连接并完成迁移的 :class:`Database` 单例。
    """
    global _DB_INSTANCE
    if _DB_INSTANCE is None:
        from app.settings import get_settings  # 延迟导入：避免与 settings 模块形成导入环

        settings = get_settings()
        _DB_INSTANCE = Database(db_path or settings.db_path)
        await _DB_INSTANCE.connect()
    return _DB_INSTANCE


def get_database() -> Database:
    """返回已初始化的数据库单例；未初始化时抛错。"""
    if _DB_INSTANCE is None:
        raise RuntimeError("Database 尚未初始化，请先调用 init_database()")
    return _DB_INSTANCE


async def close_database() -> None:
    """关闭并清空数据库单例（lifespan 收尾 / 测试隔离用）。"""
    global _DB_INSTANCE
    if _DB_INSTANCE is None:
        return
    await _DB_INSTANCE.close()
    _DB_INSTANCE = None
