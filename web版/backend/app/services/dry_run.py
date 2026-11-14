"""dry-run 预览的共享核心（E31 首备预览 / E36 任务预览）。

两个端点各自持有**领域性**差异：请求输入解析、任务/仓库守卫、排除规则回落语义、
单文件系统开关取值、成功后清除首跑门。本模块只吃**不变核心**：参数白名单组装 →
命令构建 → 逐行解析 → 进程消费（超时/终止/临时日志）→ 错误与截断映射 → 响应对象，
以及两个与预览展示相关的小助手。

纪律：
- 本模块不得出现任何文件系统前缀字面量（S1/A2 扫描不豁免 services/）；
  前缀一律由调用方经部署形态派生函数取得后传入；
- 不改 API 契约、错误码、审计动作、路径接受集合；
- 内置排除集仍由调用方就地构造（不切全局单例，那是行为变更）。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from app.constants import (
    DRY_RUN_MAX_ITEMS,
    DRY_RUN_TIMEOUT_SECONDS,
    PSEUDO_FS_NAMES,
)
from app.schemas.api_schemas import DryRunItem, DryRunResponse, DryRunWarning
from app.services.parser import FileRecord, OutputParser
from app.services.path_mapper import PathMapper
from app.services.restic import ResticCmd, WhitelistArgs


@dataclass(frozen=True)
class DryRunInput:
    """已解析输入：两个端点把自己的请求/存量值归一成这个形状后交给共享核心。"""

    # 已过白名单校验的容器内路径
    sources: tuple[str, ...]
    # 已展平/组装好的排除参数
    excludes: tuple[str, ...]
    iexcludes: tuple[str, ...]
    exclude_larger_than: str | None
    exclude_if_present: tuple[str, ...]
    exclude_caches: bool
    # 原始来源入参（未经 to_container_path 还原，用于伪文件系统警告循环；
    # 注意：不是 TaskOut.display_sources 那种展示派生值，勿混用）
    warning_sources: tuple[str, ...]
    # 结构性差异：E31 恒 True，E36 取任务存量值
    one_file_system: bool
    # 仅影响 consume 内部用完即删的临时日志文件名
    log_prefix: str
    repo_id: str
    repo_url: str


async def run_dry_run(
    inp: DryRunInput,
    *,
    mapper: PathMapper,
    restic: ResticCmd,
    parser: OutputParser,
    on_timeout: Callable[[], None] | None = None,
) -> DryRunResponse:
    """跑一次 dry-run 并把结果映射成响应对象；行为与拆分前逐字节一致。"""
    args = WhitelistArgs(
        targets=inp.sources,
        excludes=inp.excludes,
        iexcludes=inp.iexcludes,
        exclude_larger_than=inp.exclude_larger_than,
        exclude_if_present=inp.exclude_if_present,
        exclude_caches=inp.exclude_caches,
        json_output=True,
        dry_run=True,
        verbose=True,
        one_file_system=inp.one_file_system,
    )
    argv = restic.build("backup", args=args, env_extras=await restic.credential_extras(inp.repo_id))

    items: list[DryRunItem] = []
    warnings: list[DryRunWarning] = []
    truncated = False

    async def _on_line(line: str) -> bool:
        """逐行解析；达到条目上限时返回真值要求机制层停止读取。"""
        nonlocal truncated
        event = await asyncio.to_thread(parser.parse_line, line)
        if not isinstance(event, FileRecord):
            return False
        file_path = event.path
        if not file_path:
            # restic 会对目标根本身吐一条 item="" 的空记录；不是内容，不进预览条目
            return False
        items.append(
            DryRunItem(
                path=file_path,
                display_path=mapper.to_display(file_path),
                type=event.type,
                size=event.size,
            )
        )
        warning = pseudo_warning(file_path)
        if warning is not None:
            warnings.append(warning)
        if len(items) >= DRY_RUN_MAX_ITEMS:
            truncated = True
            return True
        return False

    result = await restic.consume(
        argv,
        repo_url=inp.repo_url,
        repo_id=inp.repo_id,
        timeout_seconds=DRY_RUN_TIMEOUT_SECONDS,
        on_line=_on_line,
        log_prefix=inp.log_prefix,
    )
    if result.stopped_early:
        truncated = True
    error: str | None = None
    if result.timed_out:
        truncated = True
        error = f"预览超时（>{DRY_RUN_TIMEOUT_SECONDS}s），结果不完整"
        if on_timeout is not None:
            on_timeout()

    if error is None and not truncated and result.exit_code != 0:
        error = f"restic 退出码 {result.exit_code}：仓库可能未初始化或凭据缺失"

    for source in inp.warning_sources:
        warning = pseudo_warning(source)
        if warning is not None:
            warnings.append(warning)

    return DryRunResponse(
        items=items,
        warnings=dedupe_warnings(warnings),
        truncated=truncated,
        error=error,
    )


def pseudo_warning(path: str) -> DryRunWarning | None:
    """命中伪文件系统目录名时生成黄色警告（不拦截）。"""
    parts = [part for part in path.split("/") if part]
    for part in parts:
        if part in PSEUDO_FS_NAMES:
            return DryRunWarning(type="pseudo_fs_name", path=path)
    return None


def dedupe_warnings(warnings: Sequence[DryRunWarning]) -> list[DryRunWarning]:
    """按路径去重警告（扫描过程同一目录可能被多次命中）。"""
    seen: set[str] = set()
    result: list[DryRunWarning] = []
    for warning in warnings:
        if warning.path in seen:
            continue
        seen.add(warning.path)
        result.append(warning)
    return result
