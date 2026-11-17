"""配置键 → 运行期副作用的热生效编排（A6 深化，2026-11-17 owner 确认）。

两个入口（保存配置 / 全站恢复或回滚）编排同一组钩子，但取值与失败语义不同：
- 保存路径：值取 patch（空值 = 清除，交给原子动作回落默认），失败 logger.exception；
- 恢复路径：值读库（空值 = 跳过，不拿默认覆盖运行期），失败 logger.debug。
六个钩子的实现本就是每个动作的唯一实现点（apply_log_level / set_timezone /
apply_busy_timeout / rclone 通道 / 双缓存失效 / scheduler.reload）——本模块只做
"选子集 → 取值 → 独立容错 → 失败记录"的编排，不重写任何动作。

分层：落 services 层，router（config.py）与 service（site_restore_apply/rollback）
都能正向 import。422 校验仍留在 router 写入前，不下沉（坏值不得静默入库）。
session 清理只属恢复路径（admin 单元触碰时），作为入口步骤而非钩子。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

from app.constants import DB_BUSY_TIMEOUT_MS_KEY, LOG_LEVEL_KEY
from app.services.scheduler import TIMEZONE_KEY

__all__ = ["SAVE_HOOKS", "RESTORE_HOOKS", "apply_on_save", "apply_on_restore"]

logger = logging.getLogger(__name__)

# 两入口各自的钩子集（顺序 = 执行顺序）：保存值型三键 + 缓存；恢复跑全部。
# scheduler 不在 SAVE_HOOKS——保存时仅时区键被触碰才动态前置（见 apply_on_save）。
SAVE_HOOKS: tuple[str, ...] = ("timezone", "log_level", "busy_timeout", "caches")
RESTORE_HOOKS: tuple[str, ...] = (
    "scheduler",
    "timezone",
    "log_level",
    "busy_timeout",
    "rclone_conf",
    "caches",
)

Getter = Callable[[str], Awaitable[str | None]]


async def _repo_value(state: Any, key: str) -> str | None:
    """读库取值（恢复路径）：唯一入口 ConfigRepo.get_value，兼容 list_all 替身。

    取不到返回 None → 钩子跳过；绝不拿默认值覆盖运行期状态（配置没配 ≠ 配成默认）。
    """
    repo = getattr(state, "config_repo", None)
    getter = getattr(repo, "get_value", None)
    if callable(getter):
        value = await getter(key)
        return str(value) if value is not None else None
    listing = getattr(repo, "list_all", None)
    if not callable(listing):
        return None
    for row in await listing() or ():
        row_key = row.get("key") if isinstance(row, dict) else getattr(row, "key", None)
        if row_key != key:
            continue
        value = row.get("value") if isinstance(row, dict) else getattr(row, "value", None)
        return str(value) if value is not None else None
    return None


def _patch_value(patch: Mapping[str, Any]) -> Getter:
    """patch 取值器（保存路径）：键在 patch 才触发；None 归一为空串（= 清除）。

    保存路径旧代码是 action(patch.get(key))——键存在值为 None 时把 None 传给原子
    动作（apply_log_level(None) / set_timezone(None) 都回落默认）。故键存在而值为
    None 时返回空串（等价回落），只有键**不存在**才返回 None（表示不触发该钩子）。
    """

    async def get(key: str) -> str | None:
        if key not in patch:
            return None
        value = patch[key]
        return str(value) if value is not None else ""

    return get


# ---------------------------------------------------------------- 钩子实现
# clear_empty=True（保存）：空串 = 清除，透传给原子动作回落默认；
# clear_empty=False（恢复）：空串跳过，不拿默认覆盖运行期。


async def _hook_scheduler(state: Any, get: Getter, clear_empty: bool) -> None:
    """调度触发器重载（无条件）：调用方通过钩子集决定何时触发。"""
    scheduler = getattr(state, "scheduler", None)
    if scheduler is not None:
        result = scheduler.reload()
        if asyncio.iscoroutine(result):
            await result


async def _hook_timezone(state: Any, get: Getter, clear_empty: bool) -> None:
    value = await get(TIMEZONE_KEY)
    if value is None or (not value and not clear_empty):
        return
    setter = getattr(getattr(state, "restic", None), "set_timezone", None)
    if callable(setter):
        setter(value)


async def _hook_log_level(state: Any, get: Getter, clear_empty: bool) -> None:
    from app.services.log_control import apply_log_level

    value = await get(LOG_LEVEL_KEY)
    if value is None or (not value and not clear_empty):
        return
    apply_log_level(value)


async def _hook_busy_timeout(state: Any, get: Getter, clear_empty: bool) -> None:
    value = (await get(DB_BUSY_TIMEOUT_MS_KEY) or "").strip()
    apply = getattr(getattr(state, "db", None), "apply_busy_timeout", None)
    if value.isdigit() and callable(apply):
        await apply(int(value))


async def _hook_rclone_conf(state: Any, get: Getter, clear_empty: bool) -> None:
    from app.services.rclone import RCLONE_CONF_LOCKED_HINT, conf_encrypted, resolve_conf_path
    from app.services.rclone_crypto import (
        clear_password_command_env,
        resolve_pass_path,
        set_password_command_env,
    )

    settings = getattr(state, "settings", None)
    if settings is None:
        return
    if conf_encrypted(resolve_conf_path(settings)):
        pass_path = resolve_pass_path(settings)
        if pass_path.is_file():
            set_password_command_env(pass_path)
        else:
            clear_password_command_env()
            logger.warning(RCLONE_CONF_LOCKED_HINT)
    else:
        clear_password_command_env()


async def _hook_caches(state: Any, get: Getter, clear_empty: bool) -> None:
    from app.services.repo_status_cache import invalidate_repo_status_cache
    from app.services.snapshot_catalog import invalidate_snapshot_catalog

    invalidate_repo_status_cache()
    invalidate_snapshot_catalog()


# 名字 → 实现（与两个 HOOKS 元组必须同名；缺实现 = KeyError 当场暴露）
_HOOK_IMPL: dict[str, Callable[[Any, Getter, bool], Awaitable[None]]] = {
    "scheduler": _hook_scheduler,
    "timezone": _hook_timezone,
    "log_level": _hook_log_level,
    "busy_timeout": _hook_busy_timeout,
    "rclone_conf": _hook_rclone_conf,
    "caches": _hook_caches,
}


async def _run(
    state: Any,
    get: Getter,
    hooks: Sequence[str],
    *,
    clear_empty: bool,
    on_error: Callable[[str, BaseException], None],
) -> None:
    """按序跑钩子，逐个独立容错。索引在 try 之外：缺实现当场 KeyError，不被吞。"""
    for name in hooks:
        impl = _HOOK_IMPL[name]
        try:
            await impl(state, get, clear_empty)
        except Exception as exc:  # noqa: BLE001 - 单个钩子失败不推翻已落库写入
            on_error(name, exc)


def _save_error(name: str, exc: BaseException) -> None:
    logger.exception("保存配置后热生效钩子 %s 失败（配置已保存，重启后生效）", name)


def _restore_error(name: str, exc: BaseException) -> None:
    logger.debug("恢复后热生效钩子 %s 失败（配置已落库，重启后生效）", name, exc_info=exc)


async def apply_on_save(state: Any, patch: Mapping[str, Any]) -> None:
    """保存配置并落库后调用（422 校验仍在 router 写入前，本函数不校验）。

    值取 patch，空串 = 清除（clear_empty=True）；失败 logger.exception 不上抛。
    scheduler 重载仅时区键被触碰时动态前置（沿用 config.py 旧 if TIMEZONE_KEY in patch）。
    """
    hooks = SAVE_HOOKS
    if TIMEZONE_KEY in patch:
        hooks = ("scheduler", *hooks)
    await _run(state, _patch_value(patch), hooks, clear_empty=True, on_error=_save_error)


async def apply_on_restore(state: Any, *, admin_touched: bool = False) -> bool:
    """全站恢复 / 回滚提交后调用。

    admin_touched 时先清会话（成功才返回 True，作 logged_out 真值源）；
    随后读库跑六钩子（空值跳过 clear_empty=False）；单钩子失败 logger.debug 不上抛。
    """
    from app.services.site_restore_apply import RestoreRepo

    sessions_cleared = False
    if admin_touched:
        try:
            await RestoreRepo(state.db).clear_sessions()
            sessions_cleared = True
        except Exception as exc:  # noqa: BLE001 - 清库失败不谎报用户已登出
            logger.debug("恢复后清理会话失败，logged_out 保持 False", exc_info=exc)
    await _run(
        state,
        lambda key: _repo_value(state, key),
        RESTORE_HOOKS,
        clear_empty=False,
        on_error=_restore_error,
    )
    return sessions_cleared
