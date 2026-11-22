"""配置路由：E06 读取 / E07 写入 / E29 仓库测试连接 / E30 仓库状态（§4.3 键表）。

- 敏感项（``cred.*``）只回 ``has_value`` + ``source``，不回明文；
- ``source='env'`` 的键拒绝界面写入 → 409 ``ENV_OVERRIDDEN``（由 :class:`ConfigRepo` 保证）；
- ``passfile.status`` 为**只读派生**（密码文件是否存在），不落库（§4.3）；
- E29/E30 是**探测类**端点：失败不静默——原因文案由 :func:`failure_reason` 统一生成
  （锁残留 / 凭据缺失 / 仓库未初始化 / 网络不可达，§5.1 E29「禁止静默」）。
"""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Request

from app.auth.dependencies import require_session
from app.auth.session import SessionContext
from app.constants import (
    AUDIT_CONFIG_UPDATE,
    AUTO_UNLOCK_STALE_HOURS_MAX,
    AUTO_UNLOCK_STALE_HOURS_MIN,
    BEHAVIOR_AUTO_INIT_KEY,
    BEHAVIOR_AUTO_UNLOCK_KEY,
    BEHAVIOR_AUTO_UNLOCK_STALE_HOURS_KEY,
    BEHAVIOR_CHECK_ENABLED_KEY,
    BEHAVIOR_CHECK_SAMPLE_RATIO_KEY,
    BEHAVIOR_CHECK_SUBSET_DENOMINATOR_KEY,
    BEHAVIOR_MONTHLY_FULL_DAY_KEY,
    BEHAVIOR_MONTHLY_FULL_ENABLED_KEY,
    CHECK_SUBSET_DENOMINATOR_MAX,
    CHECK_SUBSET_DENOMINATOR_MIN,
    CRED_ENCRYPTION_KEY,
    DB_BUSY_TIMEOUT_MS_KEY,
    DB_BUSY_TIMEOUT_MS_MAX,
    DB_BUSY_TIMEOUT_MS_MIN,
    LOG_LEVEL_KEY,
    LOG_LEVELS,
    METRICS_TOKEN_KEY,
    MONTHLY_FULL_DAY_MAX,
    MONTHLY_FULL_DAY_MIN,
    RETENTION_AUDIT_ARCHIVE_DAYS_KEY,
    RETENTION_AUDIT_ARCHIVE_DIR_KEY,
    RETENTION_AUDIT_DAYS_KEY,
    RETENTION_JOBS_DAYS_KEY,
    RETENTION_REPO_ARCHIVE_DAYS_KEY,
    RETENTION_REPO_PASSFILE_DAYS_KEY,
    RETENTION_SITE_RESTORE_KEEP_COUNT_KEY,
    RETENTION_SITE_RESTORE_KEEP_COUNT_MAX,
    RETENTION_SITE_RESTORE_POINTS_DAYS_KEY,
    RETENTION_SITE_RESTORE_RUNS_DAYS_KEY,
    SITE_BACKUP_OUTPUT_DIR_KEY,
)
from app.db.repositories.config_repo import ConfigRepo
from app.errors import CredentialKeyUnavailableError, ValidationError
from app.routers.repos_shared import PROTECTED
from app.schemas.api_schemas import (
    ConfigItem,
    ConfigPatchRequest,
    ConfigResponse,
    OkResponse,
)
from app.services import site_restore
from app.services.config_hot_reload import apply_on_save as _apply_on_save  # A6 钩子编排单一出口
from app.services.crypto import EncryptionState
from app.services.env_sync import passfile_status
from app.services.metrics import hash_metrics_token
from app.services.path_mapper import PathValidationError, validate_backup_output_dir
from app.services.scheduler import TIMEZONE_KEY
from app.services.time_sync import NTP_BACKUP_KEY, NTP_PRIMARY_KEY, validate_ntp_server
from app.utils.time import is_valid_timezone

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["config"])

_PROTECTED = PROTECTED

# 键名形态白名单：小写字母开头，仅含小写字母/数字/点/下划线/连字符/星号（防污染键空间）
_KEY_PATTERN = re.compile(r"^[a-z][a-z0-9.*_-]{0,63}$")

# R-023：仓库单例键已迁 repos 表——E07 收到这些键时明确拒绝并指路（不静默忽略）
_RETIRED_REPO_PREFIXES: tuple[str, ...] = ("repo.",)

# 0/1 开关键（behavior.* 三开关；R-025：凭据加密开关）
_BOOL_KEYS: frozenset[str] = frozenset(
    {
        BEHAVIOR_AUTO_INIT_KEY,
        BEHAVIOR_AUTO_UNLOCK_KEY,
        BEHAVIOR_CHECK_ENABLED_KEY,
        BEHAVIOR_MONTHLY_FULL_ENABLED_KEY,
        CRED_ENCRYPTION_KEY,
    }
)


@router.get(
    "/config",
    response_model=ConfigResponse,
    summary="E06 读取配置",
    dependencies=_PROTECTED,
)
async def get_config(
    request: Request,
    session: SessionContext = Depends(require_session),
) -> ConfigResponse:
    """返回全部配置项（敏感项脱敏）与仓库密码文件挂载状态。"""
    del session
    settings = request.app.state.settings
    repo = request.app.state.config_repo
    rows = await repo.list_all()
    items = [ConfigItem(**repo.mask(row)) for row in rows]
    return ConfigResponse(items=items, passfile_status=passfile_status(settings))


@router.put(
    "/config",
    response_model=OkResponse,
    summary="E07 写入配置",
    dependencies=_PROTECTED,
)
async def put_config(
    payload: ConfigPatchRequest,
    request: Request,
    session: SessionContext = Depends(require_session),
) -> OkResponse:
    """批量写入配置项；命中 env 覆盖键时整体拒绝（409 ENV_OVERRIDDEN，不产生部分写入）。

    R-025：patch 含 ``security.cred_encryption`` 时单独处理开关（先迁移后落键 /
    先落键后迁移的崩溃安全序见 :meth:`ConfigRepo.migrate_encryption` 与
    ``_apply_cred_encryption_flag``）；含敏感键而密码文件缺失时前置 422，
    守住「不产生部分写入」契约。
    """
    del session
    if not payload.patch:
        raise ValidationError("patch 不能为空")

    illegal = [key for key in payload.patch if not _KEY_PATTERN.match(key)]
    if illegal:
        raise ValidationError("配置键名非法", data={"illegal": illegal})

    # R-023：仓库单例键（repo.url/repo.type/repo.host_tag）已迁 repos 表——明确
    # 拒绝并指路 /api/repos（不静默忽略：静默会让旧前端以为保存成功）
    retired = [key for key in payload.patch if key.startswith(_RETIRED_REPO_PREFIXES)]
    if retired:
        raise ValidationError(
            "仓库配置已迁至仓库管理（/api/repos），不再经配置键写入",
            data={"retired": retired},
        )

    # 键级校验钩子：behavior.* 值域前置 422——坏值落库会让 check 域在
    # 运行期静默降级，必须在写入侧拒绝（与 repo.type 只读键同一机制位）。
    _validate_patch_values(payload.patch, request.app.state.settings)

    repo = request.app.state.config_repo
    encryption: EncryptionState = request.app.state.encryption

    # R-025 开关先 pop 出来（其余键仍走 set_many，env 覆盖整体拒绝不变）；
    # 所有可能 422 的预检都在任何写入之前——守住「不产生部分写入」契约
    patch = dict(payload.patch)
    flag_in_patch = CRED_ENCRYPTION_KEY in patch
    flag_value = patch.pop(CRED_ENCRYPTION_KEY) if flag_in_patch else None
    enable = flag_in_patch and (flag_value or "1").strip() != "0"

    # R-024：metrics.token 原地置换为 SHA-256 硬哈希（None=不变 / ""=清除 /
    # 非空=设置；设置后不可读，与 session token 同口径）。原地变换保持 set_many
    # 的原子性（env 覆盖整体拒绝、无部分写入不受影响）。
    if patch.get(METRICS_TOKEN_KEY):
        patch[METRICS_TOKEN_KEY] = hash_metrics_token(patch[METRICS_TOKEN_KEY])

    if enable and not encryption.crypto.available():
        raise CredentialKeyUnavailableError(str(encryption.crypto.passfile()))
    if (
        encryption.enabled
        and patch
        and any(ConfigRepo.is_sensitive(key) for key in patch)
        and not encryption.crypto.available()
    ):
        raise CredentialKeyUnavailableError(str(encryption.crypto.passfile()))

    # 切换备份输出目录时迁移旧目录生成物：旧值必须在覆写前读出。
    # 新值已由 _validate_patch_values 做过 S1 白名单校验；路径解析口径与
    # site_restore_v2._resolve_backup_output 一致（非空用配置值，空回落 settings）。
    backup_dir_changed = SITE_BACKUP_OUTPUT_DIR_KEY in patch
    settings = request.app.state.settings
    old_backup_dir: Path | None = None
    if backup_dir_changed:
        old_raw = await repo.get_value(SITE_BACKUP_OUTPUT_DIR_KEY)
        old_backup_dir = (
            Path(str(old_raw).strip())
            if old_raw and str(old_raw).strip()
            else settings.site_backup_output_path
        )

    # set_many 的 env 覆盖整体拒绝必须先于开关落键/迁移，否则拒绝时开关已改写（半写）
    await repo.set_many(patch)
    # 保存即热生效（A6：钩子编排已收敛到 services/config_hot_reload；
    # 422 校验仍在本路由写入前，不下沉）。失败由模块内逐钩子独立记录，不推翻已落库写入。
    await _apply_on_save(request.app.state, patch)

    # 备份目录切换后把旧目录里的生成物迁到新目录：best-effort，失败只记日志，
    # 不推翻已落库的配置保存（与热生效钩子同口径）。
    if backup_dir_changed and old_backup_dir is not None:
        new_raw = patch.get(SITE_BACKUP_OUTPUT_DIR_KEY)
        new_backup_dir = (
            Path(str(new_raw).strip())
            if new_raw and str(new_raw).strip()
            else settings.site_backup_output_path
        )
        try:
            await asyncio.to_thread(
                site_restore.move_backup_artifacts, old_backup_dir, new_backup_dir
            )
        except Exception:  # noqa: BLE001 - 迁移失败不影响配置保存
            logger.exception("备份输出目录切换后迁移旧文件失败")

    cred_migrated = 0
    if flag_in_patch:
        cred_migrated = await _apply_cred_encryption_flag(repo, encryption, flag_value)

    keys = sorted(payload.patch.keys())
    detail: dict[str, object] = {"keys": keys, "count": len(keys)}
    if cred_migrated:
        detail["cred_migrated"] = cred_migrated
    await request.app.state.audit.record(
        AUDIT_CONFIG_UPDATE,
        target="config",
        detail=detail,
        result="ok",
    )
    return OkResponse()


async def _apply_cred_encryption_flag(
    repo: ConfigRepo,
    encryption: EncryptionState,
    flag_value: str | None,
) -> int:
    """应用凭据加密开关（R-025）：返回存量搬运键数（审计用，不含任何明文）。

    崩溃安全序（读侧恒按密文前缀 v1/v2 判定，与开关无关，故任一中断点均可读）：
    - **启用**：密码文件缺失 → 422 前置拒绝；否则先落开关再明文→密文搬运
     （中断残留明文，重跑即收敛）；
    - **关闭**：先密文→明文搬运再落开关（中断时开关仍开、新写仍加密，重跑即收敛）；
    - None（清除）= 缺省 = 开。
    """
    enable = (flag_value or "1").strip() != "0"
    if enable:
        if not encryption.crypto.available():
            raise CredentialKeyUnavailableError(str(encryption.crypto.passfile()))
        if not encryption.enabled:
            await repo.set(CRED_ENCRYPTION_KEY, "1")
            encryption.enabled = True
        # 已开启也跑一次幂等迁移：愈合上次中断残留的明文（X6 类中断恢复思路）
        return await repo.migrate_encryption(encrypt=True)
    if encryption.enabled:
        migrated = await repo.migrate_encryption(encrypt=False)
        await repo.set(CRED_ENCRYPTION_KEY, "0")
        encryption.enabled = False
        return migrated
    await repo.set(CRED_ENCRYPTION_KEY, "0")
    return 0


def _is_safe_path(value: str) -> bool:
    """目录路径 plausibility 检查：长度合理、不含空字节与控制字符（防畸形/注入）。

    仅做轻量形态校验——归档目录由 :class:`RetentionService` 经 :class:`Path` 解析后
    只用于写归档文件（落在 ``data_dir`` 派生或 DB 键指定的目录），不做严格绝对路径
    限定（host 形态下用户路径本就多样）；真正的写入安全由路径字面量唯一出处纪律保证。
    """
    if not value or len(value) > 4096:
        return False
    return "\x00" not in value and "\n" not in value and "\r" not in value


def _validate_patch_values(patch: dict[str, str | None], settings: Any | None = None) -> None:
    """E07 键级校验钩子：behavior.* 的值域前置校验。

    值为 ``None``（清除语义）一律放行。

    Raises:
        ValidationError: 任一受控键的值越出值域（422，整体拒绝不产生部分写入）。
    """
    for key, raw in patch.items():
        if raw is None:
            continue
        value = raw.strip()
        if key in _BOOL_KEYS:
            if value not in ("0", "1"):
                raise ValidationError(f"{key} 仅接受 0/1", data={"key": key, "value": raw})
        elif key == BEHAVIOR_AUTO_UNLOCK_STALE_HOURS_KEY:
            # 自动解锁的锁龄阈值：坏值落库会让启动期判据静默回落默认（用户以为改了但没生效），
            # 与其余 behavior.* 数值键同机制位前置 422，不产生部分写入。
            if not value.isdigit() or not (
                AUTO_UNLOCK_STALE_HOURS_MIN <= int(value) <= AUTO_UNLOCK_STALE_HOURS_MAX
            ):
                raise ValidationError(
                    f"{key} 须为 {AUTO_UNLOCK_STALE_HOURS_MIN}~{AUTO_UNLOCK_STALE_HOURS_MAX} 的整数（小时）",
                    data={"key": key, "value": raw},
                )
        elif key == BEHAVIOR_CHECK_SAMPLE_RATIO_KEY:
            try:
                ratio = float(value)
            except ValueError as exc:
                raise ValidationError(
                    f"{key} 须为 [0,1] 内的数字", data={"key": key, "value": raw}
                ) from exc
            if not 0.0 <= ratio <= 1.0:
                raise ValidationError(f"{key} 须在 [0,1] 内（0=不抽样）", data={"key": key, "value": raw})
        elif key == BEHAVIOR_CHECK_SUBSET_DENOMINATOR_KEY:
            # 每日 n/t 滚动扫描周期天数：0 = 不做每日扫描；上限 256 对齐 restic totalBucketsMax
            if not value.isdigit() or not (
                CHECK_SUBSET_DENOMINATOR_MIN <= int(value) <= CHECK_SUBSET_DENOMINATOR_MAX
            ):
                raise ValidationError(
                    f"{key} 须为 {CHECK_SUBSET_DENOMINATOR_MIN}~{CHECK_SUBSET_DENOMINATOR_MAX} 的整数"
                    "（0=不做每日扫描，其余=每 N 天把全仓扫一遍）",
                    data={"key": key, "value": raw},
                )
        elif key == BEHAVIOR_MONTHLY_FULL_DAY_KEY:
            if not value.isdigit() or not (MONTHLY_FULL_DAY_MIN <= int(value) <= MONTHLY_FULL_DAY_MAX):
                raise ValidationError(
                    f"{key} 须为 {MONTHLY_FULL_DAY_MIN}~{MONTHLY_FULL_DAY_MAX} 的整数（规避月末不存在日）",
                    data={"key": key, "value": raw},
                )
        # E39：时区手动设置——坏值落库会被 resolve_timezone 静默回退 UTC
        # （表现为「保存成功但触发时刻没变」），故写入侧前置拒绝
        elif key == TIMEZONE_KEY and not is_valid_timezone(value):
            raise ValidationError(
                f"{key} 须为合法 IANA 时区名（如 Asia/Shanghai、UTC）",
                data={"key": key, "value": raw},
            )
        # 系统域（compose → UI 迁移第一批）：日志级别白名单 + 锁等待整数区间。
        # 坏值同样「保存成功但不生效」（apply_log_level 回落 INFO、PRAGMA 拒绝执行），
        # 故与上述键同一机制位前置 422。
        elif key == LOG_LEVEL_KEY and value.upper() not in LOG_LEVELS:
            raise ValidationError(
                f"{key} 仅支持 " + "/".join(LOG_LEVELS),
                data={"key": key, "value": raw, "allowed": list(LOG_LEVELS)},
            )
        elif key == DB_BUSY_TIMEOUT_MS_KEY and (
            not value.isdigit()
            or not (DB_BUSY_TIMEOUT_MS_MIN <= int(value) <= DB_BUSY_TIMEOUT_MS_MAX)
        ):
            raise ValidationError(
                f"{key} 须为 {DB_BUSY_TIMEOUT_MS_MIN}~{DB_BUSY_TIMEOUT_MS_MAX} 的整数（毫秒）",
                data={"key": key, "value": raw},
            )
        # E39：NTP 主备服务器——坏地址落库只在探测时才炸（「保存成功但同步失败」），
        # 同理写入侧前置拒绝；空串 = 清除配置回落内置默认链（由服务侧解析）
        elif key in (NTP_PRIMARY_KEY, NTP_BACKUP_KEY) and value and validate_ntp_server(value) is None:
            raise ValidationError(
                f"{key} 须为 NTP 服务器地址（主机名或主机名:端口，如 ntp.example.com / ntp.example.com:123）",
                data={"key": key, "value": raw},
            )
        # R-020 裁决1/裁决3：保留期相关键——坏值落库会让每日维护静默不清理或误清理，
        # 故写入侧前置 422。
        # retention.repo_passfile_days 已有归档页 UI 入口，与同组键同一 _resolve_days 语义，
        # 故一并纳入写侧校验，避免坏值落库后只在每日维护读取时 WARNING 回退默认值。
        elif key in (
            RETENTION_JOBS_DAYS_KEY, RETENTION_AUDIT_DAYS_KEY, RETENTION_AUDIT_ARCHIVE_DAYS_KEY,
            RETENTION_REPO_ARCHIVE_DAYS_KEY, RETENTION_REPO_PASSFILE_DAYS_KEY,
            # M1 存储清理两个新键：坏值落库会让每日维护静默不清理或误清理，同组前置 422
            RETENTION_SITE_RESTORE_RUNS_DAYS_KEY, RETENTION_SITE_RESTORE_POINTS_DAYS_KEY,
        ):
            if not value.isdigit():
                raise ValidationError(
                    f"{key} 须为非负整数（0=不启用清理）", data={"key": key, "value": raw}
                )
        # 批次 9 / R-028-18：代数键不是「天数」，单独限上界（防止无限堆积恢复点）。
        elif key == RETENTION_SITE_RESTORE_KEEP_COUNT_KEY and (
            not value.isdigit() or int(value) > RETENTION_SITE_RESTORE_KEEP_COUNT_MAX
        ):
            raise ValidationError(
                f"{key} 须为 0~{RETENTION_SITE_RESTORE_KEEP_COUNT_MAX} 的整数（0=不按代数淘汰）",
                data={"key": key, "value": raw},
            )
        elif key == RETENTION_AUDIT_ARCHIVE_DIR_KEY and value and not _is_safe_path(value):
            # 归档目录：非空须为合法目录路径（空 = 回落 settings.audit_archive_dir）
            raise ValidationError(
                f"{key} 须为目录路径（不含空字节/换行等控制字符，长度 <= 4096）",
                data={"key": key, "value": raw[:200]},
            )
        elif key == SITE_BACKUP_OUTPUT_DIR_KEY and value:
            # Q1-B 备份输出目录：非空须过 S1 白名单（docker 限 data_dir 与 sources_root
            # 两个已挂载卷子树；host 放开但 deny 仓库/应用数据/密码文件目录），空 = 回落 settings/env。
            try:
                validate_backup_output_dir(value, settings)
            except PathValidationError as exc:
                raise ValidationError(
                    f"{key} 路径越界：{exc}", data={"key": key, "value": raw[:200]}
                ) from exc
        # RETENTION_AUDIT_ARCHIVE_COLD_TARGET_KEY：冷存目标纯占位/提示，应用不消费，放行

