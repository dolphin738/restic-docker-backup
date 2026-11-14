"""备份源路由：E05 目录浏览 + E31 首备 dry-run 预览 + E32 内置排除集只读暴露。

- E05/E31（PRD 页 5 / US-B2 / R-006 确认门）：所有路径先经 :class:`PathMapper` 白名单校验
  （方案 §6 注入防护），越界返回 400 ``PATH_OUT_OF_PREFIX``。
  **入参语义修订（团队裁决，文档 §5.1 E05 待同步）**：``path`` / ``sources`` 收**展示路径**
  （``/etc/nginx``），服务端经 :meth:`PathMapper.to_snapshot` 还原为容器路径后再校验——
  响应侧只回 ``display_path``，若入参也收容器路径，前端唯一能拿到容器路径的方式就是自己拼
  ``/sources``，与"前端不存不拼 /sources"硬约束冲突。**兼容旧形态**：已带备份源根前缀
  （``/sources``）的入参原样接受，文档示例字面不失效（A0 收敛后只有一种前缀）；
- E32（PRD 备份源页"内置排除集（强制生效）"只读展示）：结果直接取 :class:`ExclusionRules`，
  **前端不得自行复制一份规则**（D8 单一事实来源），故本端点与主理人裁决一致提前到 P1；
  ``items``/``core`` 为容器前缀形态（wire 兼容），``display_items``/``display_core`` 为
  剥前缀后的展示形态（前端优先用后者）。
"""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Depends, Query, Request

from app.auth.dependencies import require_bootstrap_done, require_session
from app.auth.session import SessionContext
from app.constants import SOURCE_BROWSE_DEFAULT_LIMIT, SOURCE_BROWSE_MAX_LIMIT
from app.db.repositories.repo_repo import ReposRepo
from app.dependencies import current_repo_id
from app.exclusions import ExclusionRules, normalize_user_excludes
from app.routers.fs import _mount_points as read_mount_points
from app.schemas.api_schemas import (
    DryRunRequest,
    DryRunResponse,
    ExclusionsResponse,
    SourceBrowseResponse,
    SourceItem,
)
from app.services.deploy_mode import host_deny_prefixes
from app.services.dir_scan import cursor_index, encode_cursor, scan_dir_async
from app.services.dry_run import DryRunInput, run_dry_run
from app.services.exclude_spec import (
    assemble_excludes,
    flatten_exclude_spec,
    spec_from_wire,
)
from app.services.parser import OutputParser
from app.services.path_mapper import (
    PathMapper,
    browse_allowed_prefixes,
    source_allowed_prefixes,
    to_container_path,
)
from app.services.restic import ResticCmd
from app.settings import Settings

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["sources"])

_PROTECTED = [Depends(require_session), Depends(require_bootstrap_done)]


@router.get(
    "/sources",
    response_model=SourceBrowseResponse,
    summary="E05 备份源目录浏览",
    dependencies=_PROTECTED,
)
async def browse_sources(
    request: Request,
    path: str | None = Query(
        default=None,
        description="展示路径（如 /etc/nginx）；缺省为模式根；兼容旧示例的 /sources 容器路径形态",
    ),
    cursor: str | None = Query(default=None, description="上一页末条目的不透明游标"),
    limit: int = Query(default=SOURCE_BROWSE_DEFAULT_LIMIT, ge=1, le=SOURCE_BROWSE_MAX_LIMIT),
    session: SessionContext = Depends(require_session),
) -> SourceBrowseResponse:
    """浏览可备份目录：返回条目名/类型与**剥掉前缀**的展示路径。

    入参 ``path`` 收**展示路径**（服务端 ``to_snapshot`` 还原，见模块 docstring 语义修订说明）；
    缺省为当前模式根。

    错误：400 PATH_OUT_OF_PREFIX（越界）/ 404（不存在）/ 403（无读权限）。
    """
    del session
    settings = request.app.state.settings
    mapper: PathMapper = request.app.state.path_mapper
    container_path = (
        to_container_path(mapper, path, allowed_prefixes=browse_allowed_prefixes(settings))
        if path
        else mapper.validate(settings.browse_root, allowed_prefixes=browse_allowed_prefixes(settings))
    )

    entries = await scan_dir_async(container_path)
    # 挂载点集合（与 E33 同源）：任意层级的条目都可据此标 is_mountpoint，根目录再派生快跳列表
    mount_targets = await asyncio.to_thread(read_mount_points)
    start_index = cursor_index(entries, cursor)

    window = entries[start_index : start_index + limit]
    items = [
        SourceItem(
            name=name,
            type=kind,
            display_path=mapper.to_display(f"{container_path.rstrip('/')}/{name}"),
            is_mountpoint=f"{container_path.rstrip('/')}/{name}" in mount_targets,
        )
        for name, kind in window
    ]
    has_more = start_index + limit < len(entries)
    next_cursor = encode_cursor(window[-1][0]) if (has_more and window) else None
    mounts = _source_mounts(container_path, settings, mapper, mount_targets)
    return SourceBrowseResponse(
        path=mapper.to_display(container_path), items=items, mounts=mounts, next_cursor=next_cursor
    )


def _source_mounts(
    container_path: str,
    settings: Settings,
    mapper: PathMapper,
    mount_targets: set[str],
) -> list[str]:
    """根目录请求时返回挂载点快跳（展示形态，设计方案 §3.4）。

    ``mount_targets`` 为 :func:`app.routers.fs._mount_points` 的原始结果（/proc/mounts
    解析 + 伪目录/数据卷过滤），按当前源根过滤（只保留源根内挂载点），并剔除 deny 前缀——
    host 模式下仓库存储位置与应用数据目录虽在 ``/`` 下，但**不是可备份面**，不应出现在快跳里。
    """
    if container_path != settings.browse_root:
        return []
    root = (settings.browse_root or "").rstrip("/")
    denies = host_deny_prefixes(settings)
    out: list[str] = []
    for target in sorted(mount_targets):
        if root and not (target == root or target.startswith(root + "/")):
            continue
        if any(target == deny or target.startswith(deny + "/") for deny in denies):
            continue
        out.append(mapper.to_display(target))
    return out


@router.get(
    "/exclusions",
    response_model=ExclusionsResponse,
    summary="E32 内置排除集（只读）",
    dependencies=_PROTECTED,
)
async def list_exclusions(
    request: Request,
    session: SessionContext = Depends(require_session),
) -> ExclusionsResponse:
    """返回内置排除集（强制生效，UI 可追加不可删减）。

    数据来源是 :class:`ExclusionRules` 本身，避免前端复制一份规则造成 D8 双写漂移。
    A0 模式收敛后只有一种运行形态，不再有 ``mode`` 入参。
    """
    del session
    settings = request.app.state.settings
    rules: ExclusionRules = request.app.state.exclusions or ExclusionRules(settings)
    items = rules.built_in()
    core = rules.core()
    mapper: PathMapper = request.app.state.path_mapper
    return ExclusionsResponse(
        items=items,
        core=core,
        display_items=[mapper.to_display(item) for item in items],
        display_core=[mapper.to_display(item) for item in core],
        total=len(items),
    )


@router.post(
    "/sources/dry-run",
    response_model=DryRunResponse,
    summary="E31 首备扫描范围预览",
    dependencies=_PROTECTED,
)
async def dry_run(
    payload: DryRunRequest,
    request: Request,
    repo_id: str = Depends(current_repo_id),
    session: SessionContext = Depends(require_session),
) -> DryRunResponse:
    """``restic backup --dry-run --json --verbose`` 流式预览扫描范围。

    入参 ``sources`` 收**展示路径**（服务端 ``to_snapshot`` 还原，见模块 docstring 语义修订说明）；
    ``excludes`` 同为展示形态/纯 glob 模式，经 :func:`normalize_user_excludes` 三分类归一为
    容器形态后再与内置集叠加（否则预览里用户排除不生效）。
    命中 proc/sys/dev/run/docker/lost+found 类目录名时置黄色 ``warnings``（**不拦截**，
    方案 §3.2 四层防线第三层）；预览有超时与条目上限，超出置 ``truncated``。
    """
    del session
    settings = request.app.state.settings
    mapper: PathMapper = request.app.state.path_mapper
    restic: ResticCmd = request.app.state.restic
    parser: OutputParser = request.app.state.parser

    sources = tuple(
        to_container_path(mapper, item, allowed_prefixes=source_allowed_prefixes(settings))
        for item in payload.sources
    )
    # 批次②：payload 带 spec（向导未保存改动）时按 spec 展平，与真实备份同口径；
    # 否则回落扁平 excludes（旧行为）。
    if payload.exclude_spec:
        flat = flatten_exclude_spec(spec_from_wire(payload.exclude_spec), mapper)
        # A 裁决（owner 2026-10-24）：内置集排**队尾**（后命中者赢 → 真强制）。
        excludes = assemble_excludes(flat.excludes, ExclusionRules(settings).built_in())
        iexcludes, larger_than = flat.iexcludes, flat.larger_than
        if_present, caches = flat.if_present, flat.caches
    else:
        user_excludes = normalize_user_excludes(
            list(payload.excludes), mapper, source_prefixes=source_allowed_prefixes(settings)
        )
        excludes = assemble_excludes(user_excludes, ExclusionRules(settings).built_in())
        iexcludes, larger_than = (), None
        if_present, caches = (), False
    repos_repo: ReposRepo = request.app.state.repos_repo
    repo = await repos_repo.get(repo_id)
    repo_url = (repo.url if repo is not None else None) or ""

    return await run_dry_run(
        DryRunInput(
            sources=sources,
            excludes=tuple(excludes),
            iexcludes=tuple(iexcludes),
            exclude_larger_than=larger_than,
            exclude_if_present=tuple(if_present),
            exclude_caches=caches,
            warning_sources=tuple(payload.sources),
            one_file_system=True,
            log_prefix="dryrun",
            repo_id=repo_id,
            repo_url=repo_url,
        ),
        mapper=mapper,
        restic=restic,
        parser=parser,
        on_timeout=lambda: logger.warning("备份源预览超时：%s", sources),
    )
