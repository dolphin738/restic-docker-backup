"""PathMapper（§7.3，R-005）：`/sources` 前缀 ↔ 原路径语义的唯一实现点（A0 收敛后唯一形态）。

UI 全程展示**剥掉前缀**的原路径（`/etc/nginx`），存储层恒带容器前缀（`/sources/etc/nginx`）；
所有进入 restic 命令或文件系统访问的容器路径必须先过 :meth:`PathMapper.validate`。
"""

from __future__ import annotations

import os
import posixpath
from pathlib import Path

from app.errors import PathOutOfPrefixError
from app.services.deploy_mode import host_deny_prefixes
from app.settings import Settings, get_settings


class PathValidationError(PathOutOfPrefixError):
    """PathMapper 抛出的路径越界错误（§7.3 命名），语义等价 400 ``PATH_OUT_OF_PREFIX``。"""


class PathMapper:
    """容器路径 ↔ 展示路径的双向映射 + 白名单校验。"""

    def __init__(self, settings: Settings | None = None) -> None:
        """构造映射器。

        Args:
            settings: 运行期配置；缺省取进程单例（决定了当前模式前缀）。
        """
        self._settings = settings or get_settings()

    @property
    def PREFIX(self) -> str:  # noqa: N802 - 与 §7.3 签名保持一致
        """备份源根前缀（由部署形态派生，见 :func:`source_allowed_prefixes`）。"""
        return source_allowed_prefixes(self._settings)[0]

    def to_snapshot(self, display_path: str) -> str:
        """展示路径 → 快照内存储路径（``/etc/nginx`` → ``/sources/etc/nginx``）。

        Args:
            display_path: UI 侧原路径语义。

        Returns:
            带容器前缀的规范化路径。
        """
        normalized = self._normalize(display_path)
        prefix = self.PREFIX
        if prefix == "/":
            # host 模式：浏览根即 /，展示形态与容器形态同一（无前缀可叠加）
            return normalized
        if normalized == prefix or normalized.startswith(prefix + "/"):
            return normalized
        if normalized == "/":
            return prefix
        return posixpath.join(prefix, normalized.lstrip("/"))

    def to_display(self, stored_path: str) -> str:
        """快照内存储路径 → 展示路径（``/sources/etc/nginx`` → ``/etc/nginx``）。

        Args:
            stored_path: 带容器前缀的路径。

        Returns:
            剥掉前缀后的原路径语义；不带前缀时原样返回（已是展示形态）。
        """
        if not stored_path:
            return ""
        normalized = self._normalize(stored_path)
        prefix = self._settings.browse_root
        if prefix == "/":
            # host 模式：无前缀可剥，存储形态即展示形态
            return normalized
        if normalized == prefix:
            return "/"
        if normalized.startswith(prefix + "/"):
            return normalized[len(prefix):] or "/"
        return normalized

    def validate(
        self,
        path: str,
        *,
        allowed_prefixes: tuple[str, ...] | None = None,
        deny_prefixes: tuple[str, ...] | None = None,
    ) -> str:
        """规范化路径并校验其落在白名单前缀内（方案 §6 注入防护）+ deny 边界。

        Args:
            path: 待校验路径（容器内绝对路径）。
            allowed_prefixes: 允许的前缀集合；缺省为「备份源根 + 恢复根」——
                两者**均派生于当前部署形态**（设计方案 §3.2），不写死 ``/sources``，
                否则 host 模式下 UI 可选路径与后端接受写入的路径会不一致。
            deny_prefixes: 拒绝前缀集合（仅对**备份源根**下的路径生效）；缺省取
                :func:`app.services.deploy_mode.host_deny_prefixes`。host 模式用于禁止
                把仓库自身存储位置 / 应用数据目录选作备份源（防递归备份、防泄露）。

        Returns:
            规范化后的安全路径。

        Raises:
            PathValidationError: 路径为空、含非法字符、越出白名单前缀，或（源根下）
                落在 deny 区域内（400）。
        """
        normalized = self._normalize(path)
        prefixes = (
            allowed_prefixes
            if allowed_prefixes is not None
            else (self._settings.browse_root, self._settings.restore_root)
        )
        matched: str | None = None
        for prefix in prefixes:
            if self._is_under(normalized, prefix):
                matched = prefix
                break
        if matched is None:
            raise PathValidationError(
                f"路径 {path!r} 不在允许的前缀范围内（{', '.join(prefixes)}）",
                data={"path": path, "allowed_prefixes": list(prefixes)},
            )
        if matched == self._settings.browse_root:
            # deny 边界（设计方案 §3.3）：host 模式浏览根为 "/"，安全边界由 deny 承担——
            # 仓库自身存储位置（防递归备份）与应用数据目录（DB / 密码文件）不可作为备份源。
            # 仅对**备份源根**生效：恢复目标（/restore）与快照内路径不受影响。
            denies = (
                deny_prefixes
                if deny_prefixes is not None
                else host_deny_prefixes(self._settings)
            )
            for deny in denies:
                if self._is_under(normalized, deny):
                    raise PathValidationError(
                        f"路径 {path!r} 落在受保护区域内（{deny}）："
                        "仓库存储位置与应用数据目录不可作为备份源或恢复目标",
                        data={"path": path, "denied_prefix": deny},
                    )
        return normalized

    @staticmethod
    def _is_under(normalized: str, prefix: str) -> bool:
        """判断规范化绝对路径是否落在 ``prefix`` 之内。

        ``prefix == "/"``（host 模式浏览根）不能用 ``startswith("//")`` 判定——任何正常
        路径都不匹配 ``//``——改为「是绝对路径即命中」，覆盖全部绝对路径。
        """
        if prefix == "/":
            return normalized.startswith("/")
        return normalized == prefix or normalized.startswith(prefix + "/")

    @staticmethod
    def _normalize(path: str) -> str:
        """POSIX 规范化：折叠 ``..``、``.`` 与重复斜杠，并拒绝空值与 NUL。

        Args:
            path: 原始路径。

        Returns:
            规范化绝对路径。

        Raises:
            PathValidationError: 路径为空、含 NUL 或相对路径无法归一化。
        """
        if not path or not path.strip():
            raise PathValidationError("路径不能为空")
        if "\x00" in path:
            raise PathValidationError("路径含非法字符")
        candidate = path.strip()
        if not candidate.startswith("/"):
            candidate = "/" + candidate
        # normpath 会把 /sources/../etc 折叠为 /etc，随后由前缀校验拦下（防目录穿越）
        normalized = posixpath.normpath(candidate)
        if not normalized.startswith("/"):
            raise PathValidationError(f"路径 {path!r} 无法解析为绝对路径")
        return normalized


def source_allowed_prefixes(settings: Settings | None = None) -> tuple[str, ...]:
    """备份源**生效白名单**（设计方案 §3.2：由 browse_root 单一派生）。

    取代原先硬编码的 ``SOURCE_ALLOWED_PREFIXES`` 常量——host 模式下浏览根是 ``/``，
    可备份面随之放开，安全边界由 deny 前缀承担（方案 §3.1 原则）。

    Args:
        settings: 运行期配置；缺省取进程单例。

    Returns:
        单元素前缀元组（``("/sources",)`` 或 ``("/",)``）。
    """
    return ((settings or get_settings()).browse_root,)


def restore_allowed_prefixes(settings: Settings | None = None) -> tuple[str, ...]:
    """恢复目标**生效白名单**（时间戳子目录流，E19/E20 共用；owner 2026-10-25 裁决 Q1=A）。

    与备份源同源的派生纪律（方案 §3.2「UI 可选路径与后端接受写入的路径同源」）：

    - docker：``(settings.restore_root,)``（= ``/restore``，专用可写挂载点）；
    - host：``(settings.browse_root,)``（= ``/``，真实文件系统）——此时快照里存的就是
      主机绝对路径，恢复到主机任意可写目录才有意义；安全边界由 deny 前缀承担
      （``PathMapper.validate`` 对 browse_root 命中时强制检查 ``host_deny_prefixes``）。

    Args:
        settings: 运行期配置；缺省取进程单例。

    Returns:
        单元素前缀元组（docker ``("/restore",)`` / host ``("/",)``）。
    """
    resolved = settings or get_settings()
    if resolved.browse_root == "/":
        return (resolved.browse_root,)
    return (resolved.restore_root,)


def inplace_restore_allowed_prefixes(settings: Settings | None = None) -> tuple[str, ...]:
    """原位恢复目标**生效白名单**：写回的是快照内路径 → 与备份源白名单同源。

    docker → ``("/sources",)``；host → ``("/",)``（owner 2026-10-25 裁决 Q1=A）。
    历史注释「与部署形态无关，故保持固定值」已被取证推翻：host 模式快照存的是主机
    绝对路径（如 ``/srv/data``），固定 ``/sources`` 会让合法原位恢复直接 400。

    Args:
        settings: 运行期配置；缺省取进程单例。

    Returns:
        单元素前缀元组（与 :func:`source_allowed_prefixes` 同值）。
    """
    return source_allowed_prefixes(settings)


def browse_allowed_prefixes(settings: Settings | None = None) -> tuple[str, ...]:
    """E05/E33 浏览允许的前缀：与备份源同源（见 :func:`source_allowed_prefixes`）。"""
    return source_allowed_prefixes(settings)


# ---------------------------------------------------------------- Q1-B 备份输出目录


def backup_output_allowed_prefixes(settings: Settings | None = None) -> tuple[str, ...]:
    """第二轮 Q1-B：全站备份输出目录白名单前缀（由部署形态派生，S1 单一事实源）。

    docker -> (settings.data_dir, settings.sources_root)：数据卷 + 已挂载的备份源卷
              （/sources，owner 2026-11-21 裁决放宽）均可作持久化输出；
    host   -> (settings.browse_root,) = ("/",)：进程可见主机整棵文件系统，
             安全边界由 host_deny_prefixes 承担（仓库/应用数据/密码文件目录
             不可作为输出，与备份源同一口径）。

    本函数不出现任何路径字面量——全部从 settings / deploy_mode 派生。
    """
    resolved = settings or get_settings()
    if resolved.browse_root == "/":
        return (resolved.browse_root,)
    return (resolved.data_dir, resolved.sources_root)


def validate_backup_output_dir(raw: str, settings: Settings | None = None) -> str:
    r"""校验 E07 写入的 site.backup_output_dir，返回规范化绝对路径。

    规范化用平台原生 os.path（Windows 开发机上 data_dir 可能是盘符路径，
    posixpath 会把 C:\... 误判为相对路径）；前缀与 deny 全派生，无字面量。

    Raises:
        PathValidationError: 空值 / 越出白名单 / 落在 host deny 前缀内。
    """
    resolved = settings or get_settings()
    if not raw or not raw.strip():
        raise PathValidationError("备份输出目录不能为空")
    candidate = Path(os.path.abspath(os.path.normpath(os.path.expanduser(raw.strip()))))
    prefixes = backup_output_allowed_prefixes(resolved)
    matched: str | None = None
    for prefix in prefixes:
        # 与 candidate 同样经 abspath：POSIX 前缀（如 /sources）在 Windows 开发机上
        # 才不会被 normpath 留成盘符相对路径而与 candidate 的盘符绝对路径失配。
        root = Path(os.path.abspath(os.path.normpath(prefix)))
        if candidate == root or root in candidate.parents:
            matched = prefix
            break
    if matched is None:
        raise PathValidationError(
            f"备份输出目录 {raw!r} 不在允许的前缀范围内（{', '.join(prefixes)}）",
            data={"path": raw, "allowed_prefixes": list(prefixes)},
        )
    if matched == resolved.browse_root:
        for deny in host_deny_prefixes(resolved):
            deny_path = Path(os.path.normpath(deny))
            if candidate == deny_path or deny_path in candidate.parents:
                raise PathValidationError(
                    f"备份输出目录 {raw!r} 落在受保护区域内（{deny}）",
                    data={"path": raw, "denied_prefix": deny},
                )
    return str(candidate)


def to_container_path(
    mapper: PathMapper,
    raw: str,
    *,
    allowed_prefixes: tuple[str, ...],
) -> str:
    """把客户端路径入参还原为容器内路径（展示形态 / 旧容器形态双兼容）。

    E05 目录浏览、E31 首备预览、E36 任务预览共用此实现：新契约收**展示路径**
    （如 ``/etc/nginx``）经 ``to_snapshot`` 还原；兼容入参已带当前模式根前缀的
    旧容器形态时原样通过校验。两种形态都越出白名单则抛
    :class:`PathOutOfPrefixError`（路由层映射 400）。

    Args:
        mapper: 路径映射器。
        raw: 客户端入参（展示路径或旧形态容器路径）。
        allowed_prefixes: 允许的容器前缀白名单（由部署形态派生，勿硬编码）。

    Returns:
        规范化且通过白名单校验的容器内路径。

    Raises:
        PathOutOfPrefixError: 两种形态都越出白名单。
    """
    try:
        return mapper.validate(raw, allowed_prefixes=allowed_prefixes)
    except PathOutOfPrefixError:
        return mapper.validate(mapper.to_snapshot(raw), allowed_prefixes=allowed_prefixes)
