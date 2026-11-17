"""NoopNotifier ↔ Notifier 接口签名护栏（C4，owner 2026-11-18 裁决 Q2 选项 3）。

事实核查：`set_password_command_env` 的「双实现」是误判——只有一个模块级真实现
（rclone_crypto.set_password_command_env），类方法只是委托调用，无第二份可统一，
否决收敛。真问题是 job_runner.NoopNotifier 手抄了 Notifier 的 on_start/on_finish
签名（含 5 个 keyword 参数），Notifier 加参数时它必须无编译器帮助地同步。

继承 Notifier 需覆写构造（反模式）；Protocol 仍需各写签名（只加静态检查）。
故用零生产改动的 AST 护栏：提取两方法的参数名（含 kwonly），断言完全一致——
接口漂移即红，把「必须同步」这个不变量交给 CI。
"""

from __future__ import annotations

import ast
from pathlib import Path

_APP = Path(__file__).resolve().parents[1] / "app"


def _signature(path: Path, class_name: str, method: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """返回 (位置参数名含 self, 仅关键字参数名)；找不到则断言失败。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for fn in node.body:
                if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef) and fn.name == method:
                    pos = tuple(arg.arg for arg in fn.args.posonlyargs + fn.args.args)
                    kwonly = tuple(arg.arg for arg in fn.args.kwonlyargs)
                    return pos, kwonly
    raise AssertionError(f"{path.name} 里找不到 {class_name}.{method}")


def test_noop_notifier_signatures_match_real_notifier() -> None:
    """NoopNotifier 的 on_start/on_finish 参数签名必须与 Notifier 逐字一致。"""
    real = _APP / "services" / "notifier.py"
    noop = _APP / "services" / "job_runner.py"
    for method in ("on_start", "on_finish"):
        assert _signature(noop, "NoopNotifier", method) == _signature(real, "Notifier", method), (
            f"NoopNotifier.{method} 与 Notifier.{method} 签名漂移，Notifier 改参数时须同步空实现"
        )
