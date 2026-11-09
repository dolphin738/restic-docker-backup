"""B 级（条目级选择）的闭包解析——纯函数层（ADR 0003 · 设计方案 §10.8.3）。

把「用户勾了哪些条目」解析成可执行的落地计划（:class:`ClosurePlan`）与断链清单
（:class:`ClosureGap`）。决策依据与被否选项见 ADR 0003，本模块只实现、不重复论证。

闭包规则（G1–G4）：

- **G1** ``tasks[].repo_id``（有 FK）→ 选中任务必须连同其仓库；
- **G2** ``cred_groups[X]`` → 必须连同仓库 ``X``（口令文件由仓库派生，B 清单 Q6）；
- **G3** ``tasks[].mirror_repo_ids``（**无 FK**，缺失时导入期零报错）→ 必须连同镜像仓；
- **G4** ``repos[].url`` 为 ``rclone:<remote>:<path>`` → 该 remote 必须可达；无法判定时
  **不假阴**（``remote_reachable=None`` 即跳过）。

选择语义：``None`` = 全选（等价 A 级 ``sections=None``）；键缺失 = 该段全选；键存在
但为空 = 该段不选；``config`` 只接非敏感键，敏感键必须按 ``cred_groups`` 整体选。

纪律：零 IO / 零 DB / 零文件；敏感键归属只问 ``crypto.owner_of()`` / ``is_sensitive()``
（唯一定义点在 ``services/crypto.py``，不手抄 ``cred.`` 前缀）；缺口不回显凭据值。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "GAP_CONFIG_SENSITIVE",
    "GAP_CRED_GROUP_NOT_SELECTED",
    "GAP_ENTRY_NOT_IN_PACK",
    "GAP_PASSFILE_MISSING",
    "GAP_RCLONE_REMOTE_UNREACHABLE",
    "GAP_TASK_MIRROR_MISSING",
    "GAP_TASK_REPO_MISSING",
    "ClosureGap",
    "ClosurePlan",
    "assert_closure_closed",
    "resolve_units",
]

# rclone 后端地址前缀：``rclone:<remote>:<path>``（``services/rclone.py`` 的 url 形态）
_RCLONE_URL_PREFIX = "rclone:"

# 缺口码：**只用于 ``data.missing[].code``**，不新增 ``ERROR_STATUS`` 条目——闭包不全
# 复用 ``SITE_PACK_INVALID``（422），理由是它本就是「包内容与请求不自洽」的同一类错，
# 单开码会让 34 条错误码表再多一条连带登记面（ADR 0003「审计 / 红线」段）。
GAP_ENTRY_NOT_IN_PACK = "ENTRY_NOT_IN_PACK"
GAP_TASK_REPO_MISSING = "TASK_REPO_MISSING"
GAP_TASK_MIRROR_MISSING = "TASK_MIRROR_MISSING"
GAP_CRED_GROUP_NOT_SELECTED = "CRED_GROUP_NOT_SELECTED"
GAP_PASSFILE_MISSING = "PASSFILE_MISSING"
GAP_CONFIG_SENSITIVE = "CONFIG_KEY_IS_SENSITIVE"
GAP_RCLONE_REMOTE_UNREACHABLE = "RCLONE_REMOTE_UNREACHABLE"

# 「包内不存在」的统一提示（导入 ⊆ 导出：越界即拒，让用户重新预检后按包内条目勾选）
_HINT_RECHECK = "请重新预检：导入只能提取包内已有的条目"


@dataclass(frozen=True)
class ClosureGap:
    """一条断链：只含「哪一条目、缺什么、怎么办」，不含任何凭据或包内明文。"""

    code: str
    entry: str
    detail: str
    hint: str

    def as_dict(self) -> dict[str, str]:
        """摊平为 API ``data.missing[]`` 的元素（前端逐条渲染可操作提示）。"""
        return {"code": self.code, "entry": self.entry, "detail": self.detail, "hint": self.hint}


@dataclass(frozen=True)
class ClosurePlan:
    """一次条目级选择的落地计划（P0 只算，不写）。

    Attributes:
        repo_ids: 要整体替换的仓库 owner 域（后续 ``replace_owners``）。
        task_ids / config_keys / cred_groups: 要写入的任务、非敏感键、凭据组（后者由
            ``keys_of()`` 展开；敏感键不进 ``config_keys``）。
        passfile_owners: 要写回的密码文件 owner——由被选仓库**派生**（B 清单 Q6）。
        auto_included: 用户没直接勾、因派生被带入的条目（供 UI 回显）。
        gaps: 断链清单；非空即不可落地。
    """

    repo_ids: tuple[str, ...] = ()
    task_ids: tuple[int, ...] = ()
    config_keys: tuple[str, ...] = ()
    cred_groups: tuple[str, ...] = ()
    passfile_owners: tuple[str, ...] = ()
    auto_included: tuple[str, ...] = field(default=())
    gaps: tuple[ClosureGap, ...] = field(default=())

    @property
    def ok(self) -> bool:
        """整条选择是否可落地（无断链）。"""
        return not self.gaps

    def counts(self) -> dict[str, int]:
        """各段条目数——审计 ``resolved_units`` 与回滚点 ``state.json`` 的同口径计数。"""
        return {
            "repos": len(self.repo_ids),
            "tasks": len(self.task_ids),
            "config_keys": len(self.config_keys),
            "cred_groups": len(self.cred_groups),
            "passfiles": len(self.passfile_owners),
        }

    def missing_payload(self) -> dict[str, Any]:
        """422 响应的 ``data``（``missing`` 逐条 + 计数，不含凭据）。"""
        return {"missing": [gap.as_dict() for gap in self.gaps], "counts": self.counts()}


def resolve_units(
    state: Mapping[str, Any],
    selection: Mapping[str, Any] | None = None,
    *,
    remote_reachable: Callable[[str], bool] | None = None,
) -> ClosurePlan:
    """解析条目选择 → 落地计划 + 断链清单（纯函数，不改任何东西）。

    Args:
        state: 已解密的载荷（取 ``repos`` / ``tasks`` / ``config`` / ``passfiles`` /
            ``rclone.included`` 五个键，其余忽略）。
        selection: 两级选择（``repos`` / ``tasks`` / ``config`` / ``cred_groups``）；
            ``None`` = 全选，等价 A 级 ``sections=None``。
        remote_reachable: 判定 ``rclone:`` 远端是否可达的回调（由调用方注入
            ``services/rclone.py`` 的探测，避免本模块引子进程）；``None`` = 跳过 G4。

    Returns:
        :class:`ClosurePlan`——``plan.ok`` 为假时调用方应走 :func:`assert_closure_closed`。
    """
    repo_by_id, task_by_id, pack_config_keys, pack_passfile_owners = _index_pack(state)
    conf_included = bool((state.get("rclone") or {}).get("included"))

    gaps: list[ClosureGap] = []
    auto: list[str] = []

    repo_ids = _select_repos(selection, repo_by_id, gaps)
    repo_set = frozenset(repo_ids)

    task_ids = _select_tasks(selection, task_by_id, gaps)
    config_keys = _select_config_keys(selection, pack_config_keys, gaps)
    cred_groups = _select_cred_groups(selection, pack_config_keys, gaps)

    # repos → passfiles 是**派生**（B 清单 Q6）：不在选择面里，但必须随仓库一起搬。
    passfile_owners: list[str] = []
    for repo_id in repo_ids:
        if repo_id in pack_passfile_owners:
            passfile_owners.append(repo_id)
            auto.append(f"passfile:{repo_id}")
        else:
            gaps.append(
                ClosureGap(
                    code=GAP_PASSFILE_MISSING,
                    entry=f"repo:{repo_id}",
                    detail=f"包内没有仓库 {repo_id} 的密码文件，恢复后该仓库打不开",
                    hint="请用包含该仓库密码文件的包重新导出（导出侧 fail-closed，缺件不会成包）",
                )
            )

    # G1 / G3：任务的两个跨行引用。G1 有 FK（会 500），G3 无 FK（会静默）。
    for task_id in task_ids:
        task = task_by_id[task_id]
        repo_id = str(task.get("repo_id") or "")
        if repo_id and repo_id not in repo_set:
            gaps.append(
                ClosureGap(
                    code=GAP_TASK_REPO_MISSING,
                    entry=f"task:{task_id}",
                    detail=f"任务 {task_id} 属于仓库 {repo_id}，但该仓库未选中",
                    hint=f"请一并勾选仓库 {repo_id}，或取消勾选该任务",
                )
            )
        for mirror_id in _mirror_ids(task):
            if mirror_id not in repo_set:
                gaps.append(
                    ClosureGap(
                        code=GAP_TASK_MIRROR_MISSING,
                        entry=f"task:{task_id}",
                        detail=f"任务 {task_id} 的镜像仓 {mirror_id} 未选中（该引用无外键，导入期不会报错）",
                        hint=f"请一并勾选镜像仓 {mirror_id}，或先在源机解除该镜像关系",
                    )
                )

    # G2：凭据组的密钥源就是该仓库的密码文件，仓库不在 → 密文解不开。
    for group in cred_groups:
        if group not in repo_set:
            gaps.append(
                ClosureGap(
                    code=GAP_CRED_GROUP_NOT_SELECTED,
                    entry=f"cred_group:{group}",
                    detail=f"凭据组 {group} 用仓库 {group} 的密码文件加密，但该仓库未选中",
                    hint=f"请一并勾选仓库 {group}（勾仓库会自带其凭据组），或取消该凭据组",
                )
            )

    # G4：conf 随包 = remote 定义随包；否则问注入的探测器（None 即跳过）。
    if not conf_included and remote_reachable is not None:
        for repo_id in repo_ids:
            remote = _remote_name(str(repo_by_id[repo_id].get("url") or ""))
            if remote is None:
                continue
            if not remote_reachable(remote):
                gaps.append(
                    ClosureGap(
                        code=GAP_RCLONE_REMOTE_UNREACHABLE,
                        entry=f"repo:{repo_id}",
                        detail=f"仓库 {repo_id} 指向 rclone 远端 {remote}，目标机当前没有该远端配置",
                        hint="请勾选「rclone 配置」随包带上，或先在目标机补齐该远端",
                    )
                )

    return ClosurePlan(
        repo_ids=tuple(repo_ids),
        task_ids=tuple(task_ids),
        config_keys=tuple(config_keys),
        cred_groups=tuple(cred_groups),
        passfile_owners=tuple(passfile_owners),
        auto_included=tuple(auto),
        gaps=tuple(gaps),
    )


def assert_closure_closed(plan: ClosurePlan, *, message: str | None = None) -> None:
    """闭包不闭合即抛 422（``SITE_PACK_INVALID`` + ``data.missing``）。

    不做「自动带入缺失条目」：那会让「勾了 3 条、实际写了 5 条」成为默认行为，与
    「选择集内写入」冲突。缺什么摊开、由用户显式补勾，才能保证「勾了什么 = 动了什么」。

    Raises:
        SitePackInvalidError: 任一断链存在（此时**任何数据都未写入**）。
    """
    if plan.ok:
        return

    # 延迟导入：`app.errors` 依赖 `app.constants`，且本模块要被服务/仓储/路由三处引用，
    # 模块级导入会把「错误模型」拖进纯函数层的依赖面。
    from app.errors import SitePackInvalidError

    listed = "；".join(f"{gap.entry}：{gap.detail}" for gap in plan.gaps[:5])
    raise SitePackInvalidError(
        message or f"所选条目缺少必需依赖，导入已中止（未写入任何数据）：{listed}",
        data=plan.missing_payload(),
    )


# ---------------------------------------------------------------- 内部：索引与解析


def _index_pack(
    state: Mapping[str, Any],
) -> tuple[dict[str, Mapping[str, Any]], dict[int, Mapping[str, Any]], list[str], frozenset[str]]:
    """把载荷索引成四张查找表（一次遍历，避免在每个校验点重复扫）。"""
    repos: dict[str, Mapping[str, Any]] = {}
    for row in state.get("repos") or ():
        repo_id = str(row.get("id") or "")
        if repo_id:
            repos[repo_id] = row

    tasks: dict[int, Mapping[str, Any]] = {}
    for row in state.get("tasks") or ():
        try:
            tasks[int(row["id"])] = row
        except (KeyError, TypeError, ValueError):
            continue

    config_keys = [str(row.get("key")) for row in (state.get("config") or ()) if row.get("key")]
    passfiles = {str(row.get("repo_id")) for row in (state.get("passfiles") or ()) if row.get("repo_id")}
    return repos, tasks, config_keys, frozenset(passfiles)


def _select_repos(
    selection: Mapping[str, Any] | None,
    repo_by_id: Mapping[str, Mapping[str, Any]],
    gaps: list[ClosureGap],
) -> list[str]:
    """仓库选择：``None`` = 全选；显式集合逐个核对「包内有没有」。"""
    chosen = _chosen(selection, "repos")
    if chosen is None:
        return sorted(repo_by_id)
    kept: list[str] = []
    for repo_id in sorted(chosen):
        if repo_id not in repo_by_id:
            gaps.append(_not_in_pack(f"repo:{repo_id}", f"备份包内没有仓库 {repo_id}"))
            continue
        kept.append(repo_id)
    return kept


def _select_tasks(
    selection: Mapping[str, Any] | None,
    task_by_id: Mapping[int, Mapping[str, Any]],
    gaps: list[ClosureGap],
) -> list[int]:
    """任务选择：id 按整数归一；包内不存在的 id 单独报，不静默丢弃。"""
    chosen = _chosen(selection, "tasks")
    if chosen is None:
        return sorted(task_by_id)
    kept: list[int] = []
    for raw in sorted(chosen):
        try:
            task_id = int(raw)
        except (TypeError, ValueError):
            gaps.append(_not_in_pack(f"task:{raw}", f"任务标识 {raw!r} 不是合法 id", "请重新预检后按包内 id 勾选"))
            continue
        if task_id not in task_by_id:
            gaps.append(_not_in_pack(f"task:{task_id}", f"备份包内没有任务 {task_id}"))
            continue
        kept.append(task_id)
    return kept


def _select_config_keys(
    selection: Mapping[str, Any] | None,
    pack_config_keys: Iterable[str],
    gaps: list[ClosureGap],
) -> list[str]:
    """非敏感配置键：全选时只收非敏感键；显式选择时敏感键单独报（须走凭据组）。"""
    available = list(pack_config_keys)
    chosen = _chosen(selection, "config")
    if chosen is None:
        # 排序而非保留载荷原序：同一份载荷两次解析必须得到同一个 tuple（可比对）。
        return sorted(key for key in available if not _is_sensitive(key))
    kept: list[str] = []
    for key in sorted(chosen):
        if _is_sensitive(key):
            gaps.append(
                ClosureGap(
                    code=GAP_CONFIG_SENSITIVE,
                    entry=f"config:{key}",
                    detail="敏感配置键不能逐条选择（键名本身会暴露配过哪些凭据）",
                    hint=f"请改为勾选凭据组 {_owner(key)}，由其整体带入",
                )
            )
            continue
        if key not in available:
            gaps.append(_not_in_pack(f"config:{key}", f"备份包内没有配置项 {key}"))
            continue
        kept.append(key)
    return kept


def _select_cred_groups(
    selection: Mapping[str, Any] | None,
    pack_config_keys: Iterable[str],
    gaps: list[ClosureGap],
) -> list[str]:
    """凭据组（密钥源 owner）：全选时取包里敏感键涉及的全部 owner。"""
    chosen = _chosen(selection, "cred_groups")
    if chosen is None:
        owners = {_owner(str(key)) for key in pack_config_keys if _is_sensitive(str(key))}
        return sorted(owners)
    return sorted(chosen)


def _chosen(selection: Mapping[str, Any] | None, key: str) -> frozenset[str] | None:
    """取某一段的选择集：``None``（或键缺失）= 全选。"""
    if selection is None:
        return None
    raw = selection.get(key)
    if raw is None:
        return None
    return frozenset(str(item) for item in raw)


def _not_in_pack(entry: str, detail: str, hint: str | None = None) -> ClosureGap:
    """统一构造「包内不存在」的缺口（导入 ⊆ 导出，越界即拒）。"""
    return ClosureGap(
        code=GAP_ENTRY_NOT_IN_PACK,
        entry=entry,
        detail=detail,
        hint=hint or _HINT_RECHECK,
    )


def _mirror_ids(task: Mapping[str, Any]) -> tuple[str, ...]:
    """``mirror_repo_ids`` 是 JSON 文本列（无外键）：解析失败按「未配置」处理。

    与 ``services/job_runner.py`` 的运行期口径一致（坏 JSON 不阻断任务），这里是
    **导入前**的校验，故只做「能解析就查、解析不了就不查」的保守判断。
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
    """``rclone:<remote>:<path>`` → ``remote``；非 rclone 地址返回 ``None``。"""
    if not url.startswith(_RCLONE_URL_PREFIX):
        return None
    return url[len(_RCLONE_URL_PREFIX) :].split(":", 1)[0].strip()


def _owner(key: str) -> str:
    """配置键的密钥源（延迟导入：唯一判定出口在 ``services/crypto.py``）。"""
    from app.services.crypto import owner_of

    return owner_of(key)


def _is_sensitive(key: str) -> bool:
    """敏感键判定（同上：唯一定义点在 ``services/crypto.py``，不手抄前缀）。"""
    from app.services.crypto import is_sensitive

    return is_sensitive(key)
