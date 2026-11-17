"""restic 仓库 URL 协议前缀 → 仓库类型派生（纯函数，类型分类单一实现点）。

历史上此表寄生在带 DB 的 db/repositories/repo_repo.py，上层想复用类型分类
就要牵连仓储模块。A3（2026-11-17 owner 确认）把它抽到零 DB 的 utils 层；
repo_repo 再导出保持既有导入点（测试 / Repo.type property）不变。

注意：这是类型分类（未知前缀回落 local），与 URL 语法门（repos_shared.
validate_repo_url_syntax：按 Q20 裁定只校验 sftp/azure/gs/rest，其余放行）职责不同，
前者不是后者的替代。gs:→gcs 是 restic 历史命名，无法从枚举名推导，故显式登记。
与 schemas.enums.RepoType（类型名值集）也是不同概念：本表是「前缀→类型」映射。
"""

from __future__ import annotations

from app.schemas.enums import RepoType

__all__ = ["REPO_URL_PREFIXES", "derive_repo_type"]

# 依据 restic 0.19.1 各后端 ParseConfig 的官方前缀逐一登记（s3:/b2:/sftp:/azure:
# /gs:/rest:/rclone:；gcs 的 restic 前缀是 gs:，历史命名）。
REPO_URL_PREFIXES: tuple[tuple[str, RepoType], ...] = (
    ("s3:", RepoType.S3),
    ("b2:", RepoType.B2),
    ("sftp:", RepoType.SFTP),
    ("azure:", RepoType.AZURE),
    ("gs:", RepoType.GCS),
    ("rest:", RepoType.REST),
    ("rclone:", RepoType.RCLONE),
)


def derive_repo_type(url: str | None) -> str:
    """按仓库地址的协议前缀推导仓库类型（空地址或本地路径回落 local）。

    大小写 / 首尾空白不敏感（restic 侧同样如此解析前缀）。返回 RepoType 的字符串值。
    """
    lowered = (url or "").strip().lower()
    for prefix, repo_type in REPO_URL_PREFIXES:
        if lowered.startswith(prefix):
            return str(repo_type)
    return str(RepoType.LOCAL)
