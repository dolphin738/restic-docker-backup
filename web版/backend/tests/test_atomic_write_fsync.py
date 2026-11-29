"""P3 atomic_write_* 落盘 fsync：保证断电不丢最近写入（审查报告 §4 P3）。

atomic_write_bytes 用 mkstemp→写→chmod→os.replace 保证原子性，但缺 fsync
时数据可能仍在页缓存、断电即丢。与 site_restore_key.py:69-72 的密钥落盘同构，
在写句柄上 flush()+os.fsync() 后再 replace。
"""

from __future__ import annotations

import os
from pathlib import Path

from app.services import restore_fs


def test_atomic_write_bytes_fsyncs_before_replace(tmp_path: Path, monkeypatch) -> None:
    """写字节必须 fsync 写句柄；记录顺序（先 fsync 后 replace）。"""
    fsync_fds: list[int] = []
    replace_order: list[str] = []

    real_fsync = os.fsync
    real_replace = os.replace

    def spy_fsync(fd: int) -> None:
        fsync_fds.append(fd)
        real_fsync(fd)

    def spy_replace(src, dst) -> None:  # noqa: ANN001, ANN202
        replace_order.append("replace")
        assert fsync_fds, "os.replace 前应先 fsync 临时文件"
        real_replace(src, dst)

    monkeypatch.setattr(restore_fs.os, "fsync", spy_fsync)
    monkeypatch.setattr(restore_fs.os, "replace", spy_replace)

    path = tmp_path / "payload.bin"
    restore_fs.atomic_write_bytes(path, b"hello")

    assert path.read_bytes() == b"hello"
    assert len(fsync_fds) == 1, f"应恰好 fsync 一次，实际 {fsync_fds}"
    assert replace_order == ["replace"]


def test_atomic_write_json_also_fsyncs(tmp_path: Path, monkeypatch) -> None:
    """atomic_write_json 走 atomic_write_bytes，同样必须 fsync。"""
    fsync_calls: list[int] = []
    real_fsync = os.fsync

    def spy_fsync(fd: int) -> None:
        fsync_calls.append(fd)
        real_fsync(fd)

    monkeypatch.setattr(restore_fs.os, "fsync", spy_fsync)

    path = tmp_path / "state.json"
    restore_fs.atomic_write_json(path, {"b": 1, "a": 2})

    assert path.read_text(encoding="utf-8") == '{"a":2,"b":1}'
    assert len(fsync_calls) == 1, f"JSON 原子写也应 fsync 一次，实际 {fsync_calls}"
