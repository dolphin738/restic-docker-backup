"""config_hot_reload 直接单测（A6 深化）：两入口共享钩子编排 + 各自取值/失败语义。

焦点：①钩子集合 6 个且清单与实现同名（缺实现 KeyError）；②保存路径 patch 空值
= 清除（透传）、失败 exception 不阻断；③恢复路径读库空值 = 跳过、失败 debug；
④save 仅时区键被触碰才前置 scheduler；⑤session 清理仅 admin_touched。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.constants import DB_BUSY_TIMEOUT_MS_KEY, LOG_LEVEL_KEY
from app.services import config_hot_reload as chr
from app.services.scheduler import TIMEZONE_KEY


def _state(*, tz="Asia/Seoul", level="DEBUG", busy="4321"):
    """fake state：scheduler/restic/db 都记录调用；config_repo 读库给三键值。"""
    calls: dict[str, object] = {}
    values = {TIMEZONE_KEY: tz, LOG_LEVEL_KEY: level, DB_BUSY_TIMEOUT_MS_KEY: busy}

    async def get_value(key):
        return values.get(key)

    class _Scheduler:
        def reload(self):
            calls["scheduler"] = calls.get("scheduler", 0) + 1

    class _Restic:
        def set_timezone(self, value):
            calls["timezone"] = value

    class _Db:
        async def apply_busy_timeout(self, value):
            calls["busy"] = value

    state = SimpleNamespace(
        scheduler=_Scheduler(),
        restic=_Restic(),
        db=_Db(),
        config_repo=SimpleNamespace(get_value=get_value),
        settings=None,
    )
    return state, calls


def test_hook_sets_are_consistent_and_implemented() -> None:
    """恢复 6 钩子齐全且与实现同名；保存子集是其子集。"""
    assert set(chr.RESTORE_HOOKS) == set(chr._HOOK_IMPL) == {"scheduler", "timezone",
        "log_level", "busy_timeout", "rclone_conf", "caches"}
    assert set(chr.SAVE_HOOKS) <= set(chr.RESTORE_HOOKS)


@pytest.mark.asyncio
async def test_save_uses_patch_values_and_clears_empty(monkeypatch) -> None:
    """保存：patch 空值透传（None→空串），非时区键不重载 scheduler。"""
    from app.services import log_control

    monkeypatch.setattr(log_control, "apply_log_level", lambda v: None)
    state, calls = _state()
    await chr.apply_on_save(state, {TIMEZONE_KEY: "", LOG_LEVEL_KEY: None})
    assert calls["timezone"] == ""  # 空 = 清除（透传给 set_timezone 回落默认）
    assert calls.get("scheduler", 0) == 1  # 时区键被触碰 → 前置 scheduler


@pytest.mark.asyncio
async def test_save_without_timezone_does_not_reload_scheduler(monkeypatch) -> None:
    state, calls = _state()
    await chr.apply_on_save(state, {DB_BUSY_TIMEOUT_MS_KEY: "1000"})
    assert calls.get("scheduler", 0) == 0
    assert calls["busy"] == 1000


@pytest.mark.asyncio
async def test_restore_reads_db_and_skips_empty(monkeypatch) -> None:
    """恢复：读库、空值跳过；失败 debug 不阻断其余钩子。"""
    from app.services import log_control

    monkeypatch.setattr(log_control, "apply_log_level", lambda v: None)
    state, calls = _state(tz=None, level=None, busy="")
    await chr.apply_on_restore(state)
    # 空值全部跳过，动作不被调用（scheduler/caches 无值钩子仍跑）
    assert "timezone" not in calls
    assert "busy" not in calls
    assert calls.get("scheduler", 0) == 1


@pytest.mark.asyncio
async def test_restore_session_clear_only_when_admin_touched(monkeypatch) -> None:
    """session 清理仅 admin_touched，成功返回 True。"""
    cleared: dict[str, bool] = {}

    class _Repo:
        def __init__(self, db): pass
        async def clear_sessions(self): cleared["ok"] = True

    monkeypatch.setattr("app.services.site_restore_apply.RestoreRepo", _Repo)
    state, _calls = _state()
    assert await chr.apply_on_restore(state, admin_touched=True) is True
    assert cleared["ok"] is True
    assert await chr.apply_on_restore(state, admin_touched=False) is False


@pytest.mark.asyncio
async def test_one_hook_failure_does_not_block_others(monkeypatch) -> None:
    """单钩子抛异常被吞、其余钩子继续（独立容错）。"""
    from app.services import log_control

    def boom(_v): raise RuntimeError("boom")

    monkeypatch.setattr(log_control, "apply_log_level", boom)
    state, calls = _state()
    await chr.apply_on_restore(state)  # 不抛
    assert calls["timezone"] == "Asia/Seoul"  # 后续钩子仍执行
