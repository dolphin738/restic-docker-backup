"""密码文件路径布局单一真源护栏（C1，owner 2026-11-18 裁决选项 2）。

布局 `<passfile_root>/<repo_id>/password` 的唯一实现点是 Settings.passfile_path
（settings.py:194）。事实核查证明：服务/路由层的所谓"直连"其实都调这个方法，
并未绕过真源；两个薄包装（crypto.passfile / env_sync.passfile_path）各有职责保留。
本护栏把"不得在服务层手拼宿主机密码文件路径"变成 CI 可查：用 AST 精确识别
`/ ... / "password"` 的路径除法拼接（不误报注释/字段名/包内 f-string），
断言除 settings.py 外零命中——任何人在服务层再手拼一遍即红。
"""

from __future__ import annotations

import ast
from pathlib import Path


def _password_path_divisions(path: Path) -> list[int]:
    """返回该文件里 `/ ... / "password"` 路径除法拼接的行号。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    lines: set[int] = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div)):
            continue
        if any(
            isinstance(sub, ast.Constant) and sub.value == "password"
            for sub in ast.walk(node)
        ):
            lines.add(node.lineno)
    return sorted(lines)


def test_only_settings_builds_host_passfile_path() -> None:
    """宿主机密码文件路径只能在 settings.py 手拼；其它模块必须走 Settings.passfile_path。"""
    app_root = Path(__file__).resolve().parents[1] / "app"
    offenders: dict[str, list[int]] = {}
    for source in app_root.rglob("*.py"):
        if source.name == "settings.py":
            continue
        hits = _password_path_divisions(source)
        if hits:
            offenders[str(source.relative_to(app_root))] = hits
    assert offenders == {}, f"服务/路由层手拼了密码文件路径，应改用 Settings.passfile_path：{offenders}"


def test_settings_still_owns_the_single_layout() -> None:
    """真源本身确实存在（防上一条因真源被删而假绿）。"""
    settings = Path(__file__).resolve().parents[1] / "app" / "settings.py"
    assert _password_path_divisions(settings), "settings.py 不再构造 <root>/<repo_id>/password 布局"
