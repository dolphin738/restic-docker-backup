"""§10 真机验收暴露的 4 条崩溃/并发回归 —— **红用例**（先红后绿，2026-11-11）。

来源：``web版/.e2e/site-e2e-20261111T005001Z/report.md``（§10 十一歩真机验收）与
``step10-crash-convergence-evidence.md``（步 10 的字节级取证）。这 4 条缺陷之所以
在全量单测全绿时仍然存在，根因就是验收报告 §8 的纪律——**单测用 DB 替身，替身里
没有真事务、没有真加密、没有真 nonce**。故本文件的每一条用例都强制走 **真 Database**
（``Database(tmp_path/...).connect()``，跑完真实迁移）与真实 ``CryptoProvider``，
不使用任何 ``_DB`` 替身。

四条用例（与验收报告缺陷编号一一对应）：

| 用例 | 缺陷 | 一句话 |
|---|---|---|
| ``test_r1_*`` | D1 | apply 的 DB 事务窗口内，任何带 cookie 的请求都 500（会话滑动续期写撞 write 守卫） |
| ``test_r2_*`` | D2 | 崩溃收敛直接比 ``config.value`` 字节，密文/明文混比 → 「已按目标写完」被误判需人工处置 |
| ``test_r3_*`` | D3 | manual 判定不落盘（``PHASE_MANUAL`` 无人写入）→ 恢复点永远 pending、每次启动重复判定 |
| ``test_r4_*`` | D4 | 崩溃后 converge 结论落不到 run（按 restore_point_id 匹配，该列崩溃时为空）→ 兜底文案与事实相反 |

第二轮追加两条（D8「apply 绕过预加密」及其守形）：

| 用例 | 缺陷 | 一句话 | 当前 |
|---|---|---|---|
| ``test_r5_*`` | D8 | apply 把**明文**凭据直接写进 ``config``（预加密调用点随 W11 丢失） | **红** |
| ``test_r6_*`` | D8 守形 | 崩溃重放（收敛）不得二次加密/重写 config，恢复点数量不增 | 绿（守形） |

运行::

    wsl.exe -e bash -lc 'cd "/mnt/d/agent/AI Coding/restic-docker-backup/web版/backend" \\
      && .venv-linux/bin/python -m pytest tests/test_site_restore_crash_regressions.py -q'

修复取向后，本文件应全绿；**任何一条为了变绿而放宽断言都等于把缺陷重新藏回替身里**。
"""

from __future__ import annotations

import asyncio
import copy
import json
from types import SimpleNamespace

import httpx
import pytest
from conftest import ORIGIN, finish_bootstrap

from app.db.database import Database
from app.db.repositories.config_repo import ConfigRepo
from app.db.repositories.restore_repo import RestoreRepo, WriteSet
from app.services import restore_fs, site_restore_apply
from app.services.crypto import CryptoProvider, EncryptionState, is_sensitive
from app.settings import Settings

PACK_PASSWORD = "PackPass!2026-x"        # v3 包口令（>=10 位）
REPO_SECRET = "repo-password"            # 与 tests/conftest.py::api_env 写入的口令文件一致


@pytest.fixture(autouse=True)
def _no_global_passfile_override(monkeypatch):
    """``RESTIC_PASSWORD_FILE`` 是运维逃生舱，会让 ``passfile_path()`` 指向共享文件。

    本文件的用例要按 E5 per-repo 布局定位口令文件，故逐例清掉该环境变量。
    """
    monkeypatch.delenv("RESTIC_PASSWORD_FILE", raising=False)
    yield


def _settings(tmp_path) -> Settings:
    """隔离的 Settings：data_dir（恢复点落点）+ passfile_root（E5 布局口令文件）。"""
    root = tmp_path / "repos"
    (root / "default").mkdir(parents=True, exist_ok=True)
    (root / "default" / "password").write_text(REPO_SECRET, encoding="utf-8")
    return Settings(data_dir=str(tmp_path / "data"), passfile_root=str(root))


async def _new_db(tmp_path) -> Database:
    """真库（跑完全部迁移；``repos.default`` 由迁移 0002 种下）。"""
    db = Database(tmp_path / "restore.db")
    await db.connect()
    return db


async def _wait_run(client: httpx.AsyncClient, run_id: str, *, timeout: float = 30.0) -> str:
    """等 run 到终态（**存活探针**，不是断言点）。

    容错是刻意写在这里的，理由有两条：

    1. ``GET /runs/{id}`` 本身正是 D1 的受害者——事务窗口内它同样 500，把它当硬失败
       会让「顺带验证 apply 未被拖坏」这一步先炸，掩盖真正的断言点（R1 断言的是
       那条显式请求，不是这个轮询）。
    2. ``make_app`` 的 ASGITransport 默认 ``raise_app_exceptions=True``：应用里的未处理
       异常会以 **Python 异常**的形式抛出，而不是变成 500 响应。轮询遇到它应当重试，
       而不是把「并发缺陷」伪装成「等待超时」。

    超时信息里会带上最后一次异常，避免把真实故障隐藏成一句「未到终态」。
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    last: str | None = None
    last_problem: str | None = None
    while loop.time() < deadline:
        try:
            resp = await client.get(f"/api/site-backup/runs/{run_id}")
        except Exception as exc:  # noqa: BLE001 - 见 docstring 的 ①②
            last_problem = f"{type(exc).__name__}: {exc}"
            await asyncio.sleep(0.05)
            continue
        if resp.status_code == 200:
            last = resp.json()["status"]
            if last in ("success", "failed", "interrupted"):
                return last
        else:
            last_problem = f"HTTP {resp.status_code}: {resp.text[:120]}"
        await asyncio.sleep(0.05)
    raise AssertionError(
        f"run {run_id} {timeout}s 内未到终态（最后观测={last}，最后一次异常={last_problem}）"
    )


# ---------------------------------------------------------------- R1（D1）


async def test_r1_auth_request_inside_apply_transaction_must_not_500(make_app, monkeypatch):
    """R1 · D1：apply 的 DB 事务窗口内，带 cookie 的普通请求不得 500。

    复现要点（已在真机取证）：
        apply 在 ``async with db.transaction()`` 里调 ``RestoreRepo.replace_unit``；
        同一事件循环上任何**鉴权请求**都会走 ``require_session`` → ``sessions.get_valid``
        → 会话滑动续期 ``db.write()``，而 ``Database.write()`` 在 ``_in_transaction``
        时直接抛 ``RuntimeError``（防事务腰斩），于是请求变成 500 / 连接被重置。

    本用例把事务「撑开」——monkeypatch ``replace_unit`` 在事务内 sleep 0.3s（事务已
    BEGIN IMMEDIATE），并在其中发 ``GET /api/auth/me``。

    修复后期望：
        ``GET /api/auth/me`` 返回 200（或 401），**不出现 500 / 连接错误**；
        apply 本身不受影响（run 仍能到终态）。
    """
    ns = await make_app()
    client = ns.client
    await finish_bootstrap(ns)

    exported = await client.post(
        "/api/site-backup/export",
        json={"password": PACK_PASSWORD, "units": ["default"], "include_rclone": False},
        headers=ORIGIN,
    )
    assert exported.status_code == 200, exported.text
    staged = await client.post(
        "/api/site-backup/packs", json={"pack": exported.json()}, headers=ORIGIN
    )
    assert staged.status_code == 200, staged.text
    planned = await client.post(
        "/api/site-backup/plan",
        json={"pack_id": staged.json()["pack_id"], "password": PACK_PASSWORD, "units": None},
        headers=ORIGIN,
    )
    assert planned.status_code == 200, planned.text
    plan = planned.json()

    entered_tx = asyncio.Event()
    original_replace_unit = RestoreRepo.replace_unit

    async def slow_replace_unit(self, tx, write_set, state):
        """在事务内部停 0.3s：此刻 ``db._in_transaction is True``。"""
        entered_tx.set()
        await asyncio.sleep(0.3)
        return await original_replace_unit(self, tx, write_set, state)

    monkeypatch.setattr(RestoreRepo, "replace_unit", slow_replace_unit)

    applied = await client.post(
        "/api/site-backup/apply",
        json={
            "plan_fingerprint": plan["plan_fingerprint"],
            "confirm_short": plan["confirm_short"],
            "ack_snapshots": True,
        },
        headers=ORIGIN,
    )
    assert applied.status_code == 200, applied.text
    run_id = applied.json()["run_id"]

    await asyncio.wait_for(entered_tx.wait(), timeout=10)

    # 独立 transport：raise_app_exceptions=False 才能把「未处理异常」如实收成 500 响应体，
    # 而不是让 httpx 直接抛出来（抛出来会把断言变成对异常类型的猜测）。
    transport = httpx.ASGITransport(
        app=ns.app, client=("10.0.0.1", 12345), raise_app_exceptions=False
    )
    probe = httpx.AsyncClient(transport=transport, base_url="http://testserver")
    probe.cookies.update(client.cookies)   # 复用已登录会话（本用例验的正是带 cookie 的路径）
    try:
        me = await probe.get("/api/auth/me")
    finally:
        await probe.aclose()

    assert me.status_code != 500, (
        "apply 的 DB 事务窗口内，带会话的 GET /api/auth/me 返回 500 —— 会话滑动续期写撞上 "
        "Database.write() 的『事务进行中禁止写』守卫。用户表现：恢复进行中刷新页面即报错，"
        "任何一种并发写请求（改配置 / 取消任务）同样 500。"
        f" 响应体={me.text[:300]}"
    )
    assert me.status_code in (200, 401), f"非预期状态码 {me.status_code}：{me.text[:300]}"

    status = await _wait_run(client, run_id)
    assert status in ("success", "failed"), f"并发请求把 apply 拖坏了：run 终态={status}"


# ---------------------------------------------------------------- R2（D2）


async def test_r2_convergence_compares_semantics_not_ciphertext_bytes(tmp_path):
    """R2 · D2：崩溃收敛必须按「解密后语义」判定，而不是比 ``config.value`` 字节。

    复现要点（真机取证见 ``step10-crash-convergence-evidence.md``）：
        恢复点 ``db.json`` 里 ``tables`` 是 DB 旧行（**密文**）、``target`` 是包内目标行
        （**明文**，data 块解出来就是明文）；apply 写完后再读现场是**换了 nonce 的新密文**。
        旧实现三份直接比字符串 → 「== target」与「== tables」两个分支永不成立，
        恒落第三条「需人工处置」。真机实测：解密当前密文后 5/5 键与 target 明文完全相等，
        却仍被判 manual。

    为什么从**外层**入口（``converge_on_startup_async``）断言：
        评价对象是「崩溃收敛的判定对不对」这件用户可见的事，而不是某个私有 helper 的签名；
        收敛必须自己接到生产装配里的解码组件（``app.state.config_repo``），这条接线失败
        也该在这里变红。

    修复后期望：
        现场与 target **语义相等** → verdict = ``CONV_COMMITTED``（且 phase 落 committed）；
        真正改了值（语义不同）→ verdict = ``CONV_MANUAL``（防止修成恒 True 的假绿）。
    """
    settings = _settings(tmp_path)
    db = await _new_db(tmp_path)
    try:
        provider = CryptoProvider(settings)
        encryption = EncryptionState(provider.for_repo("default"))
        encryption.enabled = True          # 生产默认：凭据加密开启
        config_repo = ConfigRepo(db, encryption=encryption, provider=provider)
        repo = RestoreRepo(db)
        app = SimpleNamespace(
            state=SimpleNamespace(settings=settings, db=db, config_repo=config_repo)
        )

        key = "cred.default.aws_secret_access_key"
        plaintext = "AKIA-E2E-SEMANTIC-VALUE"
        await config_repo.set(key, plaintext)
        await db.write(
            "UPDATE repos SET name = ?, url = ? WHERE id = 'default'",
            ("操作前", "/repo/default"),
        )
        write_set = WriteSet(repo_ids=("default",), config_keys=(key,))

        # 包内 target 行：config 值为明文（apply 的真实形态：data 块解出来就是明文）
        tables = await repo.snapshot_write_set(write_set)
        target = {"repos": [], "backup_tasks": [], "config": [], "admin_account": []}
        for table in target:
            target[table] = copy.deepcopy(tables.get(table) or [])
        target["repos"] = [dict(row, name="恢复后") for row in tables["repos"]]
        target["config"] = [dict(row, value=plaintext) for row in tables["config"]]
        assert target["config"][0]["value"] == plaintext

        point_id = restore_fs.create_restore_point(
            settings,
            kind="restore",
            unit_names=["生产主仓"],
            plan_fingerprint="fp-r2",
            manifest_short="abcdef123456",
            write_set=json.loads(write_set.as_json()),
            tables=tables,
            target=target,
            files={},
        )
        # 模拟「DB 已按 target 写完」：同一明文再写一次 → 存储形态换了 nonce（语义不变）
        await db.write("UPDATE repos SET name = ? WHERE id = 'default'", ("恢复后",))
        await config_repo.set(key, plaintext)
        current_value = (
            await db.fetch_one("SELECT value FROM config WHERE key = ?", (key,))
        )["value"]
        assert current_value != plaintext, (
            "前置不成立：凭据加密未生效（库里仍是明文），本用例测不到「字节比 vs 语义比」"
        )
        assert provider.for_repo("default").decrypt(current_value) == plaintext, (
            "前置不成立：现场密文解密后应等于 target 明文"
        )

        results = await site_restore_apply.converge_on_startup_async(app)
        verdict = {row.point_id: row.verdict for row in results}[point_id]
        assert verdict == site_restore_apply.CONV_COMMITTED, (
            "现场与 target「解密后语义相等」却被判需人工处置（manual）："
            "崩溃收敛仍在比 config.value 字节，而加密凭据每次写入换 GCM nonce、"
            "target 侧还是明文 → committed 分支永不成立。"
            f"实际 verdict={verdict}，detail={results[0].detail!r}"
        )

        # 反向：真正改了语义 → 必须 manual（防止修成恒 True 的假绿）
        point_b = restore_fs.create_restore_point(
            settings,
            kind="restore",
            unit_names=["生产主仓"],
            plan_fingerprint="fp-r2b",
            manifest_short="abcdef123456",
            write_set=json.loads(write_set.as_json()),
            tables=tables,
            target=target,
            files={},
        )
        await config_repo.set(key, "DIFFERENT-SEMANTIC-VALUE")
        results_b = await site_restore_apply.converge_on_startup_async(app)
        verdict_b = {row.point_id: row.verdict for row in results_b}.get(point_b)
        assert verdict_b == site_restore_apply.CONV_MANUAL, (
            f"凭据值语义真的变了，却被判 {verdict_b}（应为 manual）——比对被修成恒 True 了"
        )
    finally:
        await db.close()


# ---------------------------------------------------------------- R3（D3）


async def test_r3_manual_verdict_must_be_persisted_and_idempotent(tmp_path):
    """R3 · D3：判为「需人工处置」时必须把该状态**写到恢复点上**，且重复收敛无副作用。

    复现要点（真机取证）：
        ``restore_fs.PHASE_MANUAL`` 常量存在但全仓无人写入；``_decide_convergence`` 的
        manual 分支只 ``return``，不 ``mark_restore_point``。于是恢复点永远停在
        ``phase=pending`` → 列表恒显示「不可回滚」、每次启动都把它当「未收敛点」重判一次，
        运维也无从区分「已判定待处置」和「从未收敛」。

    修复后期望：
        verdict 仍为 ``CONV_MANUAL``（判定本身不变），但 ``state.json.phase`` 变成
        ``restore_fs.PHASE_MANUAL``；再跑一次收敛：verdict 不变、phase 不变、DB 不被改、
        恢复点不新增（幂等）。
    """
    settings = _settings(tmp_path)
    db = await _new_db(tmp_path)
    try:
        repo = RestoreRepo(db)
        app = SimpleNamespace(state=SimpleNamespace(settings=settings, db=db))

        await db.write(
            "UPDATE repos SET name = ?, url = ? WHERE id = 'default'",
            ("操作前", "/repo/default"),
        )
        write_set = WriteSet(repo_ids=("default",))
        tables = await repo.snapshot_write_set(write_set)          # apply 之前的旧行
        target = {"repos": [], "backup_tasks": [], "config": [], "admin_account": []}
        for table in target:
            target[table] = copy.deepcopy(tables.get(table) or [])
        target["repos"] = [dict(row, name="恢复后") for row in tables["repos"]]

        point_id = restore_fs.create_restore_point(
            settings,
            kind="restore",
            unit_names=["生产主仓"],
            plan_fingerprint="fp-r3",
            manifest_short="abcdef123456",
            write_set=json.loads(write_set.as_json()),
            tables=tables,
            target=target,
            files={},
        )
        # 现场与两份快照都不等 → 判定必然 manual
        await db.write("UPDATE repos SET name = ? WHERE id = 'default'", ("第三方改动",))

        first = await site_restore_apply.converge_on_startup_async(app)
        assert {row.point_id: row.verdict for row in first}[point_id] == site_restore_apply.CONV_MANUAL

        state = restore_fs.read_restore_point(settings, point_id)["state"]
        assert state["phase"] == restore_fs.PHASE_MANUAL, (
            f"manual 判定没有落盘：state.json.phase 仍是 {state['phase']!r}，"
            "应为 restore_fs.PHASE_MANUAL —— 否则恢复点永远 pending、每次启动重复判定、"
            "UI 也永远显示「不可回滚」"
        )

        second = await site_restore_apply.converge_on_startup_async(app)
        second_verdicts = {row.point_id: row.verdict for row in second}
        # 「幂等」= 不重复产生副作用，而不是要求必须重扫：把 manual 当终态、下次启动不再
        # 重判（返回里没有这条）与本条重判后仍为 manual，两者都算幂等。
        if point_id in second_verdicts:
            assert second_verdicts[point_id] == site_restore_apply.CONV_MANUAL, (
                "重复收敛给出了不同 verdict（应恒为 manual）"
            )
        state_again = restore_fs.read_restore_point(settings, point_id)["state"]
        assert state_again["phase"] == restore_fs.PHASE_MANUAL
        assert len(restore_fs.list_restore_points(settings)) == 1, "收敛不应产生新的恢复点"
        repo_row = await db.fetch_one("SELECT name FROM repos WHERE id = 'default'")
        assert repo_row["name"] == "第三方改动", "manual 判定禁止自动执行任何写（现场不得被改）"
    finally:
        await db.close()


# ---------------------------------------------------------------- R4（D4）


async def test_r4_crash_verdict_must_reach_run_and_error_text_must_be_truthful(tmp_path):
    """R4 · D4：崩溃收敛的结论必须落到**那条 run** 上，文案不得与事实相反。

    复现要点（真机取证）：
        崩溃发生在「恢复点已落盘、apply 尚未写 run 终态」时，run 行的
        ``restore_point_id`` 还是 NULL（该列只在 apply 终态 ``update_run_report`` 里写）。
        ``finish_run_for_point`` 按 ``restore_point_id`` 匹配 → 找不到 → converge 的判定
        丢失；随后兜底 ``interrupt_stale_runs`` 把它改成 ``interrupted`` 并写上
        「作业未留下恢复点（未执行任何写）」——**而恢复点就在盘上、且可能已经写入**。

    修复后期望：
        run 终态与收敛结论一致（本场景 DB 已等于 target → committed → ``success``），
        且 ``error`` 文案不含「未留下恢复点」（可含「已按恢复点判定为已提交」这类真话）。
    """
    settings = _settings(tmp_path)
    db = await _new_db(tmp_path)
    try:
        repo = RestoreRepo(db)
        app = SimpleNamespace(state=SimpleNamespace(settings=settings, db=db))

        await db.write(
            "UPDATE repos SET name = ?, url = ? WHERE id = 'default'",
            ("操作前", "/repo/default"),
        )
        write_set = WriteSet(repo_ids=("default",))   # 不含加密 config：把 D2 隔离在外
        tables = await repo.snapshot_write_set(write_set)
        target = {"repos": [], "backup_tasks": [], "config": [], "admin_account": []}
        for table in target:
            target[table] = copy.deepcopy(tables.get(table) or [])
        target["repos"] = [dict(row, name="恢复后") for row in tables["repos"]]

        # 崩溃前的形态：run 已建（restore_point_id 仍为 NULL）+ 恢复点 pending
        run_id = await repo.create_run(
            kind="restore", plan_fingerprint="fp-r4", write_set=write_set
        )
        await repo.update_run_report(
            run_id, json.dumps({"run_id": run_id, "status": "running"}, ensure_ascii=False),
            status="running",
        )
        point_id = restore_fs.create_restore_point(
            settings,
            kind="restore",
            unit_names=["生产主仓"],
            plan_fingerprint="fp-r4",
            manifest_short="abcdef123456",
            write_set=json.loads(write_set.as_json()),
            tables=tables,
            target=target,
            files={},
        )
        # 模拟「事务已提交、只差 mark committed / run 终态」：现场 == target
        async with db.transaction() as tx:
            await repo.replace_unit(
                tx,
                write_set,
                {
                    "repos": target["repos"],
                    "backup_tasks": target["backup_tasks"],
                    "config": [],
                    "admin_account": None,
                    "rclone_credential_forms": [],
                },
            )

        results = await site_restore_apply.converge_on_startup_async(app)
        verdict = {row.point_id: row.verdict for row in results}[point_id]
        assert verdict == site_restore_apply.CONV_COMMITTED, (
            f"前置不成立：现场已等于 target，应判 committed，实际 {verdict}"
        )

        row = await repo.get_run(run_id)
        assert row is not None
        assert row["status"] in ("success", "failed", "interrupted"), (
            f"run 未落终态：{row['status']}"
        )
        # 文案里「留下恢复点」只应出现在「确实没留下」的场景；本场景恢复点在盘上且已判定，
        # 任何「（没|未）留下恢复点」的措辞都是假话（两种措辞都要拦住）。
        assert "留下恢复点" not in (row["error"] or ""), (
            "崩溃后 run 的 error 文案与事实相反：恢复点确实存在（并已被判定 "
            f"{verdict}），却告诉运维「没有/未留下恢复点（未执行任何写）」"
            f"；实际文案={row['error']!r}"
        )
        assert row["status"] == "success", (
            "run 终态与收敛结论（committed）不一致：应落 success，实际 "
            f"{row['status']!r}（error={row['error']!r}）。"
            "本场景的 run 行在崩溃时 restore_point_id 仍为 NULL（该列只在 apply 终态"
            "更新时才写），故「只按 restore_point_id 关联」的修法覆盖不到它——"
            "需要按 plan_fingerprint 关联，或在建恢复点后立刻回写 run 的 restore_point_id。"
        )
    finally:
        await db.close()


# ---------------------------------------------------------------- R5 / R6（D8：预加密）


async def _apply_via_api(client: httpx.AsyncClient, *, units: list[str] | None) -> str:
    """走真实 HTTP 全链路（export → packs → plan → apply），返回 run_id。

    刻意不经服务层直调：D8 的红点就在「路由 → 服务 → 仓储」这条生产接线里，
    绕开路由就不算真机证据（这正是核查 §8 的纪律）。
    """
    exported = await client.post(
        "/api/site-backup/export",
        json={"password": PACK_PASSWORD, "units": units, "include_rclone": False},
        headers=ORIGIN,
    )
    assert exported.status_code == 200, exported.text
    staged = await client.post(
        "/api/site-backup/packs", json={"pack": exported.json()}, headers=ORIGIN
    )
    assert staged.status_code == 200, staged.text
    planned = await client.post(
        "/api/site-backup/plan",
        json={"pack_id": staged.json()["pack_id"], "password": PACK_PASSWORD, "units": None},
        headers=ORIGIN,
    )
    assert planned.status_code == 200, planned.text
    plan = planned.json()
    applied = await client.post(
        "/api/site-backup/apply",
        json={
            "plan_fingerprint": plan["plan_fingerprint"],
            "confirm_short": plan["confirm_short"],
            "ack_snapshots": True,
        },
        headers=ORIGIN,
    )
    assert applied.status_code == 200, applied.text
    return applied.json()["run_id"]


async def _raw_config(db: Database, key: str) -> str | None:
    """读 config 行的**存储形态**（不解密；绕过 ConfigRepo 的透明解密层）。"""
    row = await db.fetch_one("SELECT value FROM config WHERE key = ?", (key,))
    return None if row is None else row["value"]


async def test_r5_apply_must_pre_encrypt_sensitive_config_before_storage(make_app):
    """R5 · D8：apply 写库前必须把敏感 config 预加密；明文凭据不得落盘。

    红点（修复前必然红的两行断言，按出现顺序）：
        1. ``assert str(row["value"]).startswith("enc:")`` —— 写库形态断言；
           D8 现状：apply 把包内**明文**原样 ``INSERT``，这一行直接失败。
        2. 上一条通过后，``assert await config_repo.get_value(key) == PLAINTEXT``
           —— 用官方解码路径（``ConfigRepo.get`` 透明解密）验证「解出来还是原值」，
           防止「加了前缀但加错/加密错了密钥源」这种假绿。

    根因（team-lead 已核实）：``ConfigRepo.encode_for_storage`` 的唯一调用点是被 W11
    删掉的 ``site_backup.py::_encode_config_rows``；破立同批时把「写库前预加密」这一步
    丢了。``RestoreRepo.replace_unit`` 的 docstring 仍要求调用方传存储形态。

    期望：
        1. 库里**所有**敏感键（按 ``crypto.is_sensitive`` 判定，不硬编码 ``cred.`` 前缀）
           的 ``value`` 都是 ``enc:`` 开头的存储形态；
        2. 用 ``ConfigRepo`` 官方读取路径解开后，等于包内该键的明文；
        3. 非敏感键**不搞一刀切**：仍按现有约定保持明文（否则「全表加密」会连带改掉
           明文键的语义，是另一种越界）。

    注：测试环境 ``RESTIC_BINARY`` 是假二进制，apply 的逐单元 verify 必然失败
    （run 终态 = failed），但**写库已在事务里提交**——D8 说的就是「写进去的形态」，
    故断言点落在库内形态，并只要求 run 已到终态（不残留 pending）以保证写入已完成。
    """
    sensitive_key = "cred.default.aws_access_key_id"
    plaintext = "AKIA-R5-SENSITIVE-PLAINTEXT"   # 敏感键的明文（不得原样落盘）
    plain_key = "security.repos_migrated"        # 非敏感标记键（首启迁移落库，明文）

    ns = await make_app()
    client, app = ns.client, ns.app
    await finish_bootstrap(ns)
    db: Database = app.state.db
    config_repo: ConfigRepo = app.state.config_repo

    # 前置：E07 写入路径本来就加密（走 ConfigRepo.set）→ 用它保证包内确实带这条凭据
    resp = await client.put(
        "/api/config", json={"patch": {sensitive_key: plaintext}}, headers=ORIGIN
    )
    assert resp.status_code == 200, resp.text
    before_raw = await _raw_config(db, sensitive_key)
    assert str(before_raw).startswith("enc:"), (
        f"前置不成立：E07 写入本应加密，库里却是 {before_raw!r}"
    )
    assert await _raw_config(db, plain_key) is not None, (
        "前置不成立：非敏感标记键未在首启迁移时落库"
    )

    run_id = await _apply_via_api(client, units=["default"])
    status = await _wait_run(client, run_id)
    assert status in ("success", "failed"), f"apply 未到终态：{status}"

    # 断言 1：所有敏感键的存储形态必须是密文（红点在此）
    rows = await db.fetch_all("SELECT key, value FROM config ORDER BY key")
    sensitive_rows = [row for row in rows if is_sensitive(str(row["key"]))]
    assert sensitive_rows, "前置不成立：库里一条敏感键都没有"
    for row in sensitive_rows:
        assert str(row["value"]).startswith("enc:"), (
            f"apply 写库绕过了预加密：敏感键 {row['key']} 以明文形态落盘"
            f"（value={str(row['value'])[:24]!r}）。D8：replace_unit 要求调用方传存储形态，"
            "而 encode_for_storage 的唯一调用点随 W11 删 site_backup.py 一起丢了。"
        )

    # 断言 2：官方解码路径解出来必须等于包内明文
    assert await config_repo.get_value(sensitive_key) == plaintext, (
        "敏感键解密后与包内明文不一致：加密用错密钥源 / 二次加密 / 写坏了"
    )

    # 断言 3：非敏感键保持明文（不搞一刀切）
    plain_raw = await _raw_config(db, plain_key)
    assert plain_raw is not None and not str(plain_raw).startswith("enc:"), (
        f"非敏感键被一并加密（{plain_key}={plain_raw!r}）：修复越界，明文键应按现有约定保持明文"
    )


async def test_r6_crash_replay_must_not_reencrypt_or_duplicate(tmp_path):
    """R6 · D8 守形：崩溃重放（收敛）不得二次加密 / 重写 config，恢复点数量不得增长。

    为什么要有这条：R5 的修法是在写库前调 ``encode_for_storage``。若把预加密下沉到
    ``replace_unit``（或收敛 / 回滚路径里也顺手 encode 一遍），就会出现**二次加密**
    （``enc:enc:...``）或「每次启动把 config 重写一遍」。这条用例把该形态钉住：

        1. 收敛前后 ``config.value`` 的**原始字节完全一致**（不是「解密后一致」——
           那会把二次加密放过）；
        2. 单层前缀：``value`` 不以 ``enc:enc:`` 开头；
        3. 官方解码路径仍能得到原明文；
        4. 重复收敛（重放）不产生新恢复点、不改现场。

    当前状态：**绿**（守形用例，不是红用例）——修复前收敛本就不碰 config；
    它在 D8 修完之后才真正开始承担防回归作用，故必须保持绿。
    """
    settings = _settings(tmp_path)
    db = await _new_db(tmp_path)
    try:
        provider = CryptoProvider(settings)
        encryption = EncryptionState(provider.for_repo("default"))
        encryption.enabled = True
        config_repo = ConfigRepo(db, encryption=encryption, provider=provider)
        repo = RestoreRepo(db)
        app = SimpleNamespace(
            state=SimpleNamespace(settings=settings, db=db, config_repo=config_repo)
        )

        key = "cred.default.aws_access_key_id"
        plaintext = "AKIA-R6-REPLAY-VALUE"
        await config_repo.set(key, plaintext)
        await db.write(
            "UPDATE repos SET name = ?, url = ? WHERE id = 'default'",
            ("操作前", "/repo/default"),
        )
        write_set = WriteSet(repo_ids=("default",), config_keys=(key,))
        tables = await repo.snapshot_write_set(write_set)
        target = {"repos": [], "backup_tasks": [], "config": [], "admin_account": []}
        for table in target:
            target[table] = copy.deepcopy(tables.get(table) or [])
        target["repos"] = [dict(row, name="恢复后") for row in tables["repos"]]
        target["config"] = [dict(row, value=plaintext) for row in tables["config"]]

        restore_fs.create_restore_point(
            settings,
            kind="restore",
            unit_names=["生产主仓"],
            plan_fingerprint="fp-r6",
            manifest_short="abcdef123456",
            write_set=json.loads(write_set.as_json()),
            tables=tables,
            target=target,
            files={},
        )
        # 模拟「已写完、只差标记」：同一明文再写一次（换 nonce），现场 == target 语义
        await db.write("UPDATE repos SET name = ? WHERE id = 'default'", ("恢复后",))
        await config_repo.set(key, plaintext)

        raw_before = await _raw_config(db, key)
        assert str(raw_before).startswith("enc:"), "前置不成立：库里应是密文形态"
        points_before = len(restore_fs.list_restore_points(settings))

        await site_restore_apply.converge_on_startup_async(app)
        raw_after = await _raw_config(db, key)

        assert raw_after == raw_before, (
            "收敛（崩溃重放）改写了 config 的存储形态："
            f"前 {str(raw_before)[:20]!r} vs 后 {str(raw_after)[:20]!r}。"
            "收敛只允许「判定 + 补标记」，任何重写都可能把密文二次加密"
        )
        assert not str(raw_after).startswith("enc:enc:"), (
            f"出现二次加密（enc: 前缀叠加）：{str(raw_after)[:32]!r}"
        )
        assert await config_repo.get_value(key) == plaintext, "重放后凭据解不出来/解错了"

        await site_restore_apply.converge_on_startup_async(app)
        assert await _raw_config(db, key) == raw_before, "第二次收敛又改了 config（非幂等）"
        assert len(restore_fs.list_restore_points(settings)) == points_before, (
            "收敛不得产生新的恢复点"
        )
        repo_row = await db.fetch_one("SELECT name FROM repos WHERE id = 'default'")
        assert repo_row["name"] == "恢复后", "收敛不得改写 DB 现场（自动写是 manual/committed 的分界）"
    finally:
        await db.close()
