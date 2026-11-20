"""仓库密钥中性化（init 后抹去 ``keys/`` 文件的明文身份元数据）。

restic 的 ``keys/<id>`` 是**明文 JSON**（唯一不加密的仓库文件），含：

- ``username`` / ``hostname`` / ``created`` —— 明文身份标注；
- ``kdf`` / ``N`` / ``r`` / ``p`` / ``salt`` —— 明文 KDF 参数（口令派生链路的硬约束，
  **无法加密**：没有它们就无法从口令启动派生）；
- ``data`` —— 密文（master key）。

云端或存储侧只能从该文件推断「哪台机器 / 哪个账号」。本模块在 init 成功后追加
「``key add`` 中性标识 → ``key remove`` 旧 key」两步，把唯一密钥的身份标注换成中性值。

实现纪律：

- 全部命令经 :meth:`ResticCmd.build` 白名单拼装（S2），不经 shell；
- 新 key 的 ``--new-password-file`` 指向**现有密码文件** → 与旧 key 同口令，中性化对
  用户透明（原密码照常开库）；
- ``remove`` 必须带 ``--key-hint <新 key>``：restic ``deleteKey`` 拒绝删「当前 key」，
  而新旧 key 同口令时 restic 先解哪个不确定，需强制当前 key 指向新 key；
- **残留自愈**：若上次中性化在 ``add`` 后、``remove`` 前失败，仓库会留下
  「1 个中性 key + 1 个暴露 key」。再次进入本函数时直接复用已存在的中性 key
  删除暴露 key（不再 ``add``，避免越积越多），使状态收敛到「单一中性 key」；
- ``current`` 不是仓库的持久属性：restic ``key list`` 的该字段只表示**本次列表进程**
  用哪个 key 解开仓库（``id == repo.KeyID()``）。远端多 key 同口令时先后次序不稳定，
  所以「暴露 key 带当前徽标」不构成「无法删除」的证据，也不是删除的判据；
- 任何一步失败只记日志并返回 ``False``，**不抛异常**——中性化是加固步骤，不能让已成功
  的 init 反转成失败。失败时仓库仍至少有可用 key（旧 key 未删）。
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

from app.constants import KEY_OPERATION_TIMEOUT_SECONDS
from app.services.restic import ProbeResult, ResticCmd, WhitelistArgs

logger = logging.getLogger(__name__)

# 中性身份标注：不暴露真实机器名 / 账号（写入 key 文件的 username / hostname）
NEUTRAL_KEY_USER = "svc-backup"
NEUTRAL_KEY_HOST = "repo"

# 展示用短 id 长度：与 ``restic key list`` 表格列一致（8 位是 restic 的缩略口径）
KEY_ID_SHORT_LEN = 8

# 远端（rclone/对象存储）读己写与锁释放有短时窗口：key list / key remove 各给少量重试，
# 只对「已经发出的读」和「幂等的删」重试，绝不重试 key add（会造出重复中性 key）。
KEY_LIST_RETRY_COUNT = 3
KEY_REMOVE_RETRY_COUNT = 2
KEY_RETRY_DELAY_SECONDS = 1.0

# 仓库密钥身份的整体判定（只读密钥可见性端点用；也是 UI 四态的唯一依据）
KEY_OVERALL_NEUTRALIZED = "neutralized"  # 全部 key 均为中性身份
KEY_OVERALL_EXPOSING = "exposing"  # 存在非中性 key（暴露真实机器/账号）
KEY_OVERALL_MIXED = "mixed"  # 中性 + 非中性并存（旧 key 未删 / 其它工具接入）
KEY_OVERALL_UNKNOWN = "unknown"  # key list 失败或读不到任何 key


def is_neutral_key(item: dict[str, object]) -> bool:
    """判断一条 ``key list --json`` 项的身份标注是否为中性值。"""
    return (
        str(item.get("userName") or "") == NEUTRAL_KEY_USER
        and str(item.get("hostName") or "") == NEUTRAL_KEY_HOST
    )


def classify_keys(
    keys: list[dict[str, object]], *, created_tz: str = "UTC"
) -> tuple[str, list[dict[str, object]]]:
    """把 ``key list --json`` 原始项归一化为展示模型，并给出整体状态。

    只取展示必需的字段（``id`` / ``userName`` / ``hostName`` / ``created`` /
    ``current``）——``data``（master key 密文）与 KDF 参数一律不进入返回值，
    避免把不必要的仓库指纹经 API 外泄（见《云端仓库安全基线》§5.3）。

    ``created`` 是 restic 按子进程 ``TZ`` 渲染的**无时区字符串**（本项目
    ``build_env`` 注入 ``restic.tz`` = config.timezone → settings.tz 回退，
    默认 UTC）。原样透出会与用户本地时间差出
    时区偏移且无从判断，故把该 TZ 一并带上（``created_tz``），由前端原样展示——
    不做时间换算，避免在展示层引入第二套时间语义（红线 C8）。

    Args:
        keys: :func:`parse_key_list` 的产物（非法项已被过滤）。
        created_tz: restic 子进程时区（即 ``restic.tz``）；仅作标注，不参与换算。

    Returns:
        ``(overall, items)``。``items`` 按输入顺序；缺 ``id`` 的项被丢弃（无法定位也
        无法展示）。``overall`` 取 :data:`KEY_OVERALL_*` 之一；``items`` 为空时恒为
        ``unknown``——调用方负责补 ``probe_error`` 说明原因。
    """
    items: list[dict[str, object]] = []
    for item in keys:
        key_id = str(item.get("id") or "")
        if not key_id:
            continue
        items.append(
            {
                "id": key_id[:KEY_ID_SHORT_LEN],
                "id_full": key_id,
                "user": str(item.get("userName") or ""),
                "host": str(item.get("hostName") or ""),
                "created": str(item.get("created") or ""),
                "created_tz": created_tz,
                "current": bool(item.get("current")),
                "neutral": is_neutral_key(item),
            }
        )
    if not items:
        return KEY_OVERALL_UNKNOWN, items
    neutral_count = sum(1 for item in items if item["neutral"])
    if neutral_count == len(items):
        return KEY_OVERALL_NEUTRALIZED, items
    if neutral_count == 0:
        return KEY_OVERALL_EXPOSING, items
    return KEY_OVERALL_MIXED, items


def parse_key_list(lines: list[str]) -> list[dict[str, object]]:
    """解析 ``restic key list --json`` 输出（单行 JSON 数组）。

    restic 0.19.1 ``cmd_key.go`` 的 keyInfo 字段：
    ``current`` / ``id`` / ``userName`` / ``hostName`` / ``created``。旧版 ``id`` 可能只有
    8 位短前缀，``key remove`` 接受唯一前缀，故不校验长度。

    非法/空输出返回空列表（由调用方按「无法定位」处理，绝不抛异常）。
    """
    text = "\n".join(lines).strip()
    if not text:
        return []
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return []
    if not isinstance(payload, list):
        return []
    return [item for item in payload if isinstance(item, dict)]


def _plan_neutralization(
    keys: list[dict[str, object]],
) -> tuple[dict[str, object], dict[str, object] | None] | None:
    """给出要删除的暴露 key 与可复用的中性 key（``None`` = 新加）。

    只接管两种可控形态：

    1. 唯一 key 且非中性 —— 常规 init 直出；
    2. 恰好「1 中性 + 1 暴露」，且中性 key 创建时间**不早于**暴露 key ——
       上次中性化在 ``add`` 后、``remove`` 前中断的残留（时间戳同为 restic 按
       同一 TZ 渲染的 ``YYYY-MM-DD HH:MM:SS``，字典序即时间序）。

    其余多 key 形态（多个中性 / 多个暴露 / 中性 key 先于暴露 key）一律不碰——
    那才是其它工具接入的场景，擅自删 key 会破坏别人的访问。
    """
    if len(keys) == 1:
        only = keys[0]
        return None if is_neutral_key(only) else (only, None)
    if len(keys) == 2:
        neutral = [item for item in keys if is_neutral_key(item)]
        exposing = [item for item in keys if not is_neutral_key(item)]
        if len(neutral) == 1 and len(exposing) == 1:
            new_key, old = neutral[0], exposing[0]
            new_created = str(new_key.get("created") or "")
            old_created = str(old.get("created") or "")
            # 时间戳缺失时无法证明「中性 key 是本流程后加的」→ 不碰，交人工判断。
            if new_created and old_created and new_created >= old_created:
                return old, new_key
    return None


async def neutralize_repo_key(
    restic: ResticCmd,
    *,
    repo_id: str,
    env: dict[str, str],
    password_file: str | Path,
) -> bool:
    """把仓库的明文身份 key 中性化，并清理上次中断留下的残留（幂等、不抛）。

    Args:
        restic: 命令器（build 白名单 + 受控执行）。
        repo_id: 仓库标识（仅用于日志；``env`` 已含 ``RESTIC_REPOSITORY``）。
        env: 子进程环境（:meth:`ResticCmd.build_env` 产出，含密码文件与凭据）。
        password_file: 现有密码文件路径 —— ``key add --new-password-file`` 复用它，
            保证新 key 与旧 key 同口令。

    Returns:
        ``True`` = 确认仓库只剩中性 key；``False`` = 跳过 / 失败（均已记日志）。
        调用方无需分支处理，失败不阻塞 init 成功。
    """
    password_file = str(password_file)

    # 1) 读取现有 key；只处理「唯一暴露 key」或「上次中性化中断的 1+1 残留」。
    keys = await _list_keys(restic, env=env)
    plan = _plan_neutralization(keys)
    if plan is None:
        logger.info(
            "仓库 %s 有 %d 个 key，跳过中性化（只处理唯一 key 或 1 中性+1 暴露的残留）",
            repo_id,
            len(keys),
        )
        return False
    old, existing_new = plan
    old_id = str(old.get("id") or "")
    if not old_id:
        logger.warning("仓库 %s 的待删除 key 缺少 id，跳过中性化", repo_id)
        return False

    if existing_new is not None:
        # 残留自愈：中性 key 已存在，绝不重复 add（否则每失败一次多一个 key）。
        logger.info("仓库 %s 检测到上次中性化残留的中性 key，直接清理旧 key", repo_id)
        new_key = existing_new
    else:
        # 2) 添加中性 key（同口令：复用现有密码文件）
        add_argv = restic.build(
            "key",
            args=WhitelistArgs(
                json_output=False,
                key_target="add",
                key_user=NEUTRAL_KEY_USER,
                key_host=NEUTRAL_KEY_HOST,
                new_password_file=password_file,
            ),
        )
        added = await restic.run_json(add_argv, env=env, timeout_seconds=KEY_OPERATION_TIMEOUT_SECONDS)
        if added.exit_code != 0:
            logger.warning(
                "仓库 %s 添加中性 key 失败（exit=%s）：%s",
                repo_id,
                added.exit_code,
                _tail(added),
            )
            return False

        # 3) 定位新 key（按中性 userName/hostName 匹配）；远端读己写允许短暂不可见。
        new_key = await _find_new_key(restic, env=env)
        if new_key is None:
            logger.warning(
                "仓库 %s 已添加中性 key，但重试 %d 次仍未在 key list 中定位到"
                "（旧 key 保留，下次进入本函数会按残留形态自愈）",
                repo_id,
                KEY_LIST_RETRY_COUNT,
            )
            return False
    new_id = str(new_key.get("id") or "")
    if not new_id:
        logger.warning("仓库 %s 的中性 key 缺少 id，跳过删旧 key", repo_id)
        return False

    # 4) 删旧 key：--key-hint 强制以新 key 为本次会话 key，否则 restic 拒绝删当前 key。
    #    restic 自带保护：提示 key 解不开时不会删成，仓库仍可由其余 key 打开。
    if not await _remove_old_key(restic, env=env, repo_id=repo_id, old_id=old_id, new_id=new_id):
        return False

    # 5) 复查：退出码 0 也确认旧 key 已从列表消失（远端一致性 / 并发写入兜底）。
    #    读不到任何 key（列表失败/空表）与「旧 key 仍在」同样按未完成处理——
    #    不能为了报成功而把读不到当成已删除；调用方忽略返回值，故绝不翻转 init 终态。
    verify = await _list_keys(restic, env=env)
    if not verify or any(str(item.get("id") or "") == old_id for item in verify):
        reason = (
            "复查 key list 失败或读不到任何 key"
            if not verify
            else f"复查仍能看到 {old_id[:KEY_ID_SHORT_LEN]}"
        )
        logger.warning(
            "仓库 %s 删除旧 key 后复查未完成（%s），本次按未完成处理（仓库可读性不受影响）",
            repo_id,
            reason,
        )
        return False

    logger.info(
        "仓库 %s 的密钥身份已中性化（user=%s host=%s）", repo_id, NEUTRAL_KEY_USER, NEUTRAL_KEY_HOST
    )
    return True


async def _find_new_key(
    restic: ResticCmd, *, env: dict[str, str]
) -> dict[str, object] | None:
    """按中性身份定位新 key；远端读己写窗口内重试（只读命令，重试无副作用）。"""
    for attempt in range(KEY_LIST_RETRY_COUNT):
        fresh = await _list_keys(restic, env=env)
        found = next(
            (
                item
                for item in fresh
                if is_neutral_key(item) and str(item.get("id") or "")
            ),
            None,
        )
        if found is not None:
            return found
        if attempt + 1 < KEY_LIST_RETRY_COUNT:
            await asyncio.sleep(KEY_RETRY_DELAY_SECONDS)
    return None


async def _remove_old_key(
    restic: ResticCmd,
    *,
    env: dict[str, str],
    repo_id: str,
    old_id: str,
    new_id: str,
) -> bool:
    """带 ``--key-hint`` 删除旧 key，瞬时失败重试一次；任何失败都保留旧 key。"""
    remove_argv = restic.build(
        "key",
        args=WhitelistArgs(
            json_output=False,
            key_target="remove",
            key_id=old_id,
            key_hint=new_id,
        ),
    )
    for attempt in range(KEY_REMOVE_RETRY_COUNT):
        removed = await restic.run_json(
            remove_argv, env=env, timeout_seconds=KEY_OPERATION_TIMEOUT_SECONDS
        )
        if removed.exit_code == 0:
            return True
        logger.warning(
            "仓库 %s 删除旧 key 失败（第 %d/%d 次，exit=%s，旧 key 保留）：%s",
            repo_id,
            attempt + 1,
            KEY_REMOVE_RETRY_COUNT,
            removed.exit_code,
            _tail(removed),
        )
        if attempt + 1 < KEY_REMOVE_RETRY_COUNT:
            await asyncio.sleep(KEY_RETRY_DELAY_SECONDS)
    return False


async def _list_keys(restic: ResticCmd, *, env: dict[str, str]) -> list[dict[str, object]]:
    """执行 ``restic key list --json`` 并解析；失败返回空列表（原因记日志）。"""
    # json_output 显式 True：``--json`` 是解析前提（缺省会退化成人类可读表格，
    # parse_key_list 只能静默返回空表——中性化会被误判为「仓库没有 key」而跳过）。
    argv = restic.build("key", args=WhitelistArgs(json_output=True, key_target="list"))
    result = await restic.run_json(argv, env=env, timeout_seconds=KEY_OPERATION_TIMEOUT_SECONDS)
    if result.exit_code != 0:
        logger.warning("restic key list 失败（exit=%s）：%s", result.exit_code, _tail(result))
        return []
    return parse_key_list(result.lines)


def _tail(result: ProbeResult, count: int = 3) -> str:
    """取输出末尾若干行用于日志（不落凭据，S3：restic 输出不含口令）。"""
    return "\n".join(result.lines[-count:])
