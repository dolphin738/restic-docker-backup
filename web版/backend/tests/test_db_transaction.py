"""候选 1 批次 0：``Database.transaction()`` 的契约测试。

覆盖决策 2 的三条硬约束：①多语句原子提交；②异常整体回滚；③事务中调 ``write()``
抛 ``RuntimeError``（防静默腰斩）；外加④不支持嵌套。
D9 追加：write 与 transaction 的**并发交错**必须被互斥锁原子化——旧实现「查标志
（不持锁）→ execute → commit」与 BEGIN/置位的窗口交错，轻则 BEGIN 撞车打死 apply、
重则 write 的 commit 把事务提前提交。
"""

from __future__ import annotations

import asyncio

import pytest

from app.db.database import Database, WriteBusyError


async def _new_db(tmp_path) -> Database:
    """建一个带测试表的临时库。"""
    db = Database(tmp_path / "tx.db")
    await db.connect()
    await db.write("CREATE TABLE IF NOT EXISTS t (id TEXT PRIMARY KEY, n INTEGER)")
    return db


async def _count(db: Database) -> int:
    row = await db.fetch_one("SELECT COUNT(*) AS c FROM t")
    return int(row["c"]) if row else 0


async def test_transaction_commits_all_statements(tmp_path):
    """事务内多条语句整体提交。"""
    db = await _new_db(tmp_path)
    try:
        async with db.transaction() as tx:
            await tx.execute("INSERT INTO t (id, n) VALUES (?, ?)", ("a", 1))
            await tx.execute("INSERT INTO t (id, n) VALUES (?, ?)", ("b", 2))
        assert await _count(db) == 2
    finally:
        await db.close()


async def test_transaction_rolls_back_on_exception(tmp_path):
    """异常整体回滚：一条都不留。"""
    db = await _new_db(tmp_path)
    try:
        with pytest.raises(RuntimeError, match="boom"):
            async with db.transaction() as tx:
                await tx.execute("INSERT INTO t (id, n) VALUES (?, ?)", ("a", 1))
                raise RuntimeError("boom")
        assert await _count(db) == 0
    finally:
        await db.close()


async def test_write_inside_transaction_raises(tmp_path):
    """事务中调 write() 抛 RuntimeError——否则会把事务静默腰斩且不报错。"""
    db = await _new_db(tmp_path)
    try:
        with pytest.raises(RuntimeError, match="事务进行中"):
            async with db.transaction():
                await db.write("INSERT INTO t (id, n) VALUES (?, ?)", ("a", 1))
    finally:
        await db.close()


async def test_nested_transaction_rejected(tmp_path):
    """不支持嵌套事务。"""
    db = await _new_db(tmp_path)
    try:
        with pytest.raises(RuntimeError, match="嵌套"):
            async with db.transaction():
                async with db.transaction():
                    pass
    finally:
        await db.close()


async def test_transaction_reusable_after_failure(tmp_path):
    """回滚后连接仍可用：标志复位、后续写正常。"""
    db = await _new_db(tmp_path)
    try:
        with pytest.raises(RuntimeError):
            async with db.transaction() as tx:
                await tx.execute("INSERT INTO t (id, n) VALUES (?, ?)", ("a", 1))
                raise RuntimeError("boom")
        assert db._in_transaction is False
        await db.write("INSERT INTO t (id, n) VALUES (?, ?)", ("b", 2))
        assert await _count(db) == 1
    finally:
        await db.close()


async def test_concurrent_transactions_are_serialized(tmp_path):
    """双并发事务：单写连接上各自独立提交，结果自洽（不丢、不叠）。"""
    db = await _new_db(tmp_path)
    try:

        async def one(idx: int) -> None:
            async with db.transaction() as tx:
                await tx.execute("INSERT INTO t (id, n) VALUES (?, ?)", (f"k{idx}", idx))

        await asyncio.gather(one(1), one(2))
        assert await _count(db) == 2
    finally:
        await db.close()


# ---------------------------------------------------------------- D9 交错（确定性构造）


async def test_write_racing_transaction_begin_cannot_interleave(tmp_path, monkeypatch):
    """D9 确定性交错①：write 通过标志检查后事务才 BEGIN → 两者必须互斥，不得撞车。

    构造方式（不靠压测碰运气）：包住 aiosqlite 连接的 ``execute``，让事务的
    ``BEGIN IMMEDIATE`` **挂起**——此刻 write 的标志检查必然已通过（旧实现此时
    ``_in_transaction`` 还是 False），随后它去抢 ``_tx_lock``。

    旧实现的两种后果（本用例都会抓红）：
    - write 的隐式 BEGIN 先落 → 事务的 ``BEGIN IMMEDIATE`` 报
      "cannot start a transaction within a transaction"（apply 被打死）；
    - 或 write 的 ``commit()`` 把事务提前提交（静默腰斩）。

    修后的正确行为：write 与事务的执行窗口互斥——事务完整提交，write 排在其后
    串行执行（两边都不报错、数据一条不丢）。
    """
    db = await _new_db(tmp_path)
    try:
        conn = db.conn
        real_execute = conn.execute
        begin_gated = asyncio.Event()
        release_begin = asyncio.Event()

        class _GatedBegin:
            """``BEGIN IMMEDIATE`` 的挂起代理：await 时先放行测试的交错点再透传。

            其余 SQL 原样透传（保留 aiosqlite 返回对象的 await / async-with 双协议）。
            """

            def __init__(self, inner):
                self._inner = inner

            def __await__(self):
                return self._await_impl().__await__()

            async def _await_impl(self):
                begin_gated.set()            # 告诉测试：事务已走到 BEGIN
                await release_begin.wait()   # 等 write 先跑完标志检查
                return await self._inner

        def gated_execute(sql, *args, **kwargs):
            result = real_execute(sql, *args, **kwargs)
            if sql.strip().upper().startswith("BEGIN IMMEDIATE"):
                return _GatedBegin(result)
            return result

        monkeypatch.setattr(conn, "execute", gated_execute)

        async def run_tx() -> None:
            async with db.transaction() as tx:
                await tx.execute("INSERT INTO t (id, n) VALUES (?, ?)", ("tx", 1))

        tx_task = asyncio.create_task(run_tx())
        await asyncio.wait_for(begin_gated.wait(), timeout=5)
        # 交错点已成立：BEGIN 被挂起，标志仍未置位（旧实现）/ 已置位（修后）
        write_task = asyncio.create_task(
            db.write("INSERT INTO t (id, n) VALUES (?, ?)", ("stray", 99))
        )
        # 让 write 真正跑过「标志检查 → 等锁」这段，构造出与生产一致的交错
        for _ in range(20):
            if write_task.done():
                break
            await asyncio.sleep(0)

        release_begin.set()
        # ① 事务必须完整成功（旧实现：write 的隐式 BEGIN 先落 → BEGIN IMMEDIATE 撞车，
        #    tx_task 直接 OperationalError；或 write 的 commit 把事务提前提交腰斩）
        await asyncio.wait_for(tx_task, timeout=5)
        # ② 并发的 write 必须被守卫拒绝（WriteBusyError），而不是插进事务窗口执行
        with pytest.raises(WriteBusyError):
            await asyncio.wait_for(write_task, timeout=5)

        # ③ write 的 SQL 一条都没落库；事务自己的行完整提交
        rows = await db.fetch_all("SELECT id FROM t")
        assert [row["id"] for row in rows] == ["tx"]
        # ④ 连接回到干净状态：标志复位、后续写正常
        assert db._in_transaction is False
        await db.write("INSERT INTO t (id, n) VALUES (?, ?)", ("after", 3))
        assert await _count(db) == 2
    finally:
        await db.close()


async def test_concurrent_writes_and_transaction_stay_serialized(tmp_path):
    """D9 压力形态（小规模确定性结果）：write 洪峰 + 1 个事务并发，结果自洽。

    事务窗口内发起的 write 会被守卫拒绝（WriteBusyError，调用方按「尽力而为」跳过）；
    除此之外每条 write 恰好落库一次——不丢、不叠、不腰斩。
    """
    db = await _new_db(tmp_path)
    try:
        rejected = 0

        async def one(idx: int) -> None:
            nonlocal rejected
            try:
                await db.write("INSERT INTO t (id, n) VALUES (?, ?)", (f"w{idx}", idx))
            except WriteBusyError:
                rejected += 1   # 事务窗口内的正确拒绝（D1 语义）

        async def tx() -> None:
            async with db.transaction() as t:
                await t.execute("INSERT INTO t (id, n) VALUES (?, ?)", ("tx", 0))

        await asyncio.gather(tx(), *(one(i) for i in range(20)))

        assert await _count(db) + rejected == 21   # 每条写恰好一个归宿：落库或被拒
        assert db._in_transaction is False
        ids = {row["id"] for row in await db.fetch_all("SELECT id FROM t")}
        assert "tx" in ids                          # 事务一定完整提交
        assert len(ids) + rejected == 21
    finally:
        await db.close()
