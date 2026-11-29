"""P1-B 回归：rclone conf 加密四操作互斥（并发串行 + 门禁 TOCTOU 消除）。

根因（审查报告 §4 P1）：RcloneCryptoService（app 单例）四写操作无互斥，
并发交错时后失败者回滚会覆盖先成功者写入；锁实现为实例级 asyncio.Lock，
四方法体完整进锁，内部权威状态门禁（_header_encrypted/_require_encrypted/
status）随方法体一并进锁→check-then-act 原子化。

测试策略：用可控 executor 制造每个方法的 await 交错点，锁实现前并发调用
会同时越过门禁（两次 set 都执行），锁实现后串行（第二个在锁内重查时被拦）。
口令脚本落盘在 Windows 本机 ACL 下 PermissionError（既有环境类失败，与互斥
无关），用 monkeypatch 把临时脚本目录改到 tmp_path 隔离。
"""

from __future__ import annotations

import asyncio

from app.errors import ValidationError
from app.services.rclone_crypto import ConfEncryptionStatus, RcloneCryptoService
from app.settings import Settings

ENCRYPTED_CONF = b"# Encrypted rclone configuration File\n\nRCLONE_ENCRYPT_V0:\nAAAA\n"
PLAIN_CONF = b"[mycrypt]\ntype = crypt\nremote = /home/222\n"


def _service(tmp_path, conf: bytes, executor) -> RcloneCryptoService:
    conf_path = tmp_path / "rclone.conf"
    conf_path.write_bytes(conf)
    pass_root = tmp_path / "repos"
    pass_root.mkdir(exist_ok=True)
    settings = Settings(rclone_config=str(conf_path), passfile_root=str(pass_root))
    return RcloneCryptoService(settings, executor=executor)


def _isolate_env(tmp_path, monkeypatch) -> None:
    """本机 ACL 禁止写口令脚本目录；把脚本目录改到 tmp_path，只钉锁语义本身。"""
    monkeypatch.setattr("app.services.rclone_crypto._script_dir", lambda: tmp_path)
    monkeypatch.setattr(RcloneCryptoService, "_set_password_command_env", lambda self: None)


async def test_writes_are_mutually_exclusive(tmp_path, monkeypatch) -> None:
    """op1 的 set 卡在 gate 时，op2 无法进入自己的 set（锁串行）。

    用两次 enable（明文 conf）制造交错：锁实现前两次 enable 同时越过
    _header_encrypted 门禁并同时进 set（entered==['set','set']）；锁实现后
    op2 在锁外等待，只有 op1 放行后 op2 才拿到锁并进入自己的 set。
    """
    _isolate_env(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "app.services.rclone_crypto.password_command_for",
        lambda pass_path, tag=None: str(pass_path),
    )
    entered: list[str] = []
    set_gate = asyncio.Event()

    async def executor(argv) -> tuple[int, str]:
        if "set" in argv:
            entered.append("set")
            await set_gate.wait()
        return 0, ""

    svc = _service(tmp_path, PLAIN_CONF, executor)
    op1 = asyncio.create_task(svc.enable("pw1", backup=False))
    for _ in range(50):
        if entered:
            break
        await asyncio.sleep(0)
    assert entered == ["set"], entered

    op2 = asyncio.create_task(svc.enable("pw2", backup=False))
    for _ in range(5):
        await asyncio.sleep(0)
    # 锁实现后 op2 在等锁，不可能进入自己的 set
    assert entered == ["set"], entered

    set_gate.set()
    await asyncio.gather(op1, op2)
    # 放行后 op2 才拿到锁并进入 set（锁没有被永久占用）
    assert entered == ["set", "set"], entered


async def test_concurrent_enable_does_not_overwrite(tmp_path, monkeypatch) -> None:
    """并发 enable：真正区分有无锁。

    executor 的 set 卡在 gate 上，由后台协程放开——无锁时两次 enable 都先在
    门禁看到明文 conf、都进 set 等 gate，放行后两次 set 都执行（set_count==2，
    两次都成功）；有锁时 op2 在锁外等，op1 先写完密文 conf，op2 拿锁后锁内
    重查发现已加密→ValidationError（set_count==1）。
    """
    _isolate_env(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "app.services.rclone_crypto.password_command_for",
        lambda pass_path, tag=None: str(pass_path),
    )
    conf_path = tmp_path / "rclone.conf"
    set_count = 0
    gate = asyncio.Event()

    async def executor(argv) -> tuple[int, str]:
        nonlocal set_count
        if "set" in argv:
            await gate.wait()
            set_count += 1
            conf_path.write_bytes(ENCRYPTED_CONF)
        return 0, ""

    svc = _service(tmp_path, PLAIN_CONF, executor)

    async def opener() -> None:
        for _ in range(10):
            await asyncio.sleep(0)
        gate.set()

    results = await asyncio.gather(
        svc.enable("pw1", backup=False),
        svc.enable("pw2", backup=False),
        opener(),
        return_exceptions=True,
    )
    enable_results = results[:2]
    ok = [r for r in enable_results if isinstance(r, str)]
    errs = [r for r in enable_results if isinstance(r, BaseException)]
    assert len(ok) == 1 and len(errs) == 1, enable_results
    assert isinstance(errs[0], ValidationError), errs
    assert set_count == 1, set_count
    assert (tmp_path / "repos" / "rclone.pass").read_text() == ok[0]


async def test_unlock_calls_real_status_inside_lock(tmp_path, monkeypatch) -> None:
    """unlock 持锁时调用真实 status：既证明 status 在锁内，又证明 status 自身不加锁。

    status 若也加同一把锁，持锁调用必自死锁→wait_for 超时失败；若 unlock 漏调
    status，spy 的调用记录为空失败。脚本目录改到 tmp_path 绕开本机 ACL。
    """
    _isolate_env(tmp_path, monkeypatch)

    async def executor(argv) -> tuple[int, str]:
        return 0, ""

    real_status = RcloneCryptoService.status
    status_calls: list[bool] = []

    async def spy_status(self):
        status_calls.append(self._lock.locked())
        return await real_status(self)

    monkeypatch.setattr(RcloneCryptoService, "status", spy_status)
    svc = _service(tmp_path, ENCRYPTED_CONF, executor)
    await asyncio.wait_for(svc.unlock("good-password"), timeout=2)
    assert status_calls == [True], status_calls  # status 被调用且发生在持锁期间
    assert (tmp_path / "repos" / "rclone.pass").read_text() == "good-password"


async def test_all_four_writes_use_same_lock(tmp_path, monkeypatch) -> None:
    """四个写操作（enable/rekey/disable/unlock）都经由同一个实例锁。

    结构断言：把 _lock 换成记录型代理，短路各方法内部门禁/验通让四方法快速
    走完，每调用一次恰获取一次锁——证明没有任何写方法漏出临界区。
    """
    _isolate_env(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "app.services.rclone_crypto.password_command_for",
        lambda pass_path, tag=None: str(pass_path),
    )
    monkeypatch.setattr(RcloneCryptoService, "_require_encrypted", lambda self: None)
    monkeypatch.setattr(RcloneCryptoService, "_header_encrypted", lambda self: False)
    monkeypatch.setattr(RcloneCryptoService, "_warn_legacy_backups", lambda self: None)

    async def executor(argv) -> tuple[int, str]:
        return 0, ""

    async def fake_verify(self, password, temps):
        return tmp_path / "dummy"

    async def fake_status(self):
        return ConfEncryptionStatus(False, False, True, "", "")

    monkeypatch.setattr(RcloneCryptoService, "_verify_password", fake_verify)
    monkeypatch.setattr(RcloneCryptoService, "status", fake_status)

    class RecordingLock:
        def __init__(self) -> None:
            self.real = asyncio.Lock()
            self.count = 0

        async def __aenter__(self):
            self.count += 1
            await self.real.acquire()

        async def __aexit__(self, *exc) -> None:
            self.real.release()

    svc = _service(tmp_path, PLAIN_CONF, executor)
    svc._lock = RecordingLock()
    await svc.enable("pw1", backup=False)
    await svc.rekey("old", "pw2")
    await svc.disable("pw2")
    await svc.unlock("pw3")
    assert svc._lock.count == 4, svc._lock.count
