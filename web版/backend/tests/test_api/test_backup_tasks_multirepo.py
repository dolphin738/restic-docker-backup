"""API 回归：多仓库下 E35 建任务即真实挂载 cron，E34 列表仍按当前仓库隔离。

真机取证：任务建在自建仓库 ``r261119-048e6n``，卡片显示下次执行时间却从不到点备份。
本文件从 API 侧锁死两条互补性质：

1. 自建仓库 POST 任务后，E35 内部 reload 必须把 ``backup-task-<id>`` 挂进真实调度器；
2. E34 列表仍只返回路径作用域仓库的任务（调度层改全仓库查询不得让 UI 串仓）。
"""

from __future__ import annotations

from conftest import ORIGIN, finish_bootstrap

OWN_REPO = "r261119-048e6n"
DEFAULT_REPO = "default"


async def _create(ns, repo_id: str, name: str, cron: str | None) -> dict:
    """经 API 在指定仓库建任务（与真机路径一致）。"""
    payload: dict[str, object] = {"name": name, "sources": ["/etc"]}
    if cron is not None:
        payload["cron"] = cron
    resp = await ns.client.post(
        f"/api/repos/{repo_id}/backup-tasks", json=payload, headers=ORIGIN
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _list(ns, repo_id: str) -> list[dict]:
    """取指定仓库的 E34 卡片列表。"""
    resp = await ns.client.get(f"/api/repos/{repo_id}/backup-tasks")
    assert resp.status_code == 200, resp.text
    return resp.json()["items"]


async def test_e35_create_in_non_default_repo_mounts_real_cron_trigger(app_client):
    """自建仓库建 cron 任务 → E35 内部 reload 后 jobstore 里有 backup-task-<id>。"""
    ns = app_client
    await finish_bootstrap(ns)
    await ns.app.state.repos_repo.create(OWN_REPO, "自建仓库")

    created = await _create(ns, OWN_REPO, "自建仓库每日备份", "0 3 * * *")
    scheduler = ns.app.state.scheduler
    ids = {str(job.id) for job in scheduler._scheduler.get_jobs()}  # noqa: SLF001

    assert f"backup-task-{created['id']}" in ids
    # 卡片推导（同步）与真实挂载同时成立，证明修复点在挂载而非 next_fire_time
    own_cards = await _list(ns, OWN_REPO)
    assert len(own_cards) == 1
    assert own_cards[0]["next_run_at"] is not None


async def test_e34_list_stays_repo_scoped_after_multirepo_scheduler_change(app_client):
    """E34 防串仓：default 与自建仓库各一任务，两侧列表只看到自己的任务。

    修复把调度层换成 ``list_all_repos`` 后，列表接口必须继续调用
    ``list_all(repo_id)``——本用例让两侧任务同时存在，任何一侧漏过滤都会红。
    """
    ns = app_client
    await finish_bootstrap(ns)
    await ns.app.state.repos_repo.create(OWN_REPO, "自建仓库")

    default_task = await _create(ns, DEFAULT_REPO, "默认仓库任务", "0 4 * * *")
    own_task = await _create(ns, OWN_REPO, "自建仓库任务", "0 3 * * *")

    default_cards = await _list(ns, DEFAULT_REPO)
    own_cards = await _list(ns, OWN_REPO)

    assert [card["id"] for card in default_cards] == [default_task["id"]]
    assert [card["id"] for card in own_cards] == [own_task["id"]]
    assert default_task["id"] != own_task["id"]
