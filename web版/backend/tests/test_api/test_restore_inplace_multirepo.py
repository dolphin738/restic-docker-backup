"""API 回归：多仓库场景下原位恢复双重锁必须按当前仓库读取快照 paths。

取证背景（真机 docker，快照 ``a2d6f91d``，用户自建仓库）：点击「原位恢复」后
``POST /api/restore/preview`` 返回 403::

    {"code":"RESTORE_FORBIDDEN","message":"原位恢复目标不在该快照的备份路径范围内",
     "data":{"target":"/sources/1panel_backup/system_snapshot","snapshot_paths":[]}}

``target`` 本身合法（展示路径 ``/1panel_backup/system_snapshot`` + ``/sources``），
但 ``snapshot_paths`` 为空——快照明明存在于自建仓库，只有「去 default 仓库查快照」
才能解释。根因是 ``_enforce_inplace_lock`` 未把路由注入的 ``repo_id`` 传给
``CompareService.snapshot_roots``（同链路的 ``diff`` / ``_current_overwrite_count``
都传了）。

本文件用**仓库感知的 restic 替身**锁死该场景：自建仓库有该快照且 paths 非空，
default 仓库没有该快照（回放空 ``snapshots --json``）。于是：
- 漏传 repo_id → 双重锁必然拿到 ``[]`` → 403（复现用户实拍响应）；
- 正确传 repo_id → 预览 200 / 执行 202，且 spy 断言实参为自建仓库 id。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from conftest import ORIGIN, finish_bootstrap

from app.db.repositories.repo_repo import DEFAULT_REPO_ID
from app.services import compare as compare_module
from app.services.compare import CompareService
from app.services.restic import ProbeResult
from app.utils.time import parse_iso

SNAPSHOT_ID = "c" * 64
SHORT_ID = SNAPSHOT_ID[:8]
# 用户实拍的目标与展示路径（docker 白名单 /sources 前缀）
ROOT = "/sources/1panel_backup/system_snapshot"
DISPLAY_ROOT = "/1panel_backup/system_snapshot"
SNAPSHOT_MTIME = "2026-01-03T12:00:00Z"
DISK_MTIME = "2026-02-04T08:30:00Z"
OWN_REPO = "own-repo"
OWN_URL = "/repo/own-repo"
DEFAULT_URL = "/repo/default"
OWN_HEADERS = {**ORIGIN, "X-Repo-Id": OWN_REPO}


def _epoch(value: str) -> float:
    """ISO → epoch（走 utils/time，C8 时间语义唯一实现点）。"""
    moment = parse_iso(value)
    assert moment is not None
    return moment.timestamp()


class _FakeOs:
    """``os.stat`` 替身：目标文件存在且 mtime 与快照不同（→ 记为待覆盖）。"""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def stat(self, path: str) -> SimpleNamespace:
        """返回 stat 形状对象（本用例中所有路径都存在）。"""
        self.calls.append(path)
        return SimpleNamespace(st_mtime=_epoch(DISK_MTIME), st_size=512)


@pytest.fixture()
def fake_disk(monkeypatch):
    """把 compare 模块的 ``os`` 换成替身（与既有恢复用例同款手法）。"""
    fake = _FakeOs()
    monkeypatch.setattr(compare_module, "os", fake)
    return fake


def _snapshot_line() -> str:
    """构造自建仓库里的 ``snapshots --json`` 记录（paths 非空）。"""
    return json.dumps(
        [
            {
                "id": SNAPSHOT_ID,
                "short_id": SHORT_ID,
                "time": "2026-01-03T12:00:00.000000000Z",
                "tree": "0" * 64,
                "paths": [ROOT],
                "hostname": "nas",
                "tags": ["task-1"],
            }
        ]
    )


def _ls_lines() -> list[str]:
    """构造自建仓库里的 ``ls --json`` 文件条目（容器形态路径）。"""
    return [
        json.dumps(
            {
                "name": "snapshot.tar",
                "type": "file",
                "path": f"{ROOT}/snapshot.tar",
                "size": 512,
                "mtime": SNAPSHOT_MTIME,
                "struct_type": "node",
            }
        )
    ]


def _install_repo_aware_restic(ns) -> dict[str, list[str]]:
    """按 ``RESTIC_REPOSITORY`` 区分仓库回放：只有自建仓库有该快照。

    Returns:
        ``{"snapshots": [repo_url, ...], "ls": [repo_url, ...]}`` 调用记录，
        用来独立断言「探测确实打到了自建仓库」（不依赖 spy 的单一证据）。
    """
    seen: dict[str, list[str]] = {"snapshots": [], "ls": []}

    async def _run_json(argv, *, env, timeout_seconds, max_lines=200_000):  # noqa: ANN001, ANN202
        verb = "snapshots" if "snapshots" in argv else "ls"
        repo_url = env["RESTIC_REPOSITORY"]
        seen[verb].append(repo_url)
        # default 仓库回放空清单：一旦漏传 repo_id，双重锁就会拿到 [] 并误报 403
        lines = ([_snapshot_line()] if verb == "snapshots" else _ls_lines()) if repo_url == OWN_URL else []
        return ProbeResult(exit_code=0, lines=lines, truncated=False)

    ns.app.state.restic.run_json = _run_json
    return seen


def _spy_snapshot_roots(monkeypatch) -> list[tuple[str, str]]:
    """spy ``CompareService.snapshot_roots``，记录 ``(snapshot_id, repo_id)`` 实参。"""
    calls: list[tuple[str, str]] = []
    original = CompareService.snapshot_roots

    async def _snapshot_roots(self, snapshot_id: str, repo_id: str = DEFAULT_REPO_ID) -> list[str]:
        calls.append((snapshot_id, repo_id))
        return await original(self, snapshot_id, repo_id=repo_id)

    monkeypatch.setattr(CompareService, "snapshot_roots", _snapshot_roots)
    return calls


def _patch_submit(ns) -> list[dict]:
    """捕获 ``runner.submit`` 的 kwargs（断言任务归属仓库）。"""
    calls: list[dict] = []
    original = ns.app.state.job_runner.submit

    async def _submit(job_type, **kwargs):  # noqa: ANN001, ANN202
        calls.append({"job_type": job_type, **kwargs})
        return await original(job_type, **kwargs)

    ns.app.state.job_runner.submit = _submit
    return calls


def _patch_spawn(ns) -> None:
    """阻断真实 restic 子进程（避免测试依赖二进制是否存在）。"""

    async def _spawn(argv, log_path, *, env=None):  # noqa: ANN001, ANN202
        del argv, log_path, env
        raise OSError("spawn blocked in test")

    ns.app.state.restic.spawn = _spawn


async def _setup(ns, monkeypatch) -> tuple[dict[str, list[str]], list[tuple[str, str]]]:
    """登录 + 建自建仓库 + 安装仓库感知替身与 spy。"""
    await finish_bootstrap(ns)
    await ns.app.state.repos_repo.update(DEFAULT_REPO_ID, url=DEFAULT_URL)
    await ns.app.state.repos_repo.create(OWN_REPO, "自建仓库", url=OWN_URL)
    seen = _install_repo_aware_restic(ns)
    roots_calls = _spy_snapshot_roots(monkeypatch)
    _patch_spawn(ns)
    return seen, roots_calls


# ---------------------------------------------------------------- 反证夹具

async def test_default_repo_has_no_snapshot_reproduces_reported_403(app_client, monkeypatch):
    """负控：default 仓库没有该快照 → 403 且 snapshot_paths 为空（用户实拍响应形状）。

    这条用例证明替身确实构造出了「自建仓库有、default 没有」的分叉：若替身让
    default 也返回快照，下面的多仓库用例即使漏传 repo_id 也会假绿。
    """
    ns = app_client
    await _setup(ns, monkeypatch)

    resp = await ns.client.post(
        "/api/restore/preview",
        json={"snapshot_id": SNAPSHOT_ID, "target": ROOT},
        headers=ORIGIN,  # 无 X-Repo-Id → default
    )
    assert resp.status_code == 403, resp.text
    body = resp.json()
    assert body["code"] == "RESTORE_FORBIDDEN"
    assert body["data"] == {"target": ROOT, "snapshot_paths": []}


# ---------------------------------------------------------------- 多仓库 E20 / E19

async def test_e20_preview_reads_snapshot_paths_from_current_repo(app_client, monkeypatch, fake_disk):
    """自建仓库快照 + default 无快照：预览 200，双重锁按 repo_id=X 读 paths。"""
    ns = app_client
    seen, roots_calls = await _setup(ns, monkeypatch)

    resp = await ns.client.post(
        "/api/restore/preview",
        json={"snapshot_id": SNAPSHOT_ID, "target": ROOT},
        headers=OWN_HEADERS,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["overwrite_count"] == 1
    item = body["items"][0]
    assert item["path"] == f"{ROOT}/snapshot.tar"
    assert item["display_path"] == f"{DISPLAY_ROOT}/snapshot.tar"  # S1/A2：容器前缀不出展示位

    # ① 双重锁的 snapshot_roots 收到自建仓库 id（漏传时会是 default → 403）
    assert roots_calls == [(SNAPSHOT_ID, OWN_REPO)]
    # ② 独立证据：snapshots 与 ls 探测真的打到了自建仓库地址
    assert seen["snapshots"] == [OWN_URL]
    assert seen["ls"] == [OWN_URL]


async def test_e19_inplace_reads_snapshot_paths_from_current_repo(app_client, monkeypatch, fake_disk):
    """自建仓库快照 + default 无快照：原位恢复 202，锁与任务归属均为 repo_id=X。"""
    ns = app_client
    seen, roots_calls = await _setup(ns, monkeypatch)
    submits = _patch_submit(ns)

    resp = await ns.client.post(
        "/api/restore",
        json={"snapshot_id": SNAPSHOT_ID, "target": ROOT, "overwrite_mode": "always"},
        headers=OWN_HEADERS,
    )
    assert resp.status_code == 202, resp.text
    assert resp.json()["restore_target"] == ROOT

    assert roots_calls == [(SNAPSHOT_ID, OWN_REPO)]
    assert seen["snapshots"] == [OWN_URL]
    assert seen["ls"] == [OWN_URL]  # 执行前的覆盖计数走 compare.diff，同源同仓库
    assert len(submits) == 1
    assert submits[0]["repo_id"] == OWN_REPO

    rows, total = await ns.app.state.audit.query(action="restore.inplace")
    assert total == 1
    detail = json.loads(rows[0].detail or "{}")
    assert detail["target"] == ROOT
    assert detail["overwrite_count"] == 1  # 自建仓库的 ls 结果，不是 default 的空清单


async def test_scan_resolves_roots_with_repo_id_when_not_preloaded(app_client, monkeypatch, fake_disk):
    """``scan(roots=None)`` 的内部快照根查询同样按 repo_id 解析（同类漏传隐患）。"""
    ns = app_client
    seen, roots_calls = await _setup(ns, monkeypatch)

    items = [item async for item in ns.app.state.compare_service.diff(SNAPSHOT_ID, ROOT, repo_id=OWN_REPO)]
    assert [item.path for item in items] == [f"{ROOT}/snapshot.tar"]
    assert roots_calls == [(SNAPSHOT_ID, OWN_REPO)]
    assert seen["snapshots"] == [OWN_URL]


async def test_inplace_subdirectory_of_snapshot_path_passes_double_lock(app_client, monkeypatch, fake_disk):
    """目标为快照 paths 的**子目录**时也应过双重锁（交集收紧语义未被误伤）。"""
    ns = app_client
    seen, roots_calls = await _setup(ns, monkeypatch)
    subdir = f"{ROOT}/nginx"

    resp = await ns.client.post(
        "/api/restore/preview",
        json={"snapshot_id": SNAPSHOT_ID, "target": subdir},
        headers=OWN_HEADERS,
    )
    assert resp.status_code == 200, resp.text
    assert roots_calls == [(SNAPSHOT_ID, OWN_REPO)]
    assert seen["snapshots"] == [OWN_URL]
