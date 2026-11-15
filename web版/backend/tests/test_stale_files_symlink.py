"""P1-9 票 1：归档清理路径的符号链接行为基线（红前）。

背景（事实核查实证）：``_purge_old_archives_sync``（P1-9 票 2 起并入 ``purge_stale_files``）曾缺 ``is_symlink()`` 分支，
而 ``_purge_old_logs_sync`` / ``_purge_dump_files_sync`` 都有。后果（WSL 实测）：

  ① 链接指向**旧**的大目标 → ``entry.stat()`` 跟随链接取到目标体积，
     ``freed_bytes`` 虚报（目标 5000 字节 → freed=5000），实际只删了链接本体；
  ② 链接指向**新**目标 → ``stat().st_mtime`` 跟随到新目标，判定「未过期」，
     陈旧链接永不被清理（目录卫生退化）。

本文件的 ①② 在当前实现下**预期为红**（票 1 的靶子）；票 2 抽出
``utils/stale_files.purge_stale_files`` 后转绿。

⚠️ **必须用真实符号链接，不能用 monkeypatch**（2026-11-16 踩坑记录）：
   最初版本沿用 ``test_dump.py`` 的 ``monkeypatch Path.is_symlink`` 手法 + 空文件占位，
   结果两条基线**假绿**——因为归档循环压根不调用 ``is_symlink()``，而占位空文件的
   ``stat().st_size`` 本来就是 0，``freed == 0`` 因错误原因成立。
   本缺陷的本质是「``stat()`` 跟随链接」，只有真实链接能复现。
   Windows 无创建链接权限（``WinError 1314``，AGENTS.md 已记录），故本文件在
   Windows 上整体 skip，**权威运行环境是 WSL**。
"""

from __future__ import annotations

import contextlib
import os
from datetime import UTC, datetime
from fnmatch import fnmatch
from pathlib import Path

import pytest

from app.constants import AUDIT_ARCHIVE_FILE_GLOB
from app.utils.stale_files import purge_stale_files

NOW = datetime(2026, 10, 14, 12, 0, 0, tzinfo=UTC)  # 与 test_retention.py 同一固定时刻
CUTOFF = 1_800_000_000.0  # 固定 cutoff，避免依赖当前时间
OLD = CUTOFF - 100 * 86400.0  # 远早于 cutoff
FRESH = CUTOFF + 86400.0  # 远晚于 cutoff（注意：必须大于 cutoff）

LINK_NAME = "audit-2020.jsonl.gz"  # 必须命中 AUDIT_ARCHIVE_FILE_GLOB
TARGET_BYTES = 5000


def _symlink_supported(tmp_path: Path) -> bool:
    """探测本机能否创建符号链接（Windows 无特权时 False）。"""
    probe_target = tmp_path / "_probe_target"
    probe_link = tmp_path / "_probe_link"
    try:
        probe_target.write_bytes(b"")
        os.symlink(probe_target, probe_link)
        return probe_link.is_symlink()
    except (OSError, NotImplementedError):
        return False
    finally:
        for p in (probe_link, probe_target):
            with contextlib.suppress(OSError):
                p.unlink()


requires_symlink = pytest.mark.skipif(
    not _symlink_supported(Path(os.environ.get("PYTEST_TMP_PROBE", "/tmp"))),
    reason="本机无法创建符号链接（Windows WinError 1314）；权威运行环境为 WSL",
)


def _purge_archive(archive_dir: Path, cutoff: float, *, dry_run: bool = False) -> tuple[int, int]:
    """按归档清理的实际调用口径调共享实现（票 2 起三处收敛到 purge_stale_files）。"""
    return purge_stale_files(
        archive_dir, cutoff, pattern=AUDIT_ARCHIVE_FILE_GLOB, dry_run=dry_run
    )


def _archive_dir(tmp_path: Path) -> Path:
    d = tmp_path / "archive"
    d.mkdir(parents=True, exist_ok=True)
    return d


@requires_symlink
def test_archive_purge_symlink_to_old_target_reports_zero_freed(tmp_path):
    """① 链接 → 旧的大目标：只删链接，freed 必须是 0（当前实现虚报目标体积 → 红）。"""
    archive_dir = _archive_dir(tmp_path)
    target = tmp_path / "big-target.bin"
    target.write_bytes(b"x" * TARGET_BYTES)
    os.utime(target, (OLD, OLD))

    link = archive_dir / LINK_NAME
    os.symlink(target, link)  # 真实符号链接：stat() 会跟随到 target

    deleted, freed = _purge_archive(archive_dir, CUTOFF)

    assert deleted == 1, "符号链接本体应被摘除"
    assert not link.exists(), "链接本体应被删除"
    assert target.exists() and target.stat().st_size == TARGET_BYTES, "目标文件绝不能被跟随触达"
    assert freed == 0, (
        f"符号链接本体体积应计 0；当前实现用 stat() 跟随到目标，"
        f"把 {TARGET_BYTES} 字节记成释放量（虚报）"
    )


@requires_symlink
def test_archive_purge_stale_symlink_to_fresh_target_is_removed(tmp_path):
    """② 链接 → 新目标（链接自身陈旧）：链接应被摘除（当前实现跟随 mtime → 跳过 → 红）。"""
    archive_dir = _archive_dir(tmp_path)
    target = tmp_path / "fresh-target.bin"
    target.write_bytes(b"y" * 128)
    os.utime(target, (FRESH, FRESH))

    link = archive_dir / LINK_NAME
    os.symlink(target, link)  # 链接自身 mtime 由 lstat 决定，通常为「现在」，故需回拨
    try:
        os.utime(link, (OLD, OLD), follow_symlinks=False)
    except (NotImplementedError, OSError):
        pytest.skip("本平台不支持对符号链接本体设置 mtime（utime follow_symlinks=False）")

    deleted, freed = _purge_archive(archive_dir, CUTOFF)

    assert not link.exists(), (
        "链接本体已陈旧，应被摘除；当前实现 stat() 跟随到新目标 mtime 而跳过（陈旧链接残留）"
    )
    assert deleted == 1
    assert freed == 0
    assert target.exists(), "目标文件绝不能被跟随触达"


def test_archive_purge_regular_file_behavior_unchanged(tmp_path):
    """对照：普通文件（非链接）的过期判定不受本项影响——改动前后都必须绿。"""
    archive_dir = _archive_dir(tmp_path)
    stale = archive_dir / "audit-1999.jsonl.gz"
    stale.write_bytes(b"z" * 64)
    os.utime(stale, (OLD, OLD))
    fresh = archive_dir / "audit-2030.jsonl.gz"
    fresh.write_bytes(b"w" * 32)
    os.utime(fresh, (FRESH, FRESH))

    deleted, freed = _purge_archive(archive_dir, CUTOFF)

    assert deleted == 1
    assert freed == 64
    assert not stale.exists()
    assert fresh.exists()


def test_archive_purge_dry_run_counts_without_writing(tmp_path):
    """对照：dry-run 只计数不写（仅普通文件，不依赖链接能力）。"""
    archive_dir = _archive_dir(tmp_path)
    stale = archive_dir / "audit-1998.jsonl.gz"
    stale.write_bytes(b"q" * 16)
    os.utime(stale, (OLD, OLD))
    fresh = archive_dir / "audit-2031.jsonl.gz"
    fresh.write_bytes(b"r" * 8)
    os.utime(fresh, (FRESH, FRESH))

    deleted, freed = _purge_archive(archive_dir, CUTOFF, dry_run=True)

    assert deleted == 1, "只有普通过期文件算候选"
    assert freed == 16
    assert stale.exists(), "dry-run 不得产生任何写"
    assert fresh.exists()


@requires_symlink
def test_archive_purge_dry_run_counts_symlink_as_zero_bytes(tmp_path):
    """对照：dry-run 下链接计入候选数、但计 0 字节（改动后语义）。"""
    archive_dir = _archive_dir(tmp_path)
    target = tmp_path / "dry-target.bin"
    target.write_bytes(b"d" * TARGET_BYTES)
    os.utime(target, (OLD, OLD))
    link = archive_dir / LINK_NAME
    os.symlink(target, link)

    deleted, freed = _purge_archive(archive_dir, CUTOFF, dry_run=True)

    assert deleted == 1
    assert freed == 0, "链接计 0 字节"
    assert link.exists(), "dry-run 不得产生任何写"
    assert target.exists()


def test_archive_glob_constant_matches_link_name():
    """守卫：LINK_NAME 必须真的命中归档 glob，否则上面几条测的是空气。"""
    assert fnmatch(LINK_NAME, AUDIT_ARCHIVE_FILE_GLOB)


# ---------------------------------------------------------------- 接线与参数契约
# 上面几条直调共享实现，钉住「归档清理的正确语义」；下面几条钉住「调用点真的按
# 归档口径把参数传下去了」——否则一旦 _cleanup_old_archives 把 pattern 退回 None
# 或丢掉 dry_run，上面的用例全绿而线上行为已经变了（Standards 审查 2026-11-16 提出）。


async def _make_retention_service(tmp_path):
    """构造真实仓储支撑的 RetentionService（归档目录落在 tmp_path/data 下）。"""
    from app.db.database import Database
    from app.db.repositories.audit_repo import AuditRepo
    from app.db.repositories.config_repo import ConfigRepo
    from app.db.repositories.job_repo import JobRepo
    from app.services.retention import RetentionService
    from app.settings import Settings

    db = Database(tmp_path / "retention.db")
    await db.connect()
    settings = Settings(data_dir=str(tmp_path / "data"))
    settings.jobs_dir.mkdir(parents=True, exist_ok=True)
    service = RetentionService(
        JobRepo(db), ConfigRepo(db), AuditRepo(db), settings
    )
    return db, service, settings


@pytest.mark.asyncio
async def test_archive_cleanup_wiring_passes_archive_glob(tmp_path, monkeypatch):
    """接线：_cleanup_old_archives 必须传 pattern=AUDIT_ARCHIVE_FILE_GLOB。"""
    import app.services.retention as retention_mod

    captured: dict[str, object] = {}
    real = retention_mod.purge_stale_files

    def spy(root, cutoff_epoch, **kwargs):
        captured.update(kwargs)
        captured["root"] = root
        return real(root, cutoff_epoch, **kwargs)

    monkeypatch.setattr(retention_mod, "purge_stale_files", spy)
    db, service, settings = await _make_retention_service(tmp_path)
    try:
        archive_dir = Path(settings.data_dir) / "audit" / "archive"
        archive_dir.mkdir(parents=True, exist_ok=True)
        await service._cleanup_old_archives(NOW, dry_run=True)
    finally:
        await db.close()

    assert captured.get("pattern") == AUDIT_ARCHIVE_FILE_GLOB, (
        "归档清理必须按归档 glob 扫描；退回 pattern=None 会把整个归档目录当清理面"
    )


@pytest.mark.asyncio
async def test_logs_cleanup_wiring_passes_log_glob_and_protected(tmp_path, monkeypatch):
    """接线：日志清理必须传 pattern="*.log" 且带受保护集合。"""
    import app.services.retention as retention_mod

    captured: dict[str, object] = {}
    real = retention_mod.purge_stale_files

    def spy(root, cutoff_epoch, **kwargs):
        captured.update(kwargs)
        return real(root, cutoff_epoch, **kwargs)

    monkeypatch.setattr(retention_mod, "purge_stale_files", spy)
    db, service, settings = await _make_retention_service(tmp_path)
    try:
        await service._cleanup_jobs(NOW, dry_run=True)
    finally:
        await db.close()

    assert captured.get("pattern") == "*.log"
    assert "protected" in captured, "日志清理必须传 protected（活跃任务日志绝不触碰）"
    assert isinstance(captured["protected"], frozenset)


def test_protected_entries_are_never_deleted(tmp_path):
    """protected 命中即跳过（含已过期的条目）。"""
    root = tmp_path / "jobs"
    root.mkdir()
    guarded = root / "active.log"
    guarded.write_bytes(b"a" * 100)
    os.utime(guarded, (OLD, OLD))
    stale = root / "stale.log"
    stale.write_bytes(b"s" * 40)
    os.utime(stale, (OLD, OLD))

    deleted, freed = purge_stale_files(
        root, CUTOFF, pattern="*.log", protected=frozenset({str(guarded)})
    )

    assert deleted == 1, "只有非保护条目被删"
    assert freed == 40
    assert guarded.exists(), "受保护条目即使已过期也绝不删除"
    assert not stale.exists()


def test_dump_style_purge_scans_all_entries_including_hidden(tmp_path):
    """dump 口径：pattern=None 走 iterdir，连隐藏条目也扫（"*" glob 会漏掉）。"""
    root = tmp_path / "dump"
    root.mkdir()
    visible = root / "dump-2020.sql.gz"
    visible.write_bytes(b"v" * 32)
    os.utime(visible, (OLD, OLD))
    hidden = root / ".dump-partial"
    hidden.write_bytes(b"h" * 8)
    os.utime(hidden, (OLD, OLD))
    fresh = root / "dump-2030.sql.gz"
    fresh.write_bytes(b"f" * 16)
    os.utime(fresh, (FRESH, FRESH))

    deleted, freed = purge_stale_files(root, CUTOFF)

    assert deleted == 2, "pattern=None 必须扫到隐藏条目（等价 iterdir）"
    assert freed == 40
    assert not visible.exists()
    assert not hidden.exists(), "隐藏条目也必须被扫到——这是 dump 旧实现的语义"
    assert fresh.exists()


def test_dry_run_writes_nothing_for_all_three_flavours(tmp_path):
    """dry-run 三处口径一致：只计数、零写。"""
    # dump 口径（pattern=None）
    dump_dir = tmp_path / "dump"
    dump_dir.mkdir()
    d = dump_dir / "dump-old.sql.gz"
    d.write_bytes(b"d" * 24)
    os.utime(d, (OLD, OLD))
    assert purge_stale_files(dump_dir, CUTOFF, dry_run=True) == (1, 24)
    assert d.exists()

    # logs 口径（pattern="*.log" + protected）
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    j = jobs_dir / "job.log"
    j.write_bytes(b"j" * 12)
    os.utime(j, (OLD, OLD))
    assert purge_stale_files(jobs_dir, CUTOFF, pattern="*.log", dry_run=True) == (1, 12)
    assert j.exists()

    # 归档口径（pattern=AUDIT_ARCHIVE_FILE_GLOB）
    arch = tmp_path / "archive"
    arch.mkdir()
    a = arch / "audit-1999.jsonl.gz"
    a.write_bytes(b"a" * 6)
    os.utime(a, (OLD, OLD))
    assert (
        purge_stale_files(arch, CUTOFF, pattern=AUDIT_ARCHIVE_FILE_GLOB, dry_run=True)
        == (1, 6)
    )
    assert a.exists()


def test_missing_root_returns_zero(tmp_path):
    """目录不存在时安全返回 (0, 0)，不抛异常（三处旧实现同款）。"""
    missing = tmp_path / "nope"
    assert purge_stale_files(missing, CUTOFF) == (0, 0)
    assert purge_stale_files(missing, CUTOFF, pattern="*.log") == (0, 0)
