"""AdminAccountStore.register_failure 登录失败计数原子化回归（issue #11）。

核心必测点（公开 seam：register_failure / get / LockState，不碰 SQL 内部）：
1. 两并发 register_failure 后 failed_attempts==2（旧版读改写分离会丢一次，红）；
2. 第 5 次失败进入锁定：lock_level==1 / failed_attempts==0 / locked_until 非空；
3. 锁定期内 register_failure 返回 LockState(locked=True...)；
4. 5 次并发不得丢计数绕过阈值（恰好进入一次锁定）。
另含边界补强：账户行不存在、锁定时间戳过期/不可解析时的等价性。
凭据零泄漏（S3）：本测试只用固定 password_hash 占位串，不写任何明文口令。
"""

from __future__ import annotations

import asyncio

from app.auth.bootstrap import AdminAccountStore, LockState, _lock_state_from
from app.db.database import Database
from app.settings import Settings
from app.utils.time import utc_iso

# 占位哈希：本测试不校验口令，仅占据 NOT NULL 列（真实值形如 argon2id 字符串）。
_PASSWORD_HASH_PLACEHOLDER = "argon2id$placeholder$not-a-real-hash"


async def _new_store(tmp_path) -> tuple[Database, AdminAccountStore]:
    """迁移建库 + 插入 admin_account 单行 + 5/300/3600 配置（不生成明文口令）。"""
    db = Database(tmp_path / "x.db")
    await db.connect()
    await db.write(
        "INSERT INTO admin_account (id, password_hash, must_change, bootstrap_shown, "
        "bootstrap_password_hash, failed_attempts, lock_level, locked_until, updated_at) "
        "VALUES (1, ?, 0, 1, NULL, 0, 0, NULL, ?)",
        (_PASSWORD_HASH_PLACEHOLDER, utc_iso()),
    )
    settings = Settings(
        max_failed_attempts=5,
        lock_base_seconds=300,
        lock_max_seconds=3600,
    )
    return db, AdminAccountStore(db, settings)


async def test_concurrent_register_failure_does_not_lose_a_count(tmp_path):
    """两个并发失败各 +1：必须恰好 2（旧版 get()+write() 分离会丢成 1）。"""
    db, store = await _new_store(tmp_path)
    try:
        await asyncio.gather(store.register_failure(), store.register_failure())
        account = await store.get()
        assert account is not None
        assert account.failed_attempts == 2
    finally:
        await db.close()


async def test_fifth_failure_enters_lock_and_resets_counter(tmp_path):
    """第 5 次失败进入锁定：lock_level==1 / failed_attempts==0 / locked_until 非空。"""
    db, store = await _new_store(tmp_path)
    try:
        for _ in range(4):
            await store.register_failure()
        account = await store.get()
        assert account is not None
        assert account.failed_attempts == 4
        assert account.lock_level == 0
        assert account.locked_until is None

        await store.register_failure()
        account = await store.get()
        assert account is not None
        assert account.lock_level == 1
        assert account.failed_attempts == 0
        assert account.locked_until
    finally:
        await db.close()


async def test_register_failure_returns_locked_state_during_lock_window(tmp_path):
    """锁定期内 register_failure 返回 LockState(locked=True, retry_after>0, locked_until)。"""
    db, store = await _new_store(tmp_path)
    try:
        for _ in range(5):
            state = await store.register_failure()
        assert isinstance(state, LockState)
        assert state.locked is True
        assert state.retry_after > 0
        assert state.locked_until
    finally:
        await db.close()


async def test_concurrent_burst_does_not_bypass_threshold(tmp_path):
    """5 个并发失败不得被丢失计数绕过阈值：全部落库后应恰好进入一次锁定。"""
    db, store = await _new_store(tmp_path)
    try:
        await asyncio.gather(*(store.register_failure() for _ in range(5)))
        account = await store.get()
        assert account is not None
        assert account.failed_attempts == 0
        assert account.lock_level == 1
        assert account.locked_until
    finally:
        await db.close()


async def test_register_failure_without_account_row_is_noop(tmp_path):
    """账户行不存在：返回未锁定态且表仍为空（对齐旧实现 early-return）。"""
    db = Database(tmp_path / "x.db")
    await db.connect()
    settings = Settings(max_failed_attempts=5, lock_base_seconds=300, lock_max_seconds=3600)
    store = AdminAccountStore(db, settings)
    try:
        state = await store.register_failure()
        assert state == LockState(locked=False, retry_after=0, locked_until=None)
        assert await store.get() is None
    finally:
        await db.close()


def test_lock_state_from_expired_and_unparseable():
    """抽取纯函数的两边缘分支：过期保留原串+unlocked；不可解析→unlocked。"""
    expired = "2020-01-01T00:00:00Z"
    state = _lock_state_from(expired)
    assert state.locked is False and state.retry_after == 0 and state.locked_until == expired
    state = _lock_state_from("not-a-timestamp")
    assert state.locked is False and state.retry_after == 0 and state.locked_until is None
