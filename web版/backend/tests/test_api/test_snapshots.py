"""API 集成：E17 快照列表 ``?tag=`` 服务端过滤（X2 owner 裁决，任务标签联动 R-026）。

restic 探测以 ``run_json`` 替身覆盖（预录 ``snapshots --json`` 输出），路由/过滤/分页
全走真实代码路径。断言点：
- 过滤语义为**包含**（快照 tags 数组含该 tag 即保留，任务 tag 形如 ``task-<id>``）；
- 不传参行为与既有契约完全一致；
- restic argv 不带 ``--tag``（S2 白名单不扩面，Python 侧过滤）；
- ``?all=true`` 返回 offset 起全部条目（前端「全部」档），total/limit/offset 照常回显。
"""

from __future__ import annotations

import json

from _test_helpers import patch_run_json
from conftest import finish_bootstrap


def _snapshot_line(snapshot_id: str, tags: list[str], time: str) -> str:
    """构造一条 ``snapshots --json`` NDJSON 行（字段形态对齐 fixtures/restic-json）。"""
    return json.dumps(
        {
            "time": time,
            "tree": "0" * 64,
            "paths": ["/sources/etc"],
            "hostname": "nas",
            "username": "root",
            "tags": tags,
            "id": snapshot_id,
            "short_id": snapshot_id[:8],
        }
    )


SNAPSHOT_A = "a" * 64
SNAPSHOT_B = "b" * 64

SNAPSHOTS_LINES = [
    _snapshot_line(SNAPSHOT_A, ["task-1"], "2026-10-01T03:00:00+08:00"),
    _snapshot_line(SNAPSHOT_B, ["task-2", "auto"], "2026-10-02T03:00:00+08:00"),
]


def _patch_run_json(ns, lines: list[str]) -> list[list[str]]:
    """替身 run_json：记录 argv 供白名单断言。返回 argv 收集器。"""
    argv_log: list[list[str]] = []
    patch_run_json(ns, lines=lines, argv_log=argv_log)
    return argv_log


async def _setup_repo(ns) -> list[list[str]]:
    """配置默认仓库 url（E17 前置，P3-C 起 url 落在 repos 表）并挂 run_json 替身。"""
    await ns.app.state.repos_repo.update("default", url="/repo")
    return _patch_run_json(ns, SNAPSHOTS_LINES)


async def test_e17_without_tag_returns_all(app_client):
    """不传 tag：行为与既有契约完全一致（全部快照、按时间倒序）。"""
    ns = app_client
    await finish_bootstrap(ns)
    await _setup_repo(ns)

    resp = await ns.client.get("/api/snapshots")
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 2
    assert [item["id"] for item in body["items"]] == [SNAPSHOT_B, SNAPSHOT_A]  # 最新在前


async def test_e17_tag_filter_keeps_snapshots_containing_tag(app_client):
    """``?tag=task-1`` → 只回 tags 数组包含该 tag 的快照。"""
    ns = app_client
    await finish_bootstrap(ns)
    await _setup_repo(ns)

    resp = await ns.client.get("/api/snapshots", params={"tag": "task-1"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 1
    assert body["items"][0]["id"] == SNAPSHOT_A
    assert body["items"][0]["tags"] == ["task-1"]


async def test_e17_tag_filter_no_match_returns_empty(app_client):
    """无匹配 tag → 空列表 + total=0（分页壳完整，非 404）。"""
    ns = app_client
    await finish_bootstrap(ns)
    await _setup_repo(ns)

    resp = await ns.client.get("/api/snapshots", params={"tag": "task-9"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 0
    assert body["items"] == []


async def test_e17_tag_filter_never_passes_tag_to_restic(app_client):
    """过滤在 Python 侧做：restic argv 不出现 --tag（S2 白名单不扩面）。"""
    ns = app_client
    await finish_bootstrap(ns)
    argv_log = await _setup_repo(ns)

    await ns.client.get("/api/snapshots", params={"tag": "task-1"})
    assert len(argv_log) == 1
    assert "--tag" not in argv_log[0]


async def test_e17_requires_session(app_client):
    resp = await app_client.client.get("/api/snapshots")
    assert resp.status_code == 401


async def test_e17_size_comes_from_snapshot_summary(app_client):
    """E17 响应 size 取自 summary.total_bytes_processed（parser→router→schema 链路）。

    同时断言未带 summary 的快照 size 为 null（老快照兼容），且不取仓库增量 data_added。
    """
    ns = app_client
    await finish_bootstrap(ns)
    await ns.app.state.repos_repo.update("default", url="/repo")  # E17 前置（同 _setup_repo）

    with_summary = json.dumps(
        {
            "time": "2026-10-03T03:00:00+08:00",
            "paths": ["/sources/etc"],
            "hostname": "nas",
            "tags": ["task-1"],
            "id": "c" * 64,
            "summary": {
                "total_bytes_processed": 4096,
                "data_added": 1473,
                "data_added_packed": 980,
            },
        }
    )
    _patch_run_json(ns, [with_summary, SNAPSHOTS_LINES[0]])

    resp = await ns.client.get("/api/snapshots")
    assert resp.status_code == 200
    items = resp.json()["items"]

    by_id = {item["id"]: item for item in items}
    assert by_id["c" * 64]["size"] == 4096  # 最新在前；summary 真值
    assert by_id[SNAPSHOT_A]["size"] is None  # 无 summary 的老快照兼容


# ---------------------------------------------------------------- ?all=true（前端「全部」档）


def _many_snapshot_lines(count: int = 8) -> list[str]:
    """构造 count 条快照（时间递增，id 各异），供 all/分页对比断言。"""
    return [
        _snapshot_line(f"{i:064d}", [], f"2026-10-{i + 1:02d}T03:00:00+08:00")
        for i in range(1, count + 1)
    ]


async def _setup_many(ns, count: int = 8) -> None:
    """配置仓库 url 并挂 count 条快照的 run_json 替身。"""
    await ns.app.state.repos_repo.update("default", url="/repo")
    _patch_run_json(ns, _many_snapshot_lines(count))


async def test_e17_all_true_returns_every_item_with_total_unchanged(app_client):
    """``limit=5&all=true`` → 返回全部 8 条（最新在前），total 仍为 8，limit 回显 5。"""
    ns = app_client
    await finish_bootstrap(ns)
    await _setup_many(ns, 8)

    resp = await ns.client.get("/api/snapshots", params={"limit": 5, "all": True})
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["items"]) == 8  # 突破 limit=5，全部返回
    assert body["total"] == 8  # total 为过滤后全量，不随分页变
    assert body["limit"] == 5  # 请求 limit 照常回显
    assert body["offset"] == 0
    # 时间倒序：最新（第 8 条）在前
    assert body["items"][0]["id"] == "0" * 63 + "8"


async def test_e17_all_true_overrides_limit_and_offset(app_client):
    """all=true 与 limit/offset 共存 → 以 all 为准，从 offset 起取全部，忽略 limit 切片。"""
    ns = app_client
    await finish_bootstrap(ns)
    await _setup_many(ns, 8)

    resp = await ns.client.get("/api/snapshots", params={"limit": 2, "offset": 5, "all": True})
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["items"]) == 3  # offset=5 起剩 3 条，不受 limit=2 限制
    assert body["total"] == 8
    assert body["limit"] == 2  # 回显请求值
    assert body["offset"] == 5


async def test_e17_all_false_keeps_original_pagination(app_client):
    """``all=false``（含缺省）→ 原分页行为不变：limit 切片生效。"""
    ns = app_client
    await finish_bootstrap(ns)
    await _setup_many(ns, 8)

    for params in ({"limit": 5}, {"limit": 5, "all": False}):
        resp = await ns.client.get("/api/snapshots", params=params)
        assert resp.status_code == 200
        body = resp.json()
        assert len(body["items"]) == 5
        assert body["total"] == 8
        assert body["limit"] == 5
