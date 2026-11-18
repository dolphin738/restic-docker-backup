"""constants ↔ enums 枚举单一真源守护（D4，owner 2026-11-17 裁决选项 1）。

constants.JOB_TYPES / JOB_STATUSES 已从 schemas.enums 的 StrEnum 派生，
本测试锁两条不变量：①tuple 恒等于枚举 values（派生关系不被手工改写破坏）；
②schemas/enums.py 保持叶子（零 app import）——否则 constants → enums 这条边会成环。
"""

from __future__ import annotations

import ast
from pathlib import Path

from app.constants import JOB_STATUSES, JOB_TYPES
from app.schemas.enums import JobStatus, JobType


def test_job_tuples_are_projections_of_wire_enums() -> None:
    """tuple 必须是枚举的投影——手工改任一处即漂移。"""
    assert tuple(item.value for item in JobType) == JOB_TYPES
    assert tuple(item.value for item in JobStatus) == JOB_STATUSES


def test_enums_module_stays_leaf_to_keep_constants_dependency_acyclic() -> None:
    """enums.py 只许依赖标准库：一旦 import app.*，constants → enums 就成环。"""
    path = Path(__file__).resolve().parents[1] / "app" / "schemas" / "enums.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all(not alias.name.startswith("app") for alias in node.names), node.names
        elif isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("app"), node.module
