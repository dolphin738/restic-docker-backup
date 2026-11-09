"""全站备份包的段判定（A 级 D7 / Q9–Q24）——**唯一实现点**。

为什么单独成模块：段清单同时被三处判定——服务层（采集 / 落地 / 预检）、仓储层
（``SiteRepo.replace_all`` 的清表与插入）、路由层（审计 detail）。判定写在服务层会让
仓储反向依赖服务（服务已 import 仓储，成环）；各写一份则 B 级 W-B1 把 ``sections``
扩成「段 → 条目」两级时要改三处、漏一处就静默错。故落在 ``app/utils/`` 这个纯函数层：
两侧都只依赖 util，无环、单点。

约定：
- ``None`` = **全段**（既有 replace 行为一个字节不动，Q3）；
- 判定入参一律是 :func:`materialize` 的产物（``frozenset`` 或 ``None`），
  判定函数**不再消费**入参——入参声明为 ``Iterable``，若由判定函数自己 ``set()``，
  生成器在第一次判定就被耗尽，后续段会被静默当成「未勾选」。
"""

from __future__ import annotations

from collections.abc import Iterable

from app.constants import SITE_DATA_BUNDLE

__all__ = ["data_bundle_selected", "is_selected", "materialize"]


def materialize(sections: Iterable[str] | None) -> frozenset[str] | None:
    """把段清单物化成不可变集合——**每个入口只调一次**，之后只传集合。"""

    return None if sections is None else frozenset(sections)


def is_selected(sections: frozenset[str] | None, key: str) -> bool:
    """该段是否随包 / 是否落地。``None`` = 全段。"""

    return sections is None or key in sections


def data_bundle_selected(sections: frozenset[str] | None) -> bool:
    """Q24 精确规则：``jobs`` / ``sessions`` 清空、活跃作业 409、``logged_out``
    只由「① 数据四件套」是否勾选决定。

    四件套联动（Q10）保证四段同进同出，故取交集是否非空即可；``None`` = 全段。
    """

    return sections is None or bool(sections & SITE_DATA_BUNDLE)
