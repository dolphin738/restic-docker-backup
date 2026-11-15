"""陈旧文件清理的唯一实现（P1-9）。

存在理由：每日维护的「扫目录 → 判 mtime 过期 → unlink → OSError 逐项隔离」骨架
原先有三份——``services/dump.py``、``services/retention.py`` 的日志清理与归档清理。
三份各自演化，已演化出真实缺陷：**归档那份没有 ``is_symlink()`` 分支**，于是

  ① 链接指向旧的大目标时，``entry.stat()`` 跟随链接取到目标体积，
     ``freed_bytes`` 虚报（实际只删了链接本体）；
  ② 链接指向新目标时，``stat().st_mtime`` 跟随到目标，判定「未过期」，
     陈旧链接永不被清理（目录卫生退化）。

本模块把三处收敛为一份，**符号链接分支优先且恒定**，消除「改一处漏一处」。

S1 边界：本模块**不含任何路径字面量**——root 一律由调用方从 settings 白名单传入，
本模块只做「在给定 root 下、按给定 pattern 删除过期条目」，不递归、不越界。
（``verify_redlines.sh`` 的 S1 豁免名单不含 ``utils/``，此处出现路径字面量即 Blocker。）

调用方契约：
  - dump：``pattern=None``（全条目扫描，等价 ``iterdir()``）；
  - 日志：``pattern="*.log"`` + ``protected=<活跃任务日志路径集合>``；
  - 归档：``pattern=AUDIT_ARCHIVE_FILE_GLOB``。
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path


def purge_stale_files(
    root: Path,
    cutoff_epoch: float,
    *,
    pattern: str | None = None,
    protected: Iterable[str] = frozenset(),
    dry_run: bool = False,
) -> tuple[int, int]:
    """删除 ``root`` 下一级目录中 mtime 早于 ``cutoff_epoch`` 的条目（不递归、S1）。

    Args:
        root: 待清理目录（白名单来源由调用方保证，本模块不校验路径）。
        cutoff_epoch: mtime 早于此 epoch 秒的条目删除。
        pattern: glob 模式（相对 ``root``）；``None`` 表示扫描全部条目（``iterdir``）。
        protected: 受保护条目路径字符串集合，命中则跳过（如活跃任务日志）。
        dry_run: 只判定不写；返回 ``(候选数, 预计释放字节)``，不产生任何写。

    Returns:
        ``(deleted_count, freed_bytes)``（dry-run 时为候选数 / 预计字节）。

    Note:
        **符号链接只删链接本体、绝不跟随**：不调用 ``stat()``（会跟随到目标），
        链接体积计 0 字节。这既防白名单外目标被间接触达（S1），也避免把目标
        体积记成本次释放量（虚报）。
        单个条目失败（``OSError``）只跳过该条，不中断整轮清理。
    """
    deleted = 0
    freed = 0
    if not root.is_dir():
        return deleted, freed

    entries = root.iterdir() if pattern is None else root.glob(pattern)
    for entry in entries:
        if str(entry) in protected:
            continue
        try:
            if entry.is_symlink():
                # 符号链接只删链接本身、绝不跟随（S1：白名单外的目标不可被间接触达；
                # 链接无保留价值，link 字节计 0——用 stat() 会跟随到目标而虚报体积）
                if not dry_run:
                    entry.unlink()
                deleted += 1
                continue
            stat = entry.stat()
            if not entry.is_file() or stat.st_mtime >= cutoff_epoch:
                continue
            if not dry_run:
                entry.unlink()
        except OSError:
            continue  # 单文件失败不中断整轮清理（逐项隔离）
        deleted += 1
        freed += stat.st_size
    return deleted, freed
