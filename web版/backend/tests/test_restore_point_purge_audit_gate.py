"""恢复点淘汰审计唯一出口护栏（C2，owner 2026-11-18 裁决选项 1）。

事实核查：`site_restore_cleanup.py` 并非扫描所疑的浅包装——它承担 restore_fs
（纪律「只做 IO 不碰 DB」）结果的唯一审计埋点出口（AUDIT_RESTORE_POINT_PURGE
全后端仅此一处），保证「删目录必留痕」；接缝位置正确，重定位会破坏 IO/DB 纪律
或让 apply/rollback 调用绕远，故否决重定位。

本护栏把模块 docstring 声称的「唯一出口」变成 CI 可查：AST 断言 app/ 下对
`evict_restore_points` 的引用（含作为 asyncio.to_thread 参数传入的 Attribute 节点）
只出现在 restore_fs.py（定义）与 site_restore_cleanup.py（唯一编排调用）。
任何模块绕过编排层直接调 IO 层即红——那是「删目录不留痕」的开始。
"""

from __future__ import annotations

import ast
from pathlib import Path

_ALLOWED = {"restore_fs.py", "site_restore_cleanup.py"}


def test_only_cleanup_orchestrator_references_evict_restore_points() -> None:
    """app/ 下只有定义处与唯一编排层可引用 evict_restore_points。"""
    app_root = Path(__file__).resolve().parents[1] / "app"
    offenders: dict[str, list[int]] = {}
    for source in app_root.rglob("*.py"):
        if source.name in _ALLOWED:
            continue
        tree = ast.parse(source.read_text(encoding="utf-8"))
        hits = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute) and node.attr == "evict_restore_points"
        ]
        if hits:
            offenders[str(source.relative_to(app_root))] = hits
    assert offenders == {}, f"绕过审计编排层直接引用 evict_restore_points：{offenders}"


def test_cleanup_module_actually_references_it() -> None:
    """反向断言：唯一出口确实还在（防上一条因编排层被删而假绿）。"""
    cleanup = Path(__file__).resolve().parents[1] / "app" / "services" / "site_restore_cleanup.py"
    tree = ast.parse(cleanup.read_text(encoding="utf-8"))
    assert any(
        isinstance(node, ast.Attribute) and node.attr == "evict_restore_points"
        for node in ast.walk(tree)
    ), "site_restore_cleanup 不再引用 evict_restore_points，唯一出口已失效"
