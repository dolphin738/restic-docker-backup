"""范围外隐患：rclone_config.list_configs 的 conf_locked 一刀切误判（P2④ 同型）。

list_configs 的 except RcloneConfigUnavailable 分支原为 locked = encrypted——
加密 conf + 任意不可用故障被判口令锁死，掩盖真实原因（权限/超时/缺二进制/解析失败）。
修复=复用 rclone.py 的 _is_password_failure 单一真源：
locked = encrypted and _is_password_failure(str(exc))。注意实际口令失败走
RcloneConfigInvalid→422（见 test_api/test_rclone_config_api.py），本分支的 locked=True
是防御性路径，主 UX 仍是既有 422 错误。
"""

from __future__ import annotations

from typing import Any

from app.services import rclone_config as cfg_mod
from app.services.rclone import RCLONE_CONF_LOCKED_HINT
from app.services.rclone_config import RcloneConfigService, RcloneConfigUnavailable
from app.settings import Settings

CONF = "/etc/rclone/rclone.conf"


def _svc(executor: Any) -> RcloneConfigService:
    """不需要真实 data_dir：dump 失败在 _load_forms 之前就返回。"""
    return RcloneConfigService(
        Settings(data_dir="/nonexistent-rclone-conf-test", rclone_config=CONF),
        executor=executor,
    )


async def _raise_file_not_found(argv: list[str]) -> tuple[int, str]:
    raise FileNotFoundError("rclone binary missing")


async def test_encrypted_non_password_failure_not_locked(monkeypatch) -> None:
    """加密 conf + 非口令故障（缺二进制）→ conf_locked=False + 保留真实原因。

    旧实现 locked=encrypted=True 且 reason=RCLONE_CONF_LOCKED_HINT（误导恢复口令），红。
    """
    monkeypatch.setattr(cfg_mod, "conf_encrypted", lambda _p: True)
    listing = await _svc(_raise_file_not_found).list_configs()
    assert listing.conf_encrypted is True
    assert listing.conf_locked is False
    assert "未找到 rclone" in (listing.reason or "")
    assert RCLONE_CONF_LOCKED_HINT not in (listing.reason or "")


async def test_unencrypted_failure_not_locked(monkeypatch) -> None:
    """非加密 conf + 不可用故障 → 恒不锁死（守卫旧语义不回退）。"""
    monkeypatch.setattr(cfg_mod, "conf_encrypted", lambda _p: False)
    listing = await _svc(_raise_file_not_found).list_configs()
    assert listing.conf_locked is False


async def test_encrypted_password_failure_still_locked(monkeypatch) -> None:
    """防御路径（合成异常，非生产主路径）：加密 + 口令文案 → 仍判锁死，守住 helper 接线。"""
    monkeypatch.setattr(cfg_mod, "conf_encrypted", lambda _p: True)

    async def raise_password_failure(argv: list[str]) -> tuple[int, str]:
        raise RcloneConfigUnavailable("Couldn't decrypt configuration, most likely wrong password.")

    listing = await _svc(raise_password_failure).list_configs()
    assert listing.conf_locked is True
    assert listing.reason == RCLONE_CONF_LOCKED_HINT
