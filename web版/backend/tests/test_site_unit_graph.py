"""E81 导出侧依赖图（批次 4 `S1-4`）单测。

守护口径（核查报告 §9.6 判据 13 / 14 / 风险 ⑥）：
1. ``edges`` 必须与 ``build_units().requires`` 逐项同源——不准路由层重写 G3/G5；
2. 响应是 **owner 口径**，不含 ``unit_id`` / 口令 / ``enc:v2:`` 密文 / config key 名；
3. 端点挂 `_PROTECTED`（未登录不可读）。
"""

from __future__ import annotations

import json

from conftest import ORIGIN, finish_bootstrap

from app.services import site_restore
from app.utils.restore_units import build_units


def _edges_from_state(state) -> set[tuple[str, str, str]]:
    us = build_units(state, b"\x00" * 16)
    by_id = us.by_id
    return {
        (unit.owner_id, by_id[req.unit_id].owner_id, req.reason)
        for unit in us.units
        for req in unit.requires
        if req.unit_id in by_id
    }


async def test_unit_graph_edges_match_build_units(make_app):
    """端点 edges ≡ build_units 的 requires（映射回 owner），漏一条即红。"""
    ns = await make_app()
    await finish_bootstrap(ns)
    resp = await ns.client.get("/api/site-backup/unit-graph", headers=ORIGIN)
    assert resp.status_code == 200, resp.text
    graph = resp.json()

    state = await site_restore._load_db_state(ns.app)
    expected = _edges_from_state(state)
    got = {(e["from"], e["to"], e["reason_code"]) for e in graph["edges"]}
    assert got == expected, f"edges 与 build_units 漂移：got={got} expected={expected}"

    # G5 单向：default→global 必须在，反向 global→default 必须不在。
    assert ("default", "global", "G5:default_global") in got
    assert ("global", "default", "G5:default_global") not in got

    kinds = {u["kind"] for u in graph["units"]}
    assert {"repo", "global", "admin"} <= kinds
    for edge in graph["edges"]:
        assert set(edge) == {"from", "to", "reason_code", "reason_text"}
        assert edge["reason_text"]


async def test_unit_graph_hides_handles_and_secrets(make_app):
    """R-028-02 / S3：句柄、口令、密文、config key 名一律不出现在响应里。"""
    ns = await make_app()
    await finish_bootstrap(ns)
    resp = await ns.client.get("/api/site-backup/unit-graph", headers=ORIGIN)
    assert resp.status_code == 200, resp.text
    raw = json.dumps(resp.json(), ensure_ascii=False)

    for forbidden in ("unit_id", "pack_salt", "enc:v2:", "password", "rclone.pass"):
        assert forbidden not in raw, f"响应泄漏了 {forbidden}"
    # 单元行的键必须是白名单（防将来往里塞第二份句柄）。
    for unit in resp.json()["units"]:
        assert set(unit) == {"owner", "kind", "display_name", "counts", "disabled_reason"}


async def test_unit_graph_requires_session(make_app):
    """风险 ⑥：新端点与其它 site-backup 端点同守卫，未登录不可读。"""
    ns = await make_app()
    resp = await ns.client.get("/api/site-backup/unit-graph", headers=ORIGIN)
    # 首启门可能先于会话门返回 403（与 test_deploy_mode.py:145 同口径）。
    assert resp.status_code in (401, 403), resp.text
