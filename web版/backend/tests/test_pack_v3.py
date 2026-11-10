"""包格式 v3 原语回归（W1，纯函数、零 IO / 零 DB / 零子进程）。

守护 W1 派工规格的 11 组口径：round-trip / 信封不可直读 / 错口令 / 按需解密计数 /
六种篡改 / unit_id 稳定且不透明 / KDF 参数上限 / detect_legacy 三种 / 超块上限切分 /
pack_sha256 稳定性 / 阈值登记。

测试用 KDF 取项目允许范围内的轻量值（m_kib=8、t=1、p=1，远低于 64 MiB 默认），
让约 30 条用例秒级跑完；生产参数由 manifest.kdf 决定，不写死在本模块。
"""

from __future__ import annotations

import base64
import hashlib
import json

import pytest

from app.constants import (
    ERROR_STATUS,
    SITE_PACK_BLOCK_MAX_BYTES,
    SITE_PACK_MAX_BYTES,
    SITE_PACK_STAGE_TTL_SECONDS,
    SITE_PLAN_TTL_SECONDS,
)
from app.errors import PasswordWrongError, SitePackInvalidError, SitePackLegacyError
from app.services.pack_v3 import (
    KDF_MAX_M_KIB,
    KDF_MAX_P,
    KDF_MAX_T,
    PACK_FORMAT,
    PACK_VERSION,
    SUPPORTED_VERSIONS,
    _kdf_of,
    canonical_json,
    detect_legacy,
    manifest_sha256,
    open_pack,
    pack_sha256,
    seal_pack,
    split_plaintext,
    unit_id_for,
    validate_structure,
)

PASSWORD = "PackPass!2026-x"
WRONG_PASSWORD = "PackPass!2026-y"
REPO_PASSWORD = b"SuperSecretRepoPass-42"       # 源机仓库口令（只应进 envelope）
RCLONE_PASSWORD = b"SuperSecretConfPass-42"

SALT = b"0123456789abcdef"        # 16B：manifest.salt
KDF_SALT = b"fedcba9876543210"    # 16B：manifest.kdf.salt
OTHER_SALT = b"AAAAAAAAAAAAAAAA"  # 16B：跨包对比用

TEST_M_KIB = 8
TEST_T = 1
TEST_P = 1


def _manifest(*, m_kib: int = TEST_M_KIB, t: int = TEST_T, p: int = TEST_P, salt: bytes = SALT) -> dict:
    """最小 manifest 模板：两个单元（一份含远端名 meta + 含全量 url 的 data）。"""
    return {
        "pack_id": "p-0001",
        "created_at": "2026-11-10T00:00:00Z",
        "app_version": "1.0.0",
        "schema_version": 10,
        "salt": base64.b64encode(salt).decode("ascii"),
        "kdf": {
            "algo": "argon2id",
            "m_kib": m_kib,
            "t": t,
            "p": p,
            "salt": base64.b64encode(KDF_SALT).decode("ascii"),
        },
        "cipher": "AES-256-GCM",
        "rclone": {"included": True, "conf_encrypted": False, "forms": 1},
        "totals": {"units": 2, "repos": 1, "tasks": 2, "creds": 1, "config_keys": 3, "passfiles": 1},
        "units": [
            {"unit_id": "u_repo_aaa111", "kind": "repo", "counts": {"tasks": 2}, "requires": ["global"]},
            {"unit_id": "u_global_01", "kind": "global", "counts": {"config_keys": 3}, "requires": []},
        ],
        "warnings": [],
    }


def _blocks() -> dict:
    """meta 只留远端名；全量 url 只在 data 块（硬约束 1）。"""
    meta = json.dumps(
        {"display_name": "NAS 备份", "task_names": ["daily", "weekly"], "remote": "gdrive", "requires": ["global"]},
        ensure_ascii=False,
    ).encode("utf-8")
    data = json.dumps(
        {"repos": [{"id": "default", "url": "rclone:gdrive:secret-bucket/endpoint", "name": "NAS 备份"}]},
        ensure_ascii=False,
    ).encode("utf-8")
    return {
        "u_repo_aaa111": {"meta": meta, "data": data},
        "u_global_01": {"meta": b'{"display_name":"global"}', "data": b'{"config":{"timezone":"UTC"}}'},
    }


def _seal(*, password: str = PASSWORD, **manifest_kw) -> dict:
    return seal_pack(
        _manifest(**manifest_kw),
        _blocks(),
        {"u_repo_aaa111": REPO_PASSWORD},
        RCLONE_PASSWORD,
        password,
    )


def _whole(pack: dict) -> str:
    return base64.b64encode(canonical_json(pack)).decode("ascii") + json.dumps(pack, ensure_ascii=False)


def _try_open_everything(pack: dict):
    """走完整条解包链：结构校验 → 开信封 → 解全部块。成功返回 OpenedPack。"""
    validate_structure(pack)
    opened = open_pack(pack, PASSWORD)
    opened.decrypt_blocks([unit["unit_id"] for unit in pack["manifest"]["units"]])
    return opened


# ---------------------------------------------------------------- 1 round-trip

def test_round_trip_recovers_every_block_byte_for_byte():
    pack = _seal()
    opened = open_pack(pack, PASSWORD)

    assert opened.digest == manifest_sha256(pack["manifest"])
    assert opened.repo_passphrases == {"u_repo_aaa111": REPO_PASSWORD}
    assert opened.rclone_pass == RCLONE_PASSWORD
    assert opened.decrypt_blocks(["u_repo_aaa111", "u_global_01"]) == _blocks()
    assert opened.blocks_decrypted == opened.blocks_total == 4


# ---------------------------------------------------------------- 2 信封不可直读

def test_envelope_not_readable_and_source_password_absent_in_whole_pack():
    """整包（含 base64 整包字节）做源机仓库口令检索零命中（R-028-01 验收）。"""
    pack = _seal()
    whole = _whole(pack)

    assert REPO_PASSWORD.decode("utf-8") not in whole
    assert RCLONE_PASSWORD.decode("utf-8") not in whole
    assert PASSWORD not in whole
    assert "gdrive:secret-bucket" not in whole  # 全量 url 只在 data 块（密文）
    assert "dek" not in pack["manifest"]        # 信封密钥不在明文清单


# ---------------------------------------------------------------- 3 错口令 / 包损坏分层

def test_wrong_password_raises_401_not_422():
    with pytest.raises(PasswordWrongError) as excinfo:
        open_pack(_seal(), WRONG_PASSWORD)

    assert excinfo.value.status == 401
    assert excinfo.value.code == "PASSWORD_WRONG"


def test_structural_failure_is_422_with_reason():
    with pytest.raises(SitePackInvalidError) as excinfo:
        open_pack({"format": PACK_FORMAT, "version": 3, "manifest": {}, "envelope": {}, "blocks": []}, PASSWORD)

    assert excinfo.value.status == 422
    assert excinfo.value.code == "SITE_PACK_INVALID"
    assert excinfo.value.data["reason"] == "manifest_incomplete"


def test_error_catalog_unchanged_in_w1():
    """W8 已立码：ERROR_STATUS 35（+SITE_PACK_LEGACY / +SITE_PLAN_STALE / −SITE_TARGET_NOT_EMPTY）。"""
    assert len(ERROR_STATUS) == 35
    assert "SITE_PACK_LEGACY" in ERROR_STATUS
    assert "SITE_PLAN_STALE" in ERROR_STATUS
    assert "SITE_TARGET_NOT_EMPTY" not in ERROR_STATUS


# ---------------------------------------------------------------- 4 按需解密计数

def test_on_demand_decryption_counts_only_selected_blocks():
    opened = open_pack(_seal(), PASSWORD)

    assert opened.blocks_decrypted == 0
    first = opened.decrypt_blocks(["u_repo_aaa111"], roles=("meta",))
    assert set(first["u_repo_aaa111"]) == {"meta"}
    assert opened.blocks_decrypted == 1  # 另一单元 0 块、data 块 0 块

    assert opened.decrypt_blocks(["u_repo_aaa111", "u_global_01"]) == _blocks()
    assert opened.blocks_decrypted == 4
    assert opened.decrypt_blocks(["u_repo_aaa111"]) == {"u_repo_aaa111": _blocks()["u_repo_aaa111"]}
    assert opened.blocks_decrypted == 4  # 缓存命中，不重复计数


# ---------------------------------------------------------------- 5 六种篡改（逐条红）

def test_tamper_change_block_ciphertext_fails_at_ct_sha256():
    pack = _seal()
    raw = bytearray(base64.b64decode(pack["blocks"][0]["blob"]))
    raw[-1] ^= 1
    pack["blocks"][0]["blob"] = base64.b64encode(bytes(raw)).decode("ascii")

    with pytest.raises(SitePackInvalidError) as excinfo:
        _try_open_everything(pack)
    assert excinfo.value.data["reason"] == "ct_sha256"


def test_tamper_swap_block_owner_fails_at_block_aad():
    """交换两个单元的密文并同步交换 ct_sha256（结构层放行），由块 AAD 的 unit_id
    绑定拦下 —— 证明「换块归属」不是只靠 ct_sha256 兜底。"""
    blocks = {
        "u_repo_aaa111": {"meta": b"AAAA", "data": b"BBBB"},
        "u_global_01": {"meta": b"CCCC", "data": b"DDDD"},
    }
    pack = seal_pack(_manifest(), blocks, {}, None, PASSWORD)
    idx = {unit["unit_id"]: unit["blocks"] for unit in pack["manifest"]["units"]}
    meta_a = next(e for e in idx["u_repo_aaa111"] if e["role"] == "meta")
    meta_b = next(e for e in idx["u_global_01"] if e["role"] == "meta")
    by_id = {item["block_id"]: item for item in pack["blocks"]}
    by_id[meta_a["block_id"]]["blob"], by_id[meta_b["block_id"]]["blob"] = (
        by_id[meta_b["block_id"]]["blob"], by_id[meta_a["block_id"]]["blob"],
    )
    meta_a["ct_sha256"], meta_b["ct_sha256"] = meta_b["ct_sha256"], meta_a["ct_sha256"]

    validate_structure(pack)  # 结构层确实放行（长度/hash 都对得上）
    opened = open_pack(pack, PASSWORD)  # 信封 AAD 只绑 manifest，未变 → 解得开
    with pytest.raises(PasswordWrongError):
        opened.decrypt_blocks(["u_repo_aaa111", "u_global_01"])  # 块 AAD 绑 unit_id → 解不开


def test_tamper_reorder_index_fails_at_envelope_aad():
    """重排 manifest 索引中的 seq（块的顺序权威在索引），manifest_sha256 变化 →
    envelope AAD 失配。"""
    pack = seal_pack(
        _manifest(),
        {"u_repo_aaa111": {"meta": b"AAAA", "data": b"x" * (SITE_PACK_BLOCK_MAX_BYTES + 1)},
         "u_global_01": {"meta": b"CCCC", "data": b"DDDD"}},
        {}, None, PASSWORD,
    )
    unit = pack["manifest"]["units"][0]
    data_entries = [e for e in unit["blocks"] if e["role"] == "data"]
    assert len(data_entries) == 2
    data_entries[0]["seq"], data_entries[1]["seq"] = data_entries[1]["seq"], data_entries[0]["seq"]

    with pytest.raises(PasswordWrongError):
        _try_open_everything(pack)


def test_tamper_drop_block_fails_at_index_reconciliation():
    pack = _seal()
    pack["blocks"] = pack["blocks"][1:]

    with pytest.raises(SitePackInvalidError) as excinfo:
        _try_open_everything(pack)
    assert excinfo.value.data["reason"] == "blocks_index_mismatch"


def test_tamper_edit_manifest_fails_at_envelope_aad():
    pack = _seal()
    pack["manifest"]["created_at"] = "2026-11-11T00:00:00Z"

    with pytest.raises(PasswordWrongError):
        _try_open_everything(pack)


def test_tamper_edit_version_fails_at_structure_layer():
    pack = _seal()
    pack["version"] = 4

    with pytest.raises(SitePackInvalidError) as excinfo:
        _try_open_everything(pack)
    assert excinfo.value.data["reason"] == "version"


# ---------------------------------------------------------------- 6 unit_id

def test_unit_id_is_stable_and_opaque():
    first = unit_id_for(SALT, "repo", "default")

    assert len(first) == 12 and all(c in "0123456789abcdef" for c in first)
    assert first == unit_id_for(SALT, "repo", "default")
    assert first != unit_id_for(OTHER_SALT, "repo", "default")  # 跨包不可关联
    assert first != unit_id_for(SALT, "repo", "repo-2")
    assert "default" not in first and "repo" not in first


def test_unit_id_accepts_base64_salt_form():
    assert unit_id_for(SALT, "global", "global") == unit_id_for(
        base64.b64encode(SALT).decode("ascii"), "global", "global"
    )


# ---------------------------------------------------------------- 7 KDF 上限

@pytest.mark.parametrize(
    ("field", "value"),
    [("m_kib", KDF_MAX_M_KIB + 1), ("t", KDF_MAX_T + 1), ("p", KDF_MAX_P + 1)],
    ids=["m_kib", "t", "p"],
)
def test_kdf_params_over_limit_rejected_before_argon2(field, value):
    with pytest.raises(SitePackInvalidError) as excinfo:
        seal_pack(_manifest(**{field: value}), _blocks(), {}, None, PASSWORD)

    assert excinfo.value.data["reason"] == "kdf_params_over_limit"


def test_kdf_params_at_limit_are_still_accepted():
    """上限是「不超过」而非「小于」：恰好等于上限属合法（只验参数，不真跑 256 GiB）。"""
    manifest = _manifest(m_kib=KDF_MAX_M_KIB, t=KDF_MAX_T, p=KDF_MAX_P)

    assert _kdf_of(manifest)["m_kib"] == KDF_MAX_M_KIB


def test_kdf_salt_length_and_algo_are_validated():
    bad_salt = _manifest()
    bad_salt["kdf"]["salt"] = base64.b64encode(b"short").decode("ascii")
    with pytest.raises(SitePackInvalidError):
        seal_pack(bad_salt, _blocks(), {}, None, PASSWORD)

    bad_algo = _manifest()
    bad_algo["kdf"]["algo"] = "pbkdf2"
    with pytest.raises(SitePackInvalidError) as excinfo:
        seal_pack(bad_algo, _blocks(), {}, None, PASSWORD)
    assert excinfo.value.data["reason"] == "kdf_algo"


def test_seal_pack_rejects_missing_kdf_salt():
    """护栏（owner 2026-11-10 复核 A）：kdf.salt 是调用方必填字段，不是可自动补的模板项。

    W1 首版 33 条用例全部从自带 kdf.salt 的 _manifest() 派生，漏掉了「salt 完全缺失」
    这条边界；W4 build_v3_pack 作为第一个从零构造 manifest 的真实调用方因此踩到 422。
    本用例钉死：seal_pack 不接受缺 salt 的清单，也不在内部隐式生成 salt。
    """
    manifest = _manifest()
    del manifest["kdf"]["salt"]

    with pytest.raises(SitePackInvalidError) as excinfo:
        seal_pack(manifest, _blocks(), {}, None, PASSWORD)

    assert excinfo.value.status == 422
    assert excinfo.value.data["reason"] == "bad_base64"
    assert "salt" not in manifest["kdf"]  # 入参未被 seal_pack 悄悄改写


# ---------------------------------------------------------------- 8 detect_legacy

@pytest.mark.parametrize(
    ("pack", "expected"),
    [
        ({"format": "restic-web-config-export", "version": 2, "kind": "backup-task"}, "config_v1"),
        ({"format": PACK_FORMAT, "version": 2, "payload": "blob"}, "site_v2"),
        ({"format": PACK_FORMAT, "payload": "blob", "partial": True}, "site_v2"),
        ({"format": PACK_FORMAT, "version": 3, "manifest": {}}, None),
        ({"unrelated": True}, None),
        (None, None),
    ],
    ids=["config-v1", "site-v2-version", "site-v2-no-manifest", "v3", "unrelated", "non-dict"],
)
def test_detect_legacy_three_way(pack, expected):
    assert detect_legacy(pack) == expected


def test_open_pack_rejects_legacy_with_structured_data():
    """W8 换码：旧包抛 SITE_PACK_LEGACY（不输口令即拒，R-028-08 三段式 data）。"""
    with pytest.raises(SitePackLegacyError) as excinfo:
        open_pack({"format": "restic-web-config-export", "version": 2, "kind": "backup-task"}, PASSWORD)

    assert excinfo.value.code == "SITE_PACK_LEGACY"
    assert excinfo.value.status == 422
    assert excinfo.value.data["legacy_kind"] == "config_v1"


# ---------------------------------------------------------------- 9 超块上限切分

def test_split_plaintext_respects_block_max_and_reassembles():
    big = bytes(i % 251 for i in range(SITE_PACK_BLOCK_MAX_BYTES * 2 + 37))
    small_max = 64
    chunks = split_plaintext(big, max_bytes=small_max)

    assert len(chunks) == (len(big) + small_max - 1) // small_max
    assert all(len(chunk) <= small_max for chunk in chunks)
    assert b"".join(chunks) == big
    assert split_plaintext(b"") == [b""]


def test_oversized_unit_is_sealed_as_multiple_seq_blocks():
    blocks = _blocks()
    blocks["u_global_01"]["data"] = b"x" * (SITE_PACK_BLOCK_MAX_BYTES + 10)
    pack = seal_pack(_manifest(), blocks, {}, None, PASSWORD)

    entries = pack["manifest"]["units"][1]["blocks"]
    data_entries = [entry for entry in entries if entry["role"] == "data"]
    assert [entry["seq"] for entry in data_entries] == [0, 1]
    opened = open_pack(pack, PASSWORD)
    assert opened.decrypt_blocks(["u_global_01"])["u_global_01"]["data"] == blocks["u_global_01"]["data"]


# ---------------------------------------------------------------- 10 pack_sha256 稳定性

def test_pack_sha256_is_stable_and_canonical():
    pack = _seal()

    first = pack_sha256(pack)
    assert first == pack_sha256(pack) == hashlib.sha256(canonical_json(pack)).hexdigest()
    assert len(first) == 64
    shuffled = {
        "blocks": pack["blocks"], "envelope": pack["envelope"], "manifest": pack["manifest"],
        "version": pack["version"], "format": pack["format"],
    }
    assert pack_sha256(shuffled) == first  # 键顺序无关（canonical）
    assert pack_sha256(pack) != pack_sha256(_seal())  # nonce / DEK 逐包随机


# ---------------------------------------------------------------- 11 阈值登记

def test_w1_thresholds_registered_with_expected_defaults():
    assert PACK_VERSION == 3 and frozenset({3}) == SUPPORTED_VERSIONS
    assert PACK_FORMAT == "restic-web-site-backup"
    assert SITE_PACK_STAGE_TTL_SECONDS == 1800
    assert SITE_PLAN_TTL_SECONDS == 900
    assert SITE_PACK_MAX_BYTES == 64 * 1024 * 1024
    assert SITE_PACK_BLOCK_MAX_BYTES == 4 * 1024 * 1024


# ---------------------------------------------------------------- 补充：结构校验面 / 硬约束 1

def test_validate_structure_accepts_well_formed_pack():
    validate_structure(_seal())  # 不抛即通过


def test_validate_structure_rejects_missing_outer_key_and_bad_format():
    pack = _seal()
    del pack["blocks"]
    with pytest.raises(SitePackInvalidError) as excinfo:
        validate_structure(pack)
    assert excinfo.value.data["reason"] == "outer_keys"

    pack2 = _seal()
    pack2["format"] = "other"
    with pytest.raises(SitePackInvalidError):
        validate_structure(pack2)


def test_meta_block_never_carries_full_repo_url():
    """硬约束 1 的代码侧背书：meta 块解密后不含 url 全量，data 块才含。"""
    opened = open_pack(_seal(), PASSWORD)
    meta_only = opened.decrypt_blocks(["u_repo_aaa111"], roles=("meta",))

    assert "url" not in json.loads(meta_only["u_repo_aaa111"]["meta"].decode("utf-8"))
    assert "gdrive:secret-bucket" in opened.decrypt_blocks(
        ["u_repo_aaa111"], roles=("data",)
    )["u_repo_aaa111"]["data"].decode("utf-8")
