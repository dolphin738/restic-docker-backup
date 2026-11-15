"""AuditRepo.iter_rows 仓储层回归：筛选组合与分批游标（A1 边界内）。

背景（2026-11-15 bug 修复）：iter_rows 的 SQL 模板把分页谓词 AND id > ? 硬拼在
{where} 之后，零筛选时 where 为空串 → FROM audit_logs  AND id > ? →
sqlite3.OperationalError: near "AND" → 500。修复把 id > ? 折进 clauses，
让 WHERE 恒有正文。本文件从仓储层（HTTP 端点之下）锁死这段 SQL 拼装：

- 零筛选 → 全表；
- 四种单筛选（action_prefix / result / since / until）各自生效；
- 多筛选组合 → 条件取交集；
- 分批游标越过 batch 边界 → 不漏行、不重复、id 升序。

纪律：只经公开方法 record() / iter_rows() 观测；时间受控用直接 INSERT
（与 test_maintenance_api.py:170 同款），不碰生产表约束、不改红线 SQL 断言口径。

同类空 WHERE 模板普查结论（2026-11-15，详见审查报告 P0-6 条）：全 backend/app
共 7 处 {where} 插值 / 2 个仓储文件（audit_repo.py 3、job_repo.py 4），
「{where} AND ...」形态仅 iter_rows 一处；另两处空 where（audit_repo.query、
job_repo.list_page）后接 ORDER BY 而非 AND，空串只产生两个连续空格、语法合法
（零筛选探针实测可执行）。故本文件只覆盖 iter_rows，无需改动其它仓储。
"""

from __future__ import annotations

import pytest

from app.db.database import Database
from app.db.repositories.audit_repo import AuditRepo
from app.utils.time import utc_iso


@pytest.fixture()
async def repo(tmp_path):
    """建一个独立库 + 已连接的 AuditRepo（每个用例独占，互不污染）。"""
    db = Database(tmp_path / "iter_rows.db")
    await db.connect()
    try:
        yield AuditRepo(db), db
    finally:
        await db.close()


async def _insert_at(db: Database, ts: str, *, action: str, result: str) -> int:
    """以指定 ts 直接 INSERT 一行（record() 恒取 now，时间受控只能走写侧）。

    沿用 test_maintenance_api.py:170 的写法；audit_logs 代码面仍只增不改。
    """
    await db.write(
        "INSERT INTO audit_logs (ts, action, target, detail, result, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (ts, action, f"target-{action}", None, result, ts),
    )
    rows = await db.fetch_all("SELECT id FROM audit_logs WHERE action = ?", (action,))
    return int(rows[-1]["id"])


async def _collect(audit: AuditRepo, **kwargs) -> list:
    """把 iter_rows 的异步产出收成列表（供集合/顺序断言）。"""
    return [row async for row in audit.iter_rows(**kwargs)]


# ---------------------------------------------------------------- ① 零筛选
async def test_iter_rows_no_filter_returns_all_rows(repo):
    """零筛选 = 全表（bug 原发点：曾 500 / near "AND"）。"""
    audit, db = repo
    ids = {
        await _insert_at(db, utc_iso(), action=f"n.{i}", result="ok")
        for i in range(5)
    }

    rows = await _collect(audit)

    assert {row.id for row in rows} == ids
    assert [row.id for row in rows] == sorted(ids)  # id ASC 游标序


# ---------------------------------------------------------------- ② 四种单筛选
# 每行 (ts, action, result, 是否应命中)：时间类用例必须同时播「界内」与「界外」行，
# 否则删掉 since/until 子句也能全绿（code-review Spec 轴的恒真断言发现）。
_NOW = utc_iso()
@pytest.mark.parametrize(
    ("seed", "kwargs", "expected_actions"),
    [
        (  # action_prefix：前缀 + LIKE 通配转义
            [(_NOW, "login.ok", "ok"), (_NOW, "login.failed", "denied"), (_NOW, "restore.run", "ok")],
            {"action_prefix": "login."},
            {"login.ok", "login.failed"},
        ),
        (  # result 白名单
            [(_NOW, "login.ok", "ok"), (_NOW, "login.failed", "denied"), (_NOW, "restore.run", "ok")],
            {"result": "denied"},
            {"login.failed"},
        ),
        (  # since 下界：2019 界外必须被排除，2025 界内必须返回
            [("2019-01-01T00:00:00Z", "a.before", "ok"), ("2025-06-01T00:00:00Z", "a.inside", "ok")],
            {"since": "2020-01-01T00:00:00Z"},
            {"a.inside"},
        ),
        (  # until 上界：2031 界外必须被排除，2025 界内必须返回
            [("2025-06-01T00:00:00Z", "a.inside", "ok"), ("2031-01-01T00:00:00Z", "a.after", "ok")],
            {"until": "2030-01-01T00:00:00Z"},
            {"a.inside"},
        ),
    ],
    ids=["action_prefix", "result", "since", "until"],
)
async def test_iter_rows_single_filter(repo, seed, kwargs, expected_actions):
    """四种单筛选各自只放行走对应条件的行（时间类含界外反例）。"""
    audit, db = repo
    for ts, action, result in seed:
        await _insert_at(db, ts, action=action, result=result)

    rows = await _collect(audit, **kwargs)

    assert {row.action for row in rows} == expected_actions


async def test_iter_rows_time_bounds_exclude_out_of_range(repo):
    """since/until 的边界外行必须被排除（证明不是恒真条件被忽略）。"""
    audit, db = repo
    await _insert_at(db, "2019-01-01T00:00:00Z", action="a.before", result="ok")
    await _insert_at(db, "2025-06-01T00:00:00Z", action="a.inside", result="ok")
    await _insert_at(db, "2031-01-01T00:00:00Z", action="a.after", result="ok")

    rows = await _collect(audit, since="2020-01-01T00:00:00Z", until="2030-01-01T00:00:00Z")

    assert {row.action for row in rows} == {"a.inside"}


# ---------------------------------------------------------------- ③ 多筛选组合
async def test_iter_rows_combined_filters_are_conjunction(repo):
    """action_prefix + result + since + until 同时给 → 条件取交集（AND）。"""
    audit, db = repo
    await _insert_at(db, "2025-01-01T00:00:00Z", action="login.ok", result="ok")
    await _insert_at(db, "2025-06-01T00:00:00Z", action="login.failed", result="denied")  # 命中
    await _insert_at(db, "2025-06-01T00:00:00Z", action="login.failed", result="ok")  # result 不符
    await _insert_at(db, "2019-01-01T00:00:00Z", action="login.failed", result="denied")  # since 不符
    await _insert_at(db, "2031-01-01T00:00:00Z", action="login.failed", result="denied")  # until 不符
    await _insert_at(db, "2025-06-01T00:00:00Z", action="restore.run", result="denied")  # prefix 不符

    rows = await _collect(
        audit,
        action_prefix="login.",
        result="denied",
        since="2020-01-01T00:00:00Z",
        until="2030-01-01T00:00:00Z",
    )

    # 行数断言不可省：两条 login.failed/denied 诱饵只在 ts 上越界，
    # 若 since/until 子句被删，仅靠 action/result 集合断言仍会全绿。
    assert len(rows) == 1
    assert {row.action for row in rows} == {"login.failed"}
    assert all(row.result == "denied" for row in rows)


# ---------------------------------------------------------------- ④ 分批游标越过 batch 边界
@pytest.mark.parametrize("batch", [1, 2, 3, 7])
async def test_iter_rows_pagination_across_batch_boundary(repo, batch):
    """行数 > batch 时必须跨批取完：不漏行、不重复、id 严格升序。

    batch=1/2/3/7 覆盖「整除 / 不整除 / 单批超量」四种边界形态。
    """
    audit, db = repo
    total = 11
    ids = {
        await _insert_at(db, utc_iso(), action=f"page.{i}", result="ok")
        for i in range(total)
    }

    rows = await _collect(audit, batch=batch)

    assert len(rows) == total
    assert {row.id for row in rows} == ids
    ordered = [row.id for row in rows]
    assert ordered == sorted(ids), "跨批游标必须保持 id 升序"
    assert len(set(ordered)) == total, "跨批不得重复产出同一行"


async def test_iter_rows_pagination_with_filter_across_batches(repo):
    """筛选 + 分批同时生效：游标只在命中集合内推进，不漏命中行。"""
    audit, db = repo
    hit_ids = {
        await _insert_at(db, utc_iso(), action=f"login.hit{i}", result="denied")
        for i in range(6)
    }
    for i in range(4):
        await _insert_at(db, utc_iso(), action=f"restore.miss{i}", result="denied")

    rows = await _collect(audit, action_prefix="login.", batch=2)

    assert {row.id for row in rows} == hit_ids
    assert len(rows) == len(hit_ids)  # 无重复
    assert [row.id for row in rows] == sorted(hit_ids)
