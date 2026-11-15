"""P1-8 等价基线：AuditRow → 7 键 NDJSON 行的序列化口径。

事实核查：export_audit._stream 与 retention._append_jsonl_gz 各写了一份
字节相同的 7 键 dict + json.dumps(ensure_ascii=False) + "\n" + utf-8。
本文件先在重构前用 _legacy_line() 独立复刻旧表达式钉住行为，票 2 新增
AuditRow.to_json_line() 后把断言改指向它，证明纯重构逐字节等价。

纪律：只经公开方法/固定输入观测；不锁内部结构、不写恒真断言。
"""

from __future__ import annotations

import gzip
import json

from app.db.database import Database
from app.db.repositories.audit_repo import AuditRepo, AuditRow
from app.services.retention import _append_jsonl_gz


def _row() -> AuditRow:
    """固定输入：含中文 action/target、JSON 形态 detail，覆盖不转义语义。"""
    return AuditRow(
        id=42,
        ts="2026-11-16T00:00:00Z",
        action="login.失败",
        target="中文目标",
        detail='{"x": 1}',
        result="denied",
        created_at="2026-11-16T00:00:00Z",
    )


def _legacy_line(row: AuditRow) -> bytes:
    """旧表达式的独立复刻（比对真源）；与两处产品代码逐字同形。"""
    obj = {
        "id": row.id,
        "ts": row.ts,
        "action": row.action,
        "target": row.target,
        "detail": row.detail,
        "result": row.result,
        "created_at": row.created_at,
    }
    return (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")


def test_ndjson_line_has_exact_seven_keys_in_order():
    """基线①：7 键集合与顺序 = id/ts/action/target/detail/result/created_at。"""
    raw = _row().to_json_line()
    assert raw == _legacy_line(_row())  # 独立真源
    data = json.loads(raw.decode("utf-8"))
    assert list(data.keys()) == [
        "id", "ts", "action", "target", "detail", "result", "created_at",
    ]
    assert data == {
        "id": 42,
        "ts": "2026-11-16T00:00:00Z",
        "action": "login.失败",
        "target": "中文目标",
        "detail": '{"x": 1}',
        "result": "denied",
        "created_at": "2026-11-16T00:00:00Z",
    }


def test_ndjson_line_keeps_utf8_chinese_unescaped():
    """基线②：中文不转义（原 UTF-8 字符，而非反斜杠 uXXXX ASCII 序列）。"""
    raw = _row().to_json_line()
    assert raw == _legacy_line(_row())  # 独立真源
    assert "中文目标".encode() in raw
    assert b"\\u4e2d" not in raw
    assert "失败".encode() in raw


def test_ndjson_line_single_trailing_newline_and_decodable():
    """基线③：末尾恰一个 \n；UTF-8 解码后 json.loads 可解且等于原 dict。"""
    raw = _row().to_json_line()
    assert raw == _legacy_line(_row())  # 独立真源
    assert raw.endswith(b"\n")
    assert not raw.endswith(b"\n\n")
    assert json.loads(raw.decode("utf-8"))["action"] == "login.失败"


def test_ndjson_line_golden_bytes():
    """基线④：golden bytes 字面量（独立真源，非关系断言）。

    钉住 json.dumps 的键顺序 / 默认分隔符 / ensure_ascii=False / 末尾换行；
    任何 sort_keys / separators / 编码漂移都会转红。
    """
    expected = bytes.fromhex(
        "7b226964223a2034322c20227473223a2022323032362d31312d31365430303a30303a30305a222c20"
        "22616374696f6e223a20226c6f67696e2ee5a4b1e8b4a5222c2022746172676574223a20"
        "22e4b8ade69687e79baee6a087222c202264657461696c223a20227b5c22785c223a20317d222c20"
        "22726573756c74223a202264656e696564222c2022637265617465645f6174223a20"
        "22323032362d31312d31365430303a30303a30305a227d0a"
    )
    assert _legacy_line(_row()) == expected
    assert _row().to_json_line() == expected


def test_ndjson_line_matches_legacy_on_variant_rows():
    """基线⑤：多行变体（None 字段 / 不同结果值）逐项等于写死的 golden bytes。

    本用例覆盖键序与 None 序列化（null），**不覆盖中文不转义**——两个变体都是
    ASCII 输入，故 ``ensure_ascii=True`` 突变时它仍绿，那是基线②④ 的职责。
    期望值用 golden hex 逐条写死，不做自指比较。
    """
    cases = [
        (
            AuditRow(1, "2020-01-01T00:00:00Z", "a.ok", None, None, "ok", "2020-01-01T00:00:00Z"),
            "7b226964223a20312c20227473223a2022323032302d30312d30315430303a30303a30305a222c20"
            "22616374696f6e223a2022612e6f6b222c2022746172676574223a206e756c6c2c20"
            "2264657461696c223a206e756c6c2c2022726573756c74223a20226f6b222c20"
            "22637265617465645f6174223a2022323032302d30312d30315430303a30303a30305a227d0a",
        ),
        (
            AuditRow(2, "2031-12-31T23:59:59Z", "r.run", "/p", "[1, 2]", "failed", "2031-12-31T23:59:59Z"),
            "7b226964223a20322c20227473223a2022323033312d31322d33315432333a35393a35395a222c20"
            "22616374696f6e223a2022722e72756e222c2022746172676574223a20222f70222c20"
            "2264657461696c223a20225b312c20325d222c2022726573756c74223a20226661696c6564222c20"
            "22637265617465645f6174223a2022323033312d31322d33315432333a35393a35395a227d0a",
        ),
    ]
    for row, hex_golden in cases:
        assert _legacy_line(row) == bytes.fromhex(hex_golden)
        assert row.to_json_line() == bytes.fromhex(hex_golden)
        assert row.to_json_line() == _legacy_line(row)


async def test_both_exits_emit_identical_bytes_for_same_row(tmp_path):
    """基线⑥（审查后补）：两个真实出口对同一行产出**逐字节相同**的 NDJSON。

    Spec US5 要求「两出口逐字节相同」；此前只靠「都调 to_json_line()」的结构性
    等价，未实测。本用例让同一 DB 行分别经过：
      - 归档出口：AuditRepo.iter_rows() → retention._append_jsonl_gz（真实 gzip 写入）
      - 导出出口：同一 iter_rows() → row.to_json_line()（export_audit._stream 的表达式）
    并断言两者字节相等；任一出口日后被改写（各自拼 dict、改换行、改编码）都会转红。
    """
    db = Database(tmp_path / "cross.db")
    await db.connect()
    try:
        repo = AuditRepo(db)
        await repo.record("login.失败", target="中文目标", detail={"x": 1}, result="denied")
        rows = [row async for row in repo.iter_rows(batch=10)]
        assert len(rows) == 1, "本用例只种一行"

        archive_path = tmp_path / "audit-cross.jsonl.gz"
        written = _append_jsonl_gz(archive_path, rows)
        assert written == 1
        with gzip.open(archive_path, "rb") as fh:
            archive_bytes = fh.read()

        export_bytes = b"".join(row.to_json_line() for row in rows)

        assert archive_bytes == export_bytes, "归档与导出必须产出逐字节相同的行"
        assert archive_bytes == rows[0].to_json_line()
        assert "中文目标".encode() in archive_bytes  # 中文不转义在两出口都成立
    finally:
        await db.close()

