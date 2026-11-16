"""跨文件共用的测试助手（第 14 条：测试助手成族重复收口，2026-11-16）。

**为什么是普通函数而不是 pytest fixture**：这些助手的调用点大多在普通函数体里
（如 ``_new_app(tmp_path)`` / ``_setup_repo(ns)`` / ``_create_task(ns)``），拿不到
fixture 注入；改成 fixture 会把整条调用链都逼成测试函数参数，改动面远大于收益。
因此照前端 ``src/test-utils/mount.ts`` 的先例——**单一实现 + 各文件保留 1 行薄适配**。

分流口径（与 ``web版/AGENTS.md`` 编码约定一致）：依赖运行时库、被多文件共享的
测试基建放这里；只在本文件用的替身/常量仍留在原文件（避免为「可能复用」而抽象）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app.constants import (
    SITE_PACK_MAX_BYTES,
    SITE_PACK_STAGE_TTL_SECONDS,
    SITE_PLAN_TTL_SECONDS,
    SITE_RESTORE_KEEP_COUNT,
)
from app.services.restic import ProbeResult
from app.settings import Settings

# ---------------------------------------------------------------- ① site-restore Settings


def make_site_settings(
    tmp_path: Path,
    *,
    rclone_config: Path | None = None,
    passfile_root: Path | None = None,
    keep_count: int = SITE_RESTORE_KEEP_COUNT,
) -> Settings:
    """site-restore 单测共用的隔离 Settings。

    ``data_dir`` / ``passfile_root`` 落到 ``tmp_path``，避免测试碰到容器默认 ``/data``。
    可调阈值参数化，默认值直接取 ``constants``（不裸写 1800/900/64MiB/3）。
    """
    return Settings(
        data_dir=str(tmp_path / "data"),
        passfile_root=str(passfile_root or (tmp_path / "repos")),
        rclone_config=str(rclone_config) if rclone_config else None,
        site_pack_stage_ttl_seconds=SITE_PACK_STAGE_TTL_SECONDS,
        site_plan_ttl_seconds=SITE_PLAN_TTL_SECONDS,
        site_pack_max_bytes=SITE_PACK_MAX_BYTES,
        site_restore_keep_count=keep_count,
    )


def seed_default_passfile(root: Path, secret: str) -> None:
    """E5 布局预置 default 口令文件（crash_regressions 那族用）。"""
    default_dir = root / "default"
    default_dir.mkdir(parents=True, exist_ok=True)
    (default_dir / "password").write_text(secret, encoding="utf-8")


# ---------------------------------------------------------------- ② passfile 路径


def passfile_path(ns: Any, repo_id: str = "default") -> Path:
    """测试容器内的仓库口令文件路径——经 Settings 派生，不硬编码 E5 布局。"""
    return ns.app.state.settings.passfile_path(repo_id)


# ---------------------------------------------------------------- ③ restic run_json 替身


def patch_run_json(
    ns: Any,
    *,
    lines: list[str],
    exit_code: int = 0,
    argv_log: list[list[str]] | None = None,
) -> None:
    """让 ``run_json`` 返回预录 ProbeResult；``argv_log`` 可选记录每次 argv。

    这是 forget/prune/snapshot/tag/task-card 那一族的共用内核。
    """
    if argv_log is None:
        argv_log = []

    async def _run_json(argv: list[str], *, env, timeout_seconds, max_lines=200_000):  # noqa: ANN001, ANN202
        argv_log.append(list(argv))
        return ProbeResult(exit_code=exit_code, lines=list(lines), truncated=False)

    ns.app.state.restic.run_json = _run_json


def patch_restore_run_json(
    ns: Any,
    *,
    snapshot_paths: list[str],
    names: list[str],
    snapshot_id: str,
    root: str,
    hostname: str = "nas",
    mtime: str = "2026-01-03T12:00:00Z",
    size: int = 512,
) -> None:
    """原位/host 恢复那一族：按 verb 回放 ``snapshots`` / ``ls`` 输出。

    ``snapshot_id`` / ``root`` / ``hostname`` 三处差异参数化——两族分别用
    （64 字符 id、``/sources/etc``、``nas``）与（``"b" * 64``、``/srv/data``、``host-01``）。
    """

    def _snapshot_line() -> str:
        return json.dumps(
            [
                {
                    "id": snapshot_id,
                    "short_id": snapshot_id[:8],
                    "time": "2026-01-03T12:00:00.000000000Z",
                    "tree": "0" * 64,
                    "paths": snapshot_paths,
                    "hostname": hostname,
                    "tags": ["task-1"],
                }
            ]
        )

    def _ls_lines() -> list[str]:
        return [
            json.dumps(
                {
                    "name": name,
                    "type": "file",
                    "path": f"{root}/{name}",
                    "size": size + index,
                    "mtime": mtime,
                    "struct_type": "node",
                }
            )
            for index, name in enumerate(names)
        ]

    async def _run_json(argv: list[str], *, env, timeout_seconds, max_lines=200_000):  # noqa: ANN001, ANN202
        verb = "snapshots" if "snapshots" in argv else "ls"
        lines = [_snapshot_line()] if verb == "snapshots" else _ls_lines()
        return ProbeResult(exit_code=0, lines=lines, truncated=False)

    ns.app.state.restic.run_json = _run_json


# ---------------------------------------------------------------- ④ restic spawn 桩


class FakeProc:
    """ResticCmd.spawn 契约的最小桩：空行流 + 可配退出码 + 预建日志文件。

    日志生命周期已收进 ``ResticCmd.consume()``，路由不再 mkstemp 预建文件，
    故桩必须自己建——否则「留存文件存在」类断言会因为桩偷懒而失真。
    """

    def __init__(self, log_path: Path, exit_code: int = 0) -> None:
        self._exit_code = exit_code
        self.log_path = log_path
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.touch(exist_ok=True)

    async def lines(self):  # noqa: ANN202
        return
        yield  # pragma: no cover

    async def wait(self) -> int:
        return self._exit_code

    def terminate(self) -> None:  # pragma: no cover
        pass

    def kill(self) -> None:  # pragma: no cover
        pass


async def fake_spawn(argv, log_path, *, env=None):  # noqa: ANN001, ANN202
    """默认 spawn 替身：恒成功，返回 :class:``FakeProc``。"""
    return FakeProc(Path(log_path), 0)


def install_fake_spawn(ns: Any, spawn=None) -> None:
    """把 spawn 替身装到 app.state.restic 上。"""
    ns.app.state.restic.spawn = spawn or fake_spawn  # type: ignore[assignment]


# ---------------------------------------------------------------- ⑤ 任务创建


async def create_backup_task(ns: Any, **overrides) -> dict:
    """经 API 创建任务并返回响应体（缺省最小合法负载）。

    调用方从 ``conftest`` 注入 ``ORIGIN``——这里不 import conftest 以免反向依赖。
    """
    from conftest import ORIGIN

    payload: dict[str, Any] = {"name": "每日全量", "sources": ["/etc"]}
    payload.update(overrides)
    resp = await ns.client.post("/api/repos/default/backup-tasks", json=payload, headers=ORIGIN)
    assert resp.status_code == 201, resp.text
    return resp.json()


# ---------------------------------------------------------------- ⑥ JobRunner 前置装配


async def make_job_runner_env(tmp_path: Path, *, db_name: str = "jobs.db", **settings_kwargs):
    """JobRunner 单测的统一前置：连接隔离 Database + 建好 jobs 目录的 Settings。

    返回 ``(db, settings)``；runner 本身的构造参数（restic / task_loader / repos_repo /
    on_finish …）各用例差异较大，留在原文件，不为「可能复用」而过度参数化（§3.2 ④）。
    """
    from app.db.database import Database

    db = Database(tmp_path / db_name)
    await db.connect()
    settings = Settings(data_dir=str(tmp_path), **settings_kwargs)
    settings.jobs_dir.mkdir(parents=True, exist_ok=True)
    return db, settings
