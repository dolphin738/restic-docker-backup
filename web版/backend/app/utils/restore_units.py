"""全站备份 / 恢复 v2 的恢复单元模型与闭包解析（W2，纯函数层）。

本模块是 v2「恢复单元」的单一实现点（方案 §10.9.4），判定代码形状沿用
ADR 0003 期的历史件（ClosureGap 结构、
mirror_repo_ids 容错解析、rclone 远端解析、422 data.missing 形状）约 60%，
但**丢弃条目级选择面**（config / cred_groups / task_ids 三级）。两套模块刻意不互相
import；W11 起 B 级历史件已删，本模块独立存活。

单元三种（§10.9.4）：

- repo:<repo_id>：repos 行 + 该仓口令（在 envelope）+ cred.<repo_id>.* + 归属它的任务；
- global：不属任何仓库凭据组的 config 键 + rclone.conf + rclone_credential_forms；
- admin：admin_account 单行。

稳定标识一律走 app.services.pack_v3.unit_id_for(pack_salt, kind, owner_id)（W1 单一
真源，sha256 前 12 位、逐包随机、跨包不可关联），依据为设计方案 §10.9.2 D4、
§10.9.3 泄漏面表与 §10.9.4 表格第 1 行。原 §10.9.4 表格第 2、3 行的固定
uglobal000001 / uadmin0000001 属草稿残留，已于 2026-11-10 按附记十八改为 salt 派生。
注意：ADR 0004 的决策 4 是执行模型（packs→plan→apply）、全篇无 unit_id 派生条款，
不可把它当作本条依据（真正出处是设计方案 §10.9.2 的 D4）。

闭包边（G1/G3/G4/G5）：

- G1 任务属于仓库（有外键）→ 域内天然闭合：构建单元时按 repo_id 归桶，任务引用的
  仓库不在包内则摊开 TASK_REPO_UNKNOWN（不静默丢任务）；
- G3 repo:X 的任务 mirror_repo_ids 含 Y → X requires Y（该列无外键，导入期静默）；
- G5 repo:default requires global（单向；反向不成立）——覆写 default 口令文件会让
  包外的全局敏感键永久解不开；
- G4 repo:X 的 url 为 rclone:<remote>:... → 要么 global 在选中集（conf 随包），要么
  目标机已有该 remote；未注入探测器时跳过（不假阴，ADR 0003 纪律）。

口径裁决（文档两处张力，W2 不静默选边）：PRD R-028-02/14 要「依赖自动闭合并明示
因依赖自动加入」「不做静默自动包含」，§10.9.4 末要「不自动带入缺失条目、缺什么摊开」。
本模块两者都满足：resolve_units **不改写 selected**（缺口 → 422），另返回 recommended
（闭包该补的单元）与 edges（from/to/reason），供 W10 UI 自动补勾并醒目标记「因依赖
自动加入」+「为什么加入」。即：后端不静默包含、UI 不静默包含、用户显式确认。

纪律：零 IO / 零 DB / 零文件 / 零子进程；敏感键归属只问 services/crypto.py 的
owner_of() / is_sensitive() / SENSITIVE_PREFIXES（唯一定义点，不手抄 cred. 前缀）；
缺口与审计 data 不回显任何凭据值、条目 ID、config key 名、包原文。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from app.constants import DEFAULT_REPO_ID
from app.services.pack_v3 import unit_id_for

__all__ = [
    "ADMIN_OWNER_ID",
    "ADMIN_UNIT_NAME",
    "GLOBAL_OWNER_ID",
    "GLOBAL_UNIT_NAME",
    "G4_REASON",
    "GAP_EMPTY_SELECTION",
    "GAP_GLOBAL_REQUIRED",
    "GAP_MIRROR_REPO_ABSENT",
    "GAP_MIRROR_REPO_MISSING",
    "GAP_RCLONE_REMOTE_UNREACHABLE",
    "GAP_TASK_REPO_UNKNOWN",
    "GAP_UNIT_NOT_IN_PACK",
    "KIND_ADMIN",
    "KIND_GLOBAL",
    "KIND_REPO",
    "REQ_G3",
    "REQ_G5",
    "ClosureGap",
    "Unit",
    "UnitAdvisory",
    "UnitEdge",
    "UnitPlan",
    "UnitRequire",
    "UnitSet",
    "assert_closure_closed",
    "build_units",
    "mirror_repo_ids",
    "resolve_units",
]

# 单元种类与固定单元的 owner 标识（owner 与 kind 同名，供 unit_id_for 派生不透明句柄）
KIND_REPO = "repo"
KIND_GLOBAL = "global"
KIND_ADMIN = "admin"
GLOBAL_OWNER_ID = "global"
ADMIN_OWNER_ID = "admin"

# global/admin 的显示名回退值：列表 / 影响面 / 审计 / 报告一律用显示名（R-028-02），
# 单元标识对用户不可见。W9/W10 的双语 UI 按 kind 走 i18n 键，这两个常量仅作后端回退。
GLOBAL_UNIT_NAME = "全局配置"
ADMIN_UNIT_NAME = "管理员账户"

# rclone 后端地址前缀：rclone:<remote>:<path>（services/rclone.py 的 url 形态）
_RCLONE_URL_PREFIX = "rclone:"

# 依赖边理由（写进 manifest units[].requires 与 UI「为什么加入」一句话）
REQ_G3 = "G3:mirror"           # 任务的镜像仓引用（无外键）
REQ_G5 = "G5:default_global"   # repo:default 必须连带 global
G4_REASON = "G4:rclone"        # rclone 远端需要随包配置或目标机已有

# 缺口码：只用于 data.missing[].code，复用 SITE_PACK_INVALID（422），不新增 ERROR_STATUS
GAP_UNIT_NOT_IN_PACK = "UNIT_NOT_IN_PACK"              # 导入 ⊆ 导出：勾选越界
GAP_EMPTY_SELECTION = "EMPTY_SELECTION"                # 勾选为空（R-028-03 导出侧拒绝）
GAP_TASK_REPO_UNKNOWN = "TASK_REPO_UNKNOWN"            # G1 结构性：任务引用仓不在包内
GAP_MIRROR_REPO_MISSING = "MIRROR_REPO_MISSING"        # G3：镜像仓单元未选/不在包内（fatal）
GAP_GLOBAL_REQUIRED = "GLOBAL_REQUIRED"                # G5：default 未连带 global
GAP_RCLONE_REMOTE_UNREACHABLE = "RCLONE_REMOTE_UNREACHABLE"  # G4：远端不可达
# G3「镜像仓缺包」是**非阻断**缺口（P1-10 / owner 裁决 D8）：源机历史脏数据不构成
# 「导出后用不了」，故降 manifest.warnings 而不是 422。它与 GAP_MIRROR_REPO_MISSING
# 的区别很关键：后者是「镜像单元在包内但用户没勾」，属可修补的选择缺口（fatal）。
GAP_MIRROR_REPO_ABSENT = "MIRROR_REPO_ABSENT"          # G3：镜像仓根本没随包导出（advisory）

_HINT_RECHECK = "请重新预检：勾选只能落在包内已有的单元"
_HINT_AUTO = "因依赖自动加入"


@dataclass(frozen=True)
class ClosureGap:
    """一条断链：只含「哪个单元、缺什么、怎么办」，不含任何凭据或包内明文。"""

    code: str
    entry: str
    detail: str
    hint: str

    def as_dict(self) -> dict[str, str]:
        """摊平为 API data.missing[] 的元素（与 B 级同形状，前端逐条渲染可操作提示）。"""
        return {"code": self.code, "entry": self.entry, "detail": self.detail, "hint": self.hint}


@dataclass(frozen=True)
class UnitAdvisory:
    """一条**非阻断**结构性缺口（P1-10：W2 模型的可判定缺口对象）。

    与 :class:`ClosureGap` 的区别：``ClosureGap`` 进 ``data.missing[]`` 并让调用方
    抛 422；本对象只作提示，不拦导出、不进 ``UnitPlan.gaps``。

    ``owner_id`` 是**内部归属**（repo_id），只供调用方按选择集过滤，绝不进任何
    UI 文案 / manifest / 审计（R-028-02：标识对用户不可见、S3 零句柄泄漏）。
    ``detail`` / ``hint`` 只含显示名与可操作建议，调用方可以直接展示。

    W2 是这类缺口的**单一事实源**：导出侧 ``manifest.warnings`` 与 plan 侧的
    诊断都消费本对象，不再各自解析 ``mirror_repo_ids`` 写第二份判定。
    """

    code: str
    owner_id: str
    detail: str
    hint: str


@dataclass(frozen=True)
class UnitRequire:
    """一条静态依赖边：required 单元的标识 + 理由（供 manifest 与 UI 共用）。"""

    unit_id: str
    reason: str


@dataclass(frozen=True)
class Unit:
    """一个恢复单元（域）：域内整体替换、域外零触碰、单元内不可部分选择。

    Attributes:
        unit_id: 不透明句柄（W1 unit_id_for 派生）；只在 plan 响应与诊断区出现。
        kind: repo / global / admin。
        owner_id: repo_id，或 global / admin 固定标识。
        display_name: 用户可见显示名；repo 取 repos.name，global/admin 取回退标签。
        counts: 该单元条目计数（tasks / creds / config_keys / passfiles）；
            creds 只算「敏感键 ∧ 归属该单元 ∧ 值非空」（R-028-05 L2 判据）。
        requires: 静态依赖边（G3 + G5）；G4 是运行期条件判定，不进静态清单。
        remote: 该仓库 url 为 rclone: 时的远端名；否则 None。
    """

    unit_id: str
    kind: str
    owner_id: str
    display_name: str
    counts: dict[str, int] = field(default_factory=dict)
    requires: tuple[UnitRequire, ...] = ()
    remote: str | None = None

    def require_ids(self) -> tuple[str, ...]:
        """manifest units[].requires[] 的扁平形态（W4 导出写清单用）。"""
        return tuple(req.unit_id for req in self.requires)


@dataclass(frozen=True)
class UnitSet:
    """一次构建出的完整单元目录（包内全部单元，非本次选择）。"""

    units: tuple[Unit, ...]
    by_id: dict[str, Unit] = field(default_factory=dict)
    gaps: tuple[ClosureGap, ...] = ()  # 结构性缺口（G1）：与选择无关，构建时即摊开
    # 非阻断缺口（G3 镜像仓缺包）：P1-10 起不再静默丢边，产出可判定对象供下游消费。
    advisories: tuple[UnitAdvisory, ...] = ()

    @property
    def unit_ids(self) -> tuple[str, ...]:
        return tuple(unit.unit_id for unit in self.units)


@dataclass(frozen=True)
class UnitEdge:
    """一条依赖边（本次选择视角）：供 W10「因依赖自动加入」+「为什么加入」渲染。"""

    from_id: str
    to_id: str
    reason: str


@dataclass(frozen=True)
class UnitPlan:
    """一次单元选择的落地计划（W2 只算，不写）。

    Attributes:
        selected: 用户显式勾选且包内存在的单元（顺序稳定，不自动改写）。
        untouched: 未触碰单元的正面清单（不是「其余」，R-028-04）。
        recommended: 为闭合缺口应补勾的单元（供 UI 自动补勾并醒目标记；不静默包含）。
        edges: 本次选择涉及的全部依赖边。
        gaps: 断链清单；非空即不可落地（422）。
        units: 包内完整单元目录（供 display_names / meta 块 / 指纹派生）。
    """

    selected: tuple[str, ...] = ()
    untouched: tuple[str, ...] = ()
    recommended: tuple[str, ...] = ()
    edges: tuple[UnitEdge, ...] = ()
    gaps: tuple[ClosureGap, ...] = ()
    units: tuple[Unit, ...] = ()
    advisories: tuple[UnitAdvisory, ...] = ()  # 非阻断提示；不参与 ok 判定

    @property
    def ok(self) -> bool:
        return not self.gaps

    def counts(self) -> dict[str, int]:
        """§10.9.3 totals 六键同口径计数（审计 detail 与 state.json 共用）。"""
        chosen = set(self.selected)
        picked = [unit for unit in self.units if unit.unit_id in chosen]
        return {
            "units": len(picked),
            "repos": sum(1 for unit in picked if unit.kind == KIND_REPO),
            "tasks": sum(unit.counts.get("tasks", 0) for unit in picked),
            "creds": sum(unit.counts.get("creds", 0) for unit in picked),
            "config_keys": sum(unit.counts.get("config_keys", 0) for unit in picked),
            "passfiles": sum(unit.counts.get("passfiles", 0) for unit in picked),
        }

    def missing_payload(self) -> dict[str, Any]:
        """422 响应的 data（missing 逐条 + 计数，不含凭据、条目 ID、key 名）。"""
        return {"missing": [gap.as_dict() for gap in self.gaps], "counts": self.counts()}

    def display_names(self) -> tuple[str, ...]:
        """选中单元的显示名（审计 / 报告用；单元标识不出此面）。"""
        by_id = {unit.unit_id: unit.display_name for unit in self.units}
        return tuple(by_id[uid] for uid in self.selected if uid in by_id)


def build_units(state: Mapping[str, Any], pack_salt: bytes | str) -> UnitSet:
    """从已解密载荷构建完整单元目录（纯函数，不改任何东西）。

    Args:
        state: 载荷（只取 repos / tasks / config / passfiles 四键，其余忽略）。
        pack_salt: manifest.salt（16B 原始字节或 base64 串）——逐包随机，
            保证 unit_id 跨包不可关联。

    Returns:
        UnitSet：包内全部 repo 单元 + global + admin，含 G1 结构性缺口。
    """
    repos = _index_repos(state)
    tasks = _index_tasks(state)
    config = _index_config(state)
    passfile_owners = {
        str(row.get("repo_id")) for row in (state.get("passfiles") or ()) if row.get("repo_id")
    }

    global_id = unit_id_for(pack_salt, KIND_GLOBAL, GLOBAL_OWNER_ID)
    admin_id = unit_id_for(pack_salt, KIND_ADMIN, ADMIN_OWNER_ID)

    # G1：任务按 repo_id 归桶——域内天然闭合，选择面上不存在「只选任务不选仓库」。
    tasks_by_repo: dict[str, list[Mapping[str, Any]]] = {}
    for task in tasks:
        tasks_by_repo.setdefault(str(task.get("repo_id") or ""), []).append(task)

    # 配置键归桶：凭据键走 owner_of 的唯一判定点（不手抄 cred. 前缀），
    # 其余键（含 dump.password / notify.* / metrics.token 等全局敏感键）归 global。
    cred_by_repo: dict[str, list[Mapping[str, Any]]] = {}
    global_config: list[Mapping[str, Any]] = []
    for row in config:
        key = str(row.get("key") or "")
        if _is_cred_key(key):
            cred_by_repo.setdefault(_owner(key), []).append(row)
        else:
            global_config.append(row)

    structural: list[ClosureGap] = []
    for repo_id, rows in tasks_by_repo.items():
        if repo_id and repo_id not in repos:
            for row in rows:
                structural.append(
                    ClosureGap(
                        code=GAP_TASK_REPO_UNKNOWN,
                        entry=f"task:{row.get('id')}",
                        detail=f"任务 {row.get('id')} 属于仓库 {repo_id}，但包内没有该仓库",
                        hint="请用完整导出的包重新导出（导出侧 fail-closed，缺仓库不会成包）",
                    )
                )

    units: list[Unit] = []
    advisories: list[UnitAdvisory] = []
    for repo_id in sorted(repos):
        repo = repos[repo_id]
        repo_tasks = tasks_by_repo.get(repo_id, [])
        cred_rows = cred_by_repo.get(repo_id, [])

        requires: list[UnitRequire] = []
        seen: set[str] = set()
        seen_absent: set[tuple[str, str]] = set()
        repo_name = str(repo.get("name") or "").strip() or "（未命名仓库）"
        for task in repo_tasks:
            task_name = str(task.get("name") or "").strip() or "备份任务"
            for mirror_id in _mirror_ids(task):
                if mirror_id == repo_id:
                    continue
                if mirror_id not in repos:
                    # G3 缺包（P1-10）：旧实现用 `if mirror_id in repos` 把这条边
                    # **静默丢掉**，导出侧只好另写一份 mirror_repo_ids 判定。这里改为
                    # 产出可判定缺口对象，让 W2 成为该缺口的单一事实源。
                    # 不生成 requires：否则导出侧第⑤步 resolve_units 的防御性复核会
                    # 把源机历史脏数据判成 422（owner 裁决 D8：降 warnings 非阻断）。
                    dedup_key = (repo_name, task_name)
                    if dedup_key in seen_absent:
                        continue
                    seen_absent.add(dedup_key)
                    advisories.append(
                        UnitAdvisory(
                            code=GAP_MIRROR_REPO_ABSENT,
                            owner_id=repo_id,
                            detail=(
                                f"仓库「{repo_name}」的任务「{task_name}」引用了源机上不存在的镜像仓库，"
                                "该镜像依赖未随包导出（导出内容本身完整，恢复后请自行修正该任务的镜像设置）"
                            ),
                            hint="恢复后请自行修正该任务的镜像设置（导出内容本身完整）",
                        )
                    )
                    continue
                target = unit_id_for(pack_salt, KIND_REPO, mirror_id)
                if target not in seen:
                    seen.add(target)
                    requires.append(UnitRequire(unit_id=target, reason=REQ_G3))
        # G5：单向 requires global（反向不成立：全局敏感键在目标机用目标机 default
        # 口令文件重新加密，不依赖包内 default 口令）。
        if repo_id == DEFAULT_REPO_ID:
            requires.append(UnitRequire(unit_id=global_id, reason=REQ_G5))

        units.append(
            Unit(
                unit_id=unit_id_for(pack_salt, KIND_REPO, repo_id),
                kind=KIND_REPO,
                owner_id=repo_id,
                display_name=str(repo.get("name") or repo_id),
                counts={
                    "tasks": len(repo_tasks),
                    "creds": sum(1 for row in cred_rows if _has_value(row)),
                    "config_keys": 0,
                    "passfiles": 1 if repo_id in passfile_owners else 0,
                },
                requires=tuple(requires),
                remote=_remote_name(str(repo.get("url") or "")),
            )
        )

    units.append(
        Unit(
            unit_id=global_id,
            kind=KIND_GLOBAL,
            owner_id=GLOBAL_OWNER_ID,
            display_name=GLOBAL_UNIT_NAME,
            counts={
                "tasks": 0,
                "creds": sum(
                    1 for row in global_config
                    if _is_sensitive(str(row.get("key") or "")) and _has_value(row)
                ),
                "config_keys": len(global_config),
                "passfiles": 0,
            },
        )
    )
    units.append(
        Unit(
            unit_id=admin_id,
            kind=KIND_ADMIN,
            owner_id=ADMIN_OWNER_ID,
            display_name=ADMIN_UNIT_NAME,
            counts={"tasks": 0, "creds": 0, "config_keys": 0, "passfiles": 0},
        )
    )
    return UnitSet(
        units=tuple(units),
        by_id={unit.unit_id: unit for unit in units},
        gaps=tuple(structural),
        advisories=tuple(advisories),
    )


def resolve_units(
    state: Mapping[str, Any],
    selection: Iterable[str] | None = None,
    *,
    pack_salt: bytes | str,
    remote_reachable: Callable[[str], bool] | None = None,
) -> UnitPlan:
    """解析单元选择 → 落地计划 + 断链清单（纯函数，不改任何东西）。

    Args:
        state: 已解密载荷（build_units 的输入）。
        selection: 勾选的 unit_id 集合；None = 全选（PRD R-028-02 默认全选），
            空集合 = 空选择（R-028-03 拒绝导出）。
        pack_salt: manifest.salt（unit_id 派生用）。
        remote_reachable: rclone 远端可达性回调（由调用方注入探测，避免本模块引
            子进程）；None = 跳过 G4（不假阴）。

    Returns:
        UnitPlan：plan.ok 为假时调用方应走 assert_closure_closed（422）。
        selected 恒等于用户显式勾选的子集，**不自动带入**任何缺失单元。
    """
    unit_set = build_units(state, pack_salt)
    by_id = unit_set.by_id
    all_ids = unit_set.unit_ids
    global_id = unit_id_for(pack_salt, KIND_GLOBAL, GLOBAL_OWNER_ID)

    gaps: list[ClosureGap] = list(unit_set.gaps)
    recommended: set[str] = set()

    chosen = list(all_ids) if selection is None else list(dict.fromkeys(str(item) for item in selection))
    kept: list[str] = []
    for uid in chosen:
        if uid not in by_id:
            gaps.append(
                ClosureGap(
                    code=GAP_UNIT_NOT_IN_PACK,
                    entry=uid,
                    detail=f"备份包内没有单元 {uid}",
                    hint=_HINT_RECHECK,
                )
            )
            continue
        kept.append(uid)
    if selection is not None and not kept:
        gaps.append(
            ClosureGap(
                code=GAP_EMPTY_SELECTION,
                entry="selection",
                detail="没有勾选任何恢复单元",
                hint="请至少勾选一个单元，或使用「全选所有单元（整站接管）」预设",
            )
        )
    selected_set = set(kept)

    # G3 / G5：requires 边——缺哪个摊开哪个，绝不静默自动带入（§10.9.4 末）。
    edges: list[UnitEdge] = []
    for uid in kept:
        unit = by_id[uid]
        for req in unit.requires:
            edges.append(UnitEdge(from_id=uid, to_id=req.unit_id, reason=req.reason))
            if req.unit_id in selected_set:
                continue
            if req.unit_id not in by_id:
                gaps.append(
                    ClosureGap(
                        code=GAP_MIRROR_REPO_MISSING,
                        entry=uid,
                        detail="该单元依赖的镜像仓不在备份包内",
                        hint="请先在源机解除该镜像关系并用完整包重新导出",
                    )
                )
                continue
            if req.reason == REQ_G5:
                gaps.append(
                    ClosureGap(
                        code=GAP_GLOBAL_REQUIRED,
                        entry=uid,
                        detail="恢复 repo:default 会覆写 default 口令文件，必须连带 global 单元",
                        hint=f"请一并勾选 global 单元（{_HINT_AUTO}），否则包外全局敏感键将永久解不开",
                    )
                )
            else:
                gaps.append(
                    ClosureGap(
                        code=GAP_MIRROR_REPO_MISSING,
                        entry=uid,
                        detail=f"单元依赖的镜像仓单元 {req.unit_id} 未勾选",
                        hint=f"请一并勾选该单元（{_HINT_AUTO}），或取消勾选当前单元",
                    )
                )
            recommended.add(req.unit_id)

    # G4：global 在选中集 = conf 随包 → 跳过；否则问探测器（None = 跳过，不假阴）。
    if global_id not in selected_set and remote_reachable is not None:
        for uid in kept:
            unit = by_id[uid]
            if not unit.remote or remote_reachable(unit.remote):
                continue
            edges.append(UnitEdge(from_id=uid, to_id=global_id, reason=G4_REASON))
            gaps.append(
                ClosureGap(
                    code=GAP_RCLONE_REMOTE_UNREACHABLE,
                    entry=uid,
                    detail=f"单元指向 rclone 远端 {unit.remote}，目标机当前没有该远端配置",
                    hint=f"请一并勾选 global 单元带上 rclone 配置（{_HINT_AUTO}），或先在目标机补齐该远端",
                )
            )
            recommended.add(global_id)

    return UnitPlan(
        selected=tuple(kept),
        untouched=tuple(uid for uid in all_ids if uid not in selected_set),
        recommended=tuple(sorted(recommended - selected_set)),
        edges=tuple(edges),
        gaps=tuple(gaps),
        units=unit_set.units,
        # 非阻断缺口（G3 镜像仓缺包）：W2 单一事实源透传给调用方，不进 gaps / 不阻导出。
        advisories=unit_set.advisories,
    )


def assert_closure_closed(plan: UnitPlan, *, message: str | None = None) -> None:
    """闭包不闭合即抛 422（SITE_PACK_INVALID + data.missing），不新增错误码。

    不做「自动带入缺失条目」：那会让「勾了 3 个单元、实际写了 5 个」成为默认行为，
    与「勾了什么 = 动了什么」冲突（R-028-14 的引导由 UI 用 recommended/edges 承担）。
    调用此函数时**任何数据都未写入**。
    """
    if plan.ok:
        return
    from app.errors import SitePackInvalidError  # 延迟导入：纯函数层不带错误模型依赖

    listed = "；".join(f"{gap.entry}：{gap.detail}" for gap in plan.gaps[:5])
    raise SitePackInvalidError(
        message or f"所选单元缺少必需依赖，恢复已中止（未写入任何数据）：{listed}",
        data=plan.missing_payload(),
    )


# ---------------------------------------------------------------- 内部：索引与解析
# 以下四个 _ 函数沿用 ADR 0003 期历史件的代码形状（§10.9.4「复用约 60%」）。
# W11 起历史件已删，本模块独立存活、不依赖任何旧面。


def _index_repos(state: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    repos: dict[str, Mapping[str, Any]] = {}
    for row in state.get("repos") or ():
        repo_id = str(row.get("id") or "")
        if repo_id:
            repos[repo_id] = row
    return repos


def _index_tasks(state: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [row for row in (state.get("tasks") or ()) if isinstance(row, Mapping)]


def _index_config(state: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [row for row in (state.get("config") or ()) if isinstance(row, Mapping) and row.get("key")]


def _has_value(row: Mapping[str, Any]) -> bool:
    """「实际有凭据值」：空串 / None / 未配置不计（R-028-05 L2 判据）。"""
    return bool(row.get("value"))


def _is_cred_key(key: str) -> bool:
    """凭据组键（cred.<repo_id>.*）：前缀常量取 crypto 单一真源，不手抄字面。"""
    from app.services.crypto import SENSITIVE_PREFIXES

    return key.startswith(SENSITIVE_PREFIXES)


def _owner(key: str) -> str:
    """配置键的密钥源 / 归属（延迟导入：唯一判定出口在 services/crypto.py）。"""
    from app.services.crypto import owner_of

    return owner_of(key)


def _is_sensitive(key: str) -> bool:
    """敏感键判定（同上：唯一定义点在 services/crypto.py，不手抄前缀）。"""
    from app.services.crypto import is_sensitive

    return is_sensitive(key)


def mirror_repo_ids(task: Mapping[str, Any]) -> tuple[str, ...]:
    """任务行的镜像仓引用（G3 边的**公开**入口；坏 JSON 按「未配置」处理）。

    导出侧要判「任务引用的镜像仓在源机是否存在」（真结构性断链 → 422），必须与
    build_units 用同一份解析逻辑，故在此开一个公开出口，不复制第二份 JSON 解析。
    """
    return _mirror_ids(task)


def _mirror_ids(task: Mapping[str, Any]) -> tuple[str, ...]:
    """mirror_repo_ids 是 JSON 文本列（无外键）：解析失败按「未配置」处理。

    与 services/job_runner.py 运行期口径一致（坏 JSON 不阻断任务），这里是恢复前
    的校验，故只做「能解析就查、解析不了就不查」的保守判断。
    """
    raw = task.get("mirror_repo_ids")
    if not raw:
        return ()
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return ()
    if not isinstance(raw, list | tuple):
        return ()
    return tuple(str(item) for item in raw if item)


def _remote_name(url: str) -> str | None:
    """rclone:<remote>:<path> → remote；非 rclone 地址返回 None。"""
    if not url.startswith(_RCLONE_URL_PREFIX):
        return None
    return url[len(_RCLONE_URL_PREFIX) :].split(":", 1)[0].strip()
