#!/usr/bin/env python3
"""契约计数 ↔ 测试断言一致性门禁（CI 快速失败 + 防断言被抽空）。

## 为什么需要它

2026-11-21 真机事故：并发改动把契约 ``schemas`` 从 128 增到 130（新增
``NotifyTestRequest``），而 ``tests/test_api/test_site_restore_v2_api.py`` 里硬编码的
``== 129`` 没跟着改。提交前只跑了 ruff / 红线 / 契约重生，**没重跑 pytest**，于是这条
不干净一路漏到推送之后，靠团队补 ``f9776c7`` 才修掉。

``pytest`` 当然也能抓（那条断言本身就会红），但它有两个短板：

1. **慢且晚**：全量套件 ~8 分钟，一条数字过期要等跑完才知道；
2. **哑**：断言被整段删掉时 pytest 反而全绿——「用删断言来修红」这种最坏操作无人拦。

本脚本把「代码真值」与「测试里硬编码的数字」逐项比对，**在 pytest 之前**失败，并直接
告诉你要改哪一行；同时保留一条反向护栏：某类断言若一条都找不到，以「断言缺失」失败。

## 比对项

| key                            | 代码真值来源                                  |
| ------------------------------ | --------------------------------------------- |
| ``openapi.paths``              | ``create_app().openapi()["paths"]``           |
| ``openapi.schemas``            | ``create_app().openapi()["components"]["schemas"]`` |
| ``constants.ERROR_STATUS``     | ``app.constants.ERROR_STATUS``                |
| ``repo_type.REPO_URL_PREFIXES``| ``app.utils.repo_type.REPO_URL_PREFIXES``     |

新增比对项只需往 ``GATES`` 里加一条（正则 + 真值读数），无需改扫描逻辑。

## 用法

在 ``web版/`` 下（任意 cwd 均可——路径按脚本位置解析）：

    backend/.venv/Scripts/python.exe scripts/check_contract_counts.py   # Windows
    backend/.venv-linux/bin/python  scripts/check_contract_counts.py    # WSL / Linux

退出码：0 = 全部一致；1 = 有不一致或断言缺失；2 = 导入/扫描失败。
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]  # web版/
BACKEND = ROOT / "backend"
TESTS = BACKEND / "tests"


@dataclass(frozen=True)
class Gate:
    """一个需要被测试断言的计数项。"""

    key: str
    patterns: tuple[str, ...]
    hint: str


# 正则只认「行首（可缩进）的 assert len(...) == N」这一种写法（本仓库既有风格），
# 捕获组即断言值。**必须以 ^\s*assert 锚定**：否则被 `#` 注释掉的断言仍会被匹配到，
# 「删断言修红」的反向护栏就形同虚设（2026-11-21 自测踩到）。
GATES: tuple[Gate, ...] = (
    Gate(
        key="openapi.paths",
        patterns=(
            r"^\s*assert\s+len\(\s*paths\s*\)\s*==\s*(\d+)",
            r"^\s*assert\s+len\(\s*spec\[[\"']paths[\"']\]\s*\)\s*==\s*(\d+)",
        ),
        hint="端点增减后：跑 gen-openapi.py 重生契约，并同步 test_site_restore_v2_api.py 的 paths 断言",
    ),
    Gate(
        key="openapi.schemas",
        patterns=(r"^\s*assert\s+len\(\s*spec\[[\"']components[\"']\]\[[\"']schemas[\"']\]\s*\)\s*==\s*(\d+)",),
        hint="schema 增减后：跑 gen-openapi.py + pnpm gen:api，并同步 schemas 断言（本条 2026-11-21 事故就属于这类）",
    ),
    Gate(
        key="constants.ERROR_STATUS",
        patterns=(r"^\s*assert\s+len\(\s*ERROR_STATUS\s*\)\s*==\s*(\d+)",),
        hint="错误码增减后：同步 constants.py::ERROR_STATUS / errors.py / 架构文档 §5.0，并更新全部 ERROR_STATUS 断言",
    ),
    Gate(
        key="repo_type.REPO_URL_PREFIXES",
        patterns=(r"^\s*assert\s+len\(\s*REPO_URL_PREFIXES\s*\)\s*==\s*(\d+)",),
        hint="仓库 URL 前缀增减后：同步 app/utils/repo_type.py 与该断言",
    ),
)


def _actual_counts() -> dict[str, int]:
    """代码侧真值（不启服务、不连库，与 gen-openapi.py 同口径）。"""
    sys.path.insert(0, str(BACKEND))

    from app.constants import ERROR_STATUS  # noqa: PLC0415 - 需先注入 sys.path
    from app.main import create_app  # noqa: PLC0415
    from app.utils.repo_type import REPO_URL_PREFIXES  # noqa: PLC0415

    spec = create_app().openapi()
    return {
        "openapi.paths": len(spec.get("paths", {})),
        "openapi.schemas": len(spec["components"]["schemas"]),
        "constants.ERROR_STATUS": len(ERROR_STATUS),
        "repo_type.REPO_URL_PREFIXES": len(REPO_URL_PREFIXES),
    }


def _scan_assertions(gate: Gate) -> list[tuple[Path, int, int]]:
    """扫 tests/ 下所有 .py，返回 (文件, 行号, 断言值)。"""
    hits: list[tuple[Path, int, int]] = []
    for path in sorted(TESTS.rglob("*.py")):
        text = path.read_text(encoding="utf-8", errors="replace")
        for pattern in gate.patterns:
            for match in re.finditer(pattern, text, re.MULTILINE):
                line_no = text.count("\n", 0, match.start()) + 1
                hits.append((path, line_no, int(match.group(1))))
    return hits


def main() -> int:
    try:
        actual = _actual_counts()
    except Exception as exc:  # noqa: BLE001 - 导入失败要给可读原因，不是 traceback
        print(f"✗ 无法读取代码侧计数（导入后端失败）：{exc}", file=sys.stderr)
        return 2

    print("契约计数 ↔ 测试断言（代码真值取自 app.main / app.constants / app.utils.repo_type）")
    print()
    print(f"  {'计数项':<32}{'代码真值':>10}{'断言处数':>10}   断言值")
    failures: list[str] = []
    total_hits = 0

    for gate in GATES:
        value = actual[gate.key]
        hits = _scan_assertions(gate)
        total_hits += len(hits)
        declared = sorted({raw for _, _, raw in hits})
        shown = "、".join(str(v) for v in declared) if declared else "（无断言）"
        print(f"  {gate.key:<32}{value:>10}{len(hits):>10}   {shown}")

        if not hits:
            failures.append(
                f"✗ {gate.key}：测试里找不到任何计数断言（本应有一条 `assert len(...) == {value}`）\n"
                "    断言缺失视为违规——请恢复断言，而不是删掉它让流水线变绿"
            )
            continue

        bad = [(path, line_no, raw) for path, line_no, raw in hits if raw != value]
        if bad:
            detail = "\n".join(f"    {path.relative_to(ROOT)}:{line_no}  断言 {raw}" for path, line_no, raw in bad)
            failures.append(
                f"✗ {gate.key}：代码真值 {value}，但 {len(bad)}/{len(hits)} 处断言不一致\n{detail}\n"
                f"    修法：{gate.hint}"
            )

    print()
    if failures:
        for item in failures:
            print(item)
            print()
        print(f"✗ 契约计数门禁未通过（{len(failures)}/{(len(GATES))} 项有问题）")
        return 1

    print(f"✓ 全部一致：{len(GATES)} 个计数项 / {total_hits} 处断言")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
