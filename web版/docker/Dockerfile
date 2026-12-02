# 构建上下文为 web版/ 目录：
#   docker build -f docker/Dockerfile -t dolphin738/restic-web:1.1.0-restic0.19.1 .
# 说明：本镜像为单容器方案（方案 §2），restic 静态二进制随镜像固定版本（§4 D1）。

ARG RESTIC_VERSION=0.19.1
# 应用版本（与 frontend/package.json / backend/pyproject.toml / compose 镜像 tag 三处一致）。
# 发布打 tag 时由 ci-docker.sh 透传；本地直接构建取默认 1.1.0。
ARG APP_VERSION=1.1.0

FROM restic/restic:${RESTIC_VERSION} AS restic-src

# ---- 前端构建阶段 ----
# 单容器方案（方案 §2）：SPA 产物打进同一镜像，由 FastAPI 在 8000 端口与 API 一起提供，
# 不引入 nginx 等第二个进程。构建期依赖（node/pnpm/node_modules）只留在本阶段，不进运行时镜像。
# 用与 CI 前端验证段完全相同的镜像（node:26 LTS，Debian），避免 musl 下原生依赖（esbuild 等）行为差异。
# 2026-11-19 依赖统一升级：node 22 → 26（26.13.0 起为 LTS「Lithium」）。
# 注意：Node 25 起 Corepack **不再随发行版分发**（node:26 镜像内 `corepack` = exit 127），
# 且 pnpm 官方已不建议用 Corepack 安装；改用 npm 固定 pnpm 版本，锁死以保构建可重复。
FROM node:26 AS frontend-build
WORKDIR /fe
COPY frontend/package.json frontend/pnpm-lock.yaml frontend/pnpm-workspace.yaml ./
RUN npm install -g pnpm@12.21.0 \
 && pnpm install --frozen-lockfile
COPY frontend/ ./
RUN pnpm run build

# ---- 共用基座：运行期依赖 + restic 二进制，deps 与最终阶段都从这里派生 ----
# 多阶段构建（ADR 0007）：编译器只在独立的 deps 阶段出现，该阶段整体不进最终镜像。
# deps 与最终阶段同为 FROM base（同一 Alpine / Python 版本），保证 deps 阶段编译出的 .so
# 与最终阶段 ABI 兼容；venv 内 python 指向 /usr/local/bin/python，两阶段路径一致。
FROM python:3.13-alpine3.24 AS base

# restic 版本与（可选）校验位数：RESTIC_SHA256 非空时执行 sha256sum -c 校验
ARG RESTIC_SHA256=""
# rclone 版本钉死：apk 默认不锁版本，同一份 Dockerfile 会在不同时间构建出不同 rclone 行为。
# 实测 alpine3.24 community 源现为 1.75.2-r0（此前 compose 注释记的 v1.60.1 已失真）。
ARG RCLONE_VERSION=1.75.2-r0

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=UTC \
    DATA_DIR=/data \
    CACHE_DIR=/cache/restic \
    PORT=8000

# restic 官方静态二进制（版本由 ARG 固定，随镜像原子发布）
COPY --from=restic-src /usr/bin/restic /usr/local/bin/restic

# postgresql-client：始终跟随 Alpine stable 源收录的最新稳定 GA 大版本（方案 v2.3.3）
# mysql-client（MariaDB 系）、tzdata（zoneinfo 依赖）、wget（HEALTHCHECK）
# rclone（A1 万能后端）：restic 的 rclone: 仓库按需拉起 `rclone serve restic --stdio` 子进程
#   （R-022 §3 生命周期结论：不常驻、命令结束即退出）；版本由 RCLONE_VERSION 钉死
#   （2026-11-04 起；此前跟随 Alpine stable 源，升级登记见 docs/依赖升级指南.md）
# openssh-client（A1 sftp 后端）：restic 的 sftp 仓库经系统 ssh 子进程免密登录
#   （location.NoPassword——无密码 env；私钥/known_hosts 由宿主机挂载，见部署指南）
# libffi：cffi 等编译产物的运行期依赖（ADR 0007，从 deps 阶段移入的运行库清单）
RUN apk add --no-cache tzdata wget postgresql-client mysql-client "rclone=${RCLONE_VERSION}" openssh-client libffi \
    && if [ -n "${RESTIC_SHA256}" ]; then \
         echo "${RESTIC_SHA256}  /usr/local/bin/restic" | sha256sum -c - ; \
       else \
         restic version ; \
       fi

WORKDIR /app

# ---- 依赖阶段（会被丢弃，不进最终镜像）----
# 编译器只在这里出现：uv 默认策略是有 wheel 用 wheel、否则从 sdist 现场编译；
# build-base/libffi-dev 供可能的源码编译使用，编好的 /app/.venv 拷进最终阶段。
FROM base AS deps
RUN apk add --no-cache --virtual .build-deps build-base libffi-dev
COPY backend/pyproject.toml backend/uv.lock /app/
# 依赖与源码：pyproject.toml + uv.lock 为依赖唯一事实来源（锁定安装，构建可重复）
# 用完即删：uv 二进制与 uv 缓存都在同一 RUN 层内移除，不进产物（否则 +25MB）
RUN pip install --no-cache-dir uv \
 && uv sync --frozen --no-dev --no-install-project --no-cache \
 && pip uninstall --yes uv \
 && apk del .build-deps

# ---- 最终运行阶段 ----
FROM base

# LABEL 用版本参数；ARG 不跨阶段继承，此处重新声明（构建时由 ci-docker.sh 透传）
ARG APP_VERSION=1.1.0
ARG RESTIC_VERSION=0.19.1
LABEL org.opencontainers.image.title="restic-web" \
      org.opencontainers.image.description="restic-docker-backup Web 管理端（FastAPI + restic 静态二进制）" \
      org.opencontainers.image.version="${APP_VERSION}-restic${RESTIC_VERSION}" \
      org.opencontainers.image.licenses="AGPL-3.0-or-later" \
      org.opencontainers.image.source="https://cnb.cool/dolphin738/restic-docker-backup"

# uv sync 建在 /app/.venv，应用依赖全部来自锁文件（在 deps 阶段编好）
COPY --from=deps /app/.venv /app/.venv
ENV PATH="/app/.venv/bin:${PATH}"
COPY backend/app /app/app

# 前端 SPA 产物：由 FastAPI 挂在 "/" 提供（settings.static_dir=/app/webroot）
COPY --from=frontend-build /fe/dist /app/webroot

COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh \
    && mkdir -p /data /cache/restic /restore \
    && adduser -D -u 1000 backup

# 兜底安全默认：仅当 compose 未显式指定 user 时生效（方案 §4：compose 默认显式指定 0:0）
USER backup

EXPOSE 8000

# HEALTHCHECK 打到 /api/health（E04，免鉴权）。
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD wget -qO- "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1 || exit 1

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
