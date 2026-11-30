"""仓库状态 / 密码 / 重建 / 密钥域（E30 + E42/E43 + E47）。

候选 3 五域拆分第 5 域：从 ``routers/repos.py`` 原样搬出，
端点路径 / 响应模型 / 审计动作 / 声明顺序全部不变。

域内 4 个端点 + 3 个私有辅助：
- ``set_repo_password``（写密码文件，force 需先证明仓库打不开）
- ``rebuild_repo``（清空重建，经 RepoLifecycleService）
- ``repo_status``（E30，按 repo_id 走的 TTL 缓存探测）
- ``repo_keys``（E47 只读密钥身份）

私有辅助 ``_probe_repo_status`` / ``_read_capacity`` / ``_looks_locked`` /
``_as_optional_int`` 随域搬来（仅本域使用）。

**测试注意**：``test_api/test_repo_password.py`` 会 monkeypatch 本模块的
``_probe_repo_status``——搬域后 patch 目标必须改到本模块，否则会打空。
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Request

from app.constants import (
    AUDIT_REPO_PASSWORD_SET,
    FAILURE_KIND_LOCK_DENIED,
    FAILURE_KIND_LOCKED,
    KEY_OPERATION_TIMEOUT_SECONDS,
    REPO_LOCK_PROBE_TIMEOUT_SECONDS,
    REPO_PROBE_TIMEOUT_SECONDS,
    REPO_STATS_TIMEOUT_SECONDS,
)
from app.db.repositories.repo_repo import ReposRepo
from app.errors import RepoNotFoundError, ValidationError
from app.routers.repos_shared import PROTECTED, validate_repo_id
from app.schemas.api_schemas import (
    RepoCapacity,
    RepoKeyOut,
    RepoKeysOut,
    RepoPasswordRequest,
    RepoPasswordResponse,
    RepoStatusResponse,
)
from app.services.env_sync import passfile_path
from app.services.repo_keys import classify_keys, parse_key_list
from app.services.repo_status_cache import (
    get_status_generation,
    invalidate_repo_status_cache,
    read_cached,
    repo_status_lock,
    write_cached,
)
from app.services.restic import ResticCmd, WhitelistArgs
from app.utils.passfile import generate_repo_password, write_passfile
from app.utils.repo_type import derive_repo_type

logger = logging.getLogger(__name__)

# 锁残留关键词（从 cat config 的失败输出里识别，零额外 restic 调用）。
# 与 _FAILURE_HINTS 的 LOCKED 组同口径（#13）：建锁失败（unable to create lock）不在此列——
# cat config 不取锁，报它只可能是写权限问题，判 locked 会误导用户去解锁。
_LOCK_KEYWORDS: tuple[str, ...] = ("already locked", "remove stale locks")

# 会做锁探测的仓库类型（#12 裁决：local + rclone；其余远端跳过，见 _probe_repo_status 注释块）
_REPO_TYPE_LOCAL = derive_repo_type(None)
_REPO_TYPE_RCLONE = derive_repo_type("rclone:remote:bucket")
_LOCK_PROBE_REPO_TYPES = {_REPO_TYPE_LOCAL, _REPO_TYPE_RCLONE}


def _lock_probe_timeout(repo_type: str) -> float:
    """锁探测超时档：本地 5s 短档（轮询尾延迟），rclone 15s 连通性档（慢远端杀锁窗口）。"""
    if repo_type == _REPO_TYPE_RCLONE:
        return REPO_PROBE_TIMEOUT_SECONDS
    return REPO_LOCK_PROBE_TIMEOUT_SECONDS

_PROTECTED = PROTECTED
_validate_repo_id = validate_repo_id


def register(router: APIRouter) -> None:
    """把本域端点挂到聚合器（调用顺序 = 路由声明顺序）。"""
    @router.post(
        "/repos/{repo_id}/password",
        response_model=RepoPasswordResponse,
        summary="R-023 设置仓库密码（仅密码文件缺失时）",
        dependencies=_PROTECTED,
    )
    async def set_repo_password(
        repo_id: str,
        payload: RepoPasswordRequest,
        request: Request,
    ) -> RepoPasswordResponse:
        """写入仓库密码文件（``<passfile_root>/<repo_id>/password``，0600 原子写）。

        - ``password`` 为空 → 后端生成强随机密码（长度 ``REPO_PASSWORD_LENGTH``，与前端
          「生成强随机密码」同口径）并**一次性回显**（不落库、不落日志、不进审计）；
        - ``password`` 非空 → 按用户自填写入（响应不回显，用户已知）；
        - ``force`` → 文件已存在时也允许覆盖，但**必须先证明仓库当前打不开**
          （密码错误 / 未初始化 / 凭据无效……）。

        默认**只在文件不存在时允许**：该密码既是 restic 仓库密钥，也是 R-025 凭据加密的密钥源
        （HKDF info 混入 repo_id）——覆盖已存在的文件会让仓库不可读、已加密凭据全部失效。

        force 的放行条件（自救通道，2026-10-20）：密码文件存在但仓库打不开时，用户既删不掉
        default 仓库、旧密码又无从找回，界面上没有任何自救路径——故在此开一条「先探测后覆盖」
        的窄门；仓库能正常打开（密码正确）时仍拒绝，更换密码必须走 restic key passwd（轮换）。
        """
        _validate_repo_id(repo_id)
        repos_repo: ReposRepo = request.app.state.repos_repo
        repo = await repos_repo.get(repo_id)
        if repo is None:
            raise RepoNotFoundError(repo_id)

        path = passfile_path(request.app.state.settings, repo_id)
        forced = False
        if path.exists():
            if not payload.force:
                raise ValidationError(
                    f"仓库密码文件已存在（{path}）——密码既是仓库密钥也是凭据加密密钥源，"
                    "覆盖会使仓库不可读且已加密凭据失效；如确需更换，请走「密钥轮换」，"
                    "或在仓库已打不开（密码错误）时点「重设密码」覆盖"
                )
            # 覆盖前置门禁：仓库此刻能用现有密码打开 → 绝不允许覆盖（覆盖＝自毁仓库）
            status = await _probe_repo_status(request, repo_id)
            if status.connected:
                raise ValidationError(
                    "仓库当前可正常打开（现有密码正确）——覆盖密码会让仓库不可读。"
                    "若要更换密码，请走「密钥轮换」（restic key passwd）"
                )
            forced = True

        generated = not (payload.password or "").strip()
        plain = generate_repo_password() if generated else (payload.password or "")

        try:
            write_passfile(path, plain)
        except OSError as exc:
            raise ValidationError(
                f"密码文件写入失败（只读挂载或权限不足）：{path}；请在宿主机对应挂载目录手动放置该密码文件"
            ) from exc

        # 写成功之后才清理（写失败必须零副作用：不得先清后写）。
        # 新密钥已就位、旧密钥不可恢复 ⇒ 该密钥源保护的旧密文永不可解；留着会让
        # ConfigRepo.list_all() 全表逐行解密失败，把单仓库故障放大成全站故障（缺口 2）。
        # 范围由编排器问 crypto.keys_of（含 default 的全局敏感键），不在此手抄前缀。
        cleared = await request.app.state.repo_lifecycle.discard_stale_credentials(repo_id)
        if cleared:
            # S3：只记条数，键名与值一律不入日志
            logger.info("force 覆盖仓库 %s 口令后清理旧密文凭据 %d 条", repo_id, cleared)

        # 审计只记动作与是否生成/是否覆盖，明文绝不入审计/日志（红线 S3）
        await request.app.state.audit.record(
            AUDIT_REPO_PASSWORD_SET,
            target=repo_id,
            detail={"generated": generated, "forced": forced},
            result="ok",
        )
        invalidate_repo_status_cache()
        return RepoPasswordResponse(
            ok=True,
            generated=generated,
            password=plain if generated else None,
            path=str(path),
        )

    @router.post(
        "/repos/{repo_id}/rebuild",
        response_model=RepoPasswordResponse,
        summary="重建仓库（清空快照并用新密码重新初始化；仅本地 FS 后端）",
        dependencies=_PROTECTED,
    )
    async def rebuild_repo(
        repo_id: str,
        payload: RepoPasswordRequest,
        request: Request,
    ) -> RepoPasswordResponse:
        """忘密码 / 文件夹被旧仓库卡住时的自救通道：清空仓库全部快照、用新密码重新初始化。

        - 原为 default 专属（default 不可删、忘密码无出路）；2026-10-21 放开到**全部仓库**：
          删除仓库不触碰磁盘数据，同址新建会撞上打不开的旧仓库（报「密码错误」），
          非默认仓库此前没有任何恢复路径（「删除后换 URL 新建」同址即死循环）。
        - 仅支持本地文件系统后端（url 为本地绝对路径或 ``local:`` 前缀）；远程后端（s3/rest/sftp…）
          返回 422，提示手动清空后端存储后删除仓库、换 URL 新建（旧数据本就不可恢复）。
        - 流程：清空仓库目录内容（保留目录本身）→ 写新密码文件 → restic init——**清空必须
          先于覆盖密码文件**（清空失败 = 零损失，旧密码仍在；见函数体内注释）；
          运行中的任务会被 409 拒绝。
        - 仓库密码是凭据加密密钥源（HKDF info 混入 repo_id）：重建后该仓库的旧 enc:v2
          凭据无法用旧密钥解密，一并清除（需重新录入）；明文凭据不受影响。
        """
        _validate_repo_id(repo_id)
        # 跨介质序列（清空目录 → 清该仓库旧 enc:v2 凭据 → 写密码 → restic init）交给编排器
        # （候选 1 批次 ③）：顺序契约（清空先于覆盖密码）与并发互斥都在那边。
        report = await request.app.state.repo_lifecycle.rebuild(
            repo_id, password=payload.password or None
        )
        return RepoPasswordResponse(
            ok=True,
            generated=report.generated,
            password=report.password,
            path=report.path,
        )


    # 注：``generate_repo_password`` / ``write_passfile`` / ``_PASSWORD_CLASSES`` 已搬到
    # ``utils/passfile.py``（候选 1 批次 ③）——编排器在 services 层需要它们，
    # 而 services 不能反向 import routers。路由与编排器共用同一份实现。

    @router.get(
        "/repos/{repo_id}/status",
        response_model=RepoStatusResponse,
        summary="E30 仓库状态（per-repo）",
        dependencies=_PROTECTED,
    )
    async def repo_status(
        repo_id: str,
        request: Request,
    ) -> RepoStatusResponse:
        """仓库状态卡数据源：``{connected, locked, capacity, last_error}``（按 repo_id 缓存）。"""
        cached = read_cached(repo_id)
        if cached is not None:
            return cached

        async with repo_status_lock(repo_id):
            cached = read_cached(repo_id)  # 双检：等锁期间可能已被别的请求刷新
            if cached is not None:
                return cached
            captured_generation = get_status_generation()  # 探测前捕获（P2⑥ fencing）
            status = await _probe_repo_status(request, repo_id)
            write_cached(repo_id, status, captured_generation=captured_generation)
            return status


    @router.get(
        "/repos/{repo_id}/keys",
        response_model=RepoKeysOut,
        summary="仓库密钥身份（只读；keys/ 是仓库唯一的明文文件）",
        dependencies=_PROTECTED,
    )
    async def repo_keys(
        repo_id: str,
        request: Request,
    ) -> RepoKeysOut:
        """``restic key list --json`` 的中性化视图（**不缓存**：安全判定不吃 TTL）。

        用途：确认 init 后的身份中性化是否生效、发现历史遗留的真实身份 key、识别多 key
        接入。只返回展示白名单字段（`id`/`id_full`/`user`/`host`/`created`/`created_tz`/
        `current`/`neutral`）——``data``（master key 密文）与 ``salt/N/r/p``（KDF 参数）
        一律不进响应。

        失败不抛 5xx：地址未配置 / 未初始化 / 锁残留都回 ``overall=unknown`` +
        ``probe_error``（与 E30 只读探测的既有口径一致，UI 必须显示原因而非空白）。
        """
        _validate_repo_id(repo_id)
        repos_repo: ReposRepo = request.app.state.repos_repo
        repo = await repos_repo.get(repo_id)
        if repo is None:
            raise RepoNotFoundError(repo_id)
        if not repo.url:
            return RepoKeysOut(repo_id=repo_id, probe_error="仓库地址未配置（请先填写仓库地址）")

        restic: ResticCmd = request.app.state.restic
        probe = await restic.probe(
            "key",
            repo_url=repo.url,
            repo_id=repo_id,
            args=WhitelistArgs(json_output=True, key_target="list"),
            timeout_seconds=KEY_OPERATION_TIMEOUT_SECONDS,
        )
        if probe.exit_code != 0:
            return RepoKeysOut(
                repo_id=repo_id,
                probe_error=probe.reason(KEY_OPERATION_TIMEOUT_SECONDS),
            )

        # restic 的 created 是按子进程 TZ 渲染的无时区字符串（build_env 注入 restic.tz
        # = config.timezone → settings.tz 回退），原样透出会与用户本地时间差出偏移且
        # 无从判断 → 把该 TZ 一并标注（不换算，C8）
        overall, items = classify_keys(
            parse_key_list(probe.lines), created_tz=request.app.state.restic.tz
        )
        return RepoKeysOut(
            repo_id=repo_id,
            overall=overall,
            keys=[RepoKeyOut.model_validate(item) for item in items],
            # 成功但读不到 key：仓库可能尚未初始化（空仓库上 key list 的行为随版本而异）
            probe_error=None if items else "未读取到任何密钥（仓库可能尚未初始化）",
        )


async def _probe_repo_status(request: Request, repo_id: str) -> RepoStatusResponse:
    """执行一次仓库探测（E30 的未缓存实现）。"""
    restic: ResticCmd = request.app.state.restic
    parser = request.app.state.parser
    repos_repo: ReposRepo = request.app.state.repos_repo

    repo = await repos_repo.get(repo_id)
    if repo is None:
        raise RepoNotFoundError(repo_id)
    if not repo.url:
        return RepoStatusResponse(
            configured=False, connected=False, locked=False, last_error="仓库地址未配置（请先填写仓库地址）"
        )

    probe = await restic.probe(
        "cat",
        repo_url=repo.url,
        repo_id=repo_id,
        args=WhitelistArgs(json_output=False, extra_positionals=("config",)),
        timeout_seconds=REPO_PROBE_TIMEOUT_SECONDS,
    )

    if probe.exit_code != 0:
        return RepoStatusResponse(
            connected=False,
            locked=_looks_locked(probe.lines),
            last_error=probe.reason(REPO_PROBE_TIMEOUT_SECONDS),
            failure_kind=probe.kind(),
        )

    # cat config 不申请锁（restic.py:533 实证），锁残留时它仍成功——不能据此判
    # locked=False。追加 probe_lock（snapshots 申请读锁，被锁时 exit 11）可靠识别
    # 遗留锁（含 CLI 强杀残留）。超时/截断保守置 False（fail-safe，不误报）；
    # 锁探测失败不影响 connected（连通性只由 cat config 决定）。
    # 凭据注入与 job_runner.ensure_no_stale_lock 同口径（probe_lock 不像 probe 自动取凭据）。
    #
    # 锁探测按仓库类型分三档（#12 裁决，2026-12-01）——探测动作本身会往仓库写读锁，
    # 超时强杀（SIGKILL，restic 来不及释放）可能自造它要检测的遗留锁：
    # - local：5s 短超时（REPO_LOCK_PROBE_TIMEOUT_SECONDS）。本地 snapshots 几乎瞬时，
    #   杀锁窗口极小；E30 是轮询端点，别按连通性探测的 15s 拖尾延迟。
    # - rclone:（唯一真正支持的远端）：15s 连通性档。慢远端 5s 很容易在锁文件落盘后
    #   被强杀；放宽到 15s 把自造锁压到「真挂死网络」才有。偶发自造锁的 hostname/PID/
    #   时间戳恰命中 decide_auto_unlock 的陈旧判据，会被任务前检
    #   （ensure_no_stale_lock）与启动期自动解锁兜底清掉——显示代价只是临时误报。
    # - 其余远端前缀（s3:/b2:/sftp:/azure:/gs:/rest:）：跳过探测。未真正支持/未实测
    #   的远端，不为它们引入自造锁风险面（远端陈旧锁仍由 ensure_no_stale_lock 兜底）。
    repo_type = derive_repo_type(repo.url)
    locked = False
    write_denied_hint: str | None = None
    if repo_type in _LOCK_PROBE_REPO_TYPES:
        try:
            lock_probe = await restic.probe_lock(
                repo_url=repo.url,
                repo_id=repo_id,
                env_extras=await restic.credential_extras(repo_id),
                timeout_seconds=_lock_probe_timeout(repo_type),
            )
            if not lock_probe.truncated:
                kind = lock_probe.kind()
                locked = kind == FAILURE_KIND_LOCKED
                if kind == FAILURE_KIND_LOCK_DENIED:
                    # #13：建锁失败（存储只读/凭据无写权限）不是锁残留——仓库其实
                    # 可读可用（cat config 已成功），locked=False 并给 last_error
                    # 指引权限方向，避免用户误走解锁（解锁解不掉权限问题）。
                    write_denied_hint = "仓库存储只读或凭据无写权限（建锁失败，非锁残留）"
        except (OSError, RuntimeError):
            # 探测本身失败（缺二进制 / 装配错误）→ 保守无锁，不让状态卡 500
            locked = False

    return RepoStatusResponse(
        connected=True,
        locked=locked,
        last_error=write_denied_hint,
        capacity=await _read_capacity(restic, parser, repo_url=repo.url, repo_id=repo_id),
    )


async def _read_capacity(
    restic: ResticCmd, parser: Any, *, repo_url: str, repo_id: str
) -> RepoCapacity:
    """``restic stats --mode raw-data --json`` 读取仓库容量（失败返回空容量，不影响 connected）。"""
    probe = await restic.probe(
        "stats",
        repo_url=repo_url,
        repo_id=repo_id,
        args=WhitelistArgs(json_output=True, stats_mode="raw-data"),
        timeout_seconds=REPO_STATS_TIMEOUT_SECONDS,
    )
    if probe.exit_code != 0:
        return RepoCapacity()
    blob = parser.parse_json_blob("\n".join(probe.lines))
    if not isinstance(blob, dict):
        return RepoCapacity()
    return RepoCapacity(
        size=_as_optional_int(blob.get("total_size")),
        snaps=_as_optional_int(blob.get("snapshots_count")),
    )


def _looks_locked(lines: list[str]) -> bool:
    """从探测失败输出里识别锁残留（避免为锁状态再打一次仓库）。"""
    joined = "\n".join(lines).lower()
    return any(keyword in joined for keyword in _LOCK_KEYWORDS)


def _as_optional_int(value: Any) -> int | None:
    """把 restic JSON 字段安全地转为可选整数。"""
    return int(value) if isinstance(value, int | float) else None
