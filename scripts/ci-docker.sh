#!/usr/bin/env bash
# =============================================================================
# CI 手动流水线的 docker 构建/推送脚本（由仓库根 .cnb.yml web_trigger 调用）
#
# 用法：bash scripts/ci-docker.sh all
#   all      = build + push-cnb + push-hub（顺序执行，build 失败即整体失败）
#
# 依赖的环境变量（CNB 流水线自动注入）：
#   CNB_DOCKER_REGISTRY / CNB_REPO_SLUG_LOWERCASE / CNB_COMMIT_SHORT
#   DOCKERHUB_USER / DOCKERHUB_TOKEN / DOCKERHUB_NAMESPACE（经 imports 注入；
#     未配置时 Docker Hub 推送自动跳过）
#   RESTIC_VERSION（默认 0.19.1，与 web版/docker/Dockerfile 的 ARG 同源）
#   PUSH_MAX_ATTEMPTS / PUSH_RETRY_DELAY（可选，仅用于调参/本地测试；见下方重试说明）
#
# docker push 可靠性：仅对瞬时网络错误/超时做有限重试（默认最多 3 次，退避 5s→10s）。
# 认证失败、404、权限不足、引用格式错误等确定性错误不重试；重试耗尽仍以非零退出码使 CI 变红。
#
# 标签策略（方案 §4/§8、架构 §10.2）：
#   固定 = sha 短标签 + latest；HEAD 有 git tag 时追加 <app>-restic<restic> 双版本标签
# =============================================================================
set -euo pipefail

ACTION="${1:?usage: ci-docker.sh all}"
RESTIC_VERSION="${RESTIC_VERSION:-0.19.1}"
# 瞬时网络错误有限重试参数（默认 3 次；退避 5s、10s）
PUSH_MAX_ATTEMPTS="${PUSH_MAX_ATTEMPTS:-3}"
PUSH_RETRY_DELAY="${PUSH_RETRY_DELAY:-5}"
# 应用版本默认取 frontend/package.json（与 pyproject.toml、compose tag 三处同源），
# HEAD 打了 git tag 时由 resolve_tags 用 tag 值覆盖，保证镜像 LABEL 与发布 tag 一致。
APP_VERSION="$(grep -m1 '"version"' "$(cd "$(dirname "$0")/.." && pwd)/web版/frontend/package.json" | sed -E 's/.*"version"[[:space:]]*:[[:space:]]*"([^"]+)".*/\1/')"
CNB_IMG="${CNB_DOCKER_REGISTRY}/${CNB_REPO_SLUG_LOWERCASE}"
HUB_IMG="${DOCKERHUB_NAMESPACE:-}/restic-web"
CTX="$(cd "$(dirname "$0")/.." && pwd)/web版"   # 构建上下文 = web版/（AGENTS.md 约定）
TAG_FILE="$(pwd)/.ci-image-tags"

resolve_tags() {
  : > "$TAG_FILE"
  # 固定标签：sha 短标签 + latest
  printf '%s\n' "${CNB_IMG}:${CNB_COMMIT_SHORT}" >> "$TAG_FILE"
  printf '%s\n' "${CNB_IMG}:latest" >> "$TAG_FILE"
  # Docker Hub（已配置时）
  if [ -n "${DOCKERHUB_NAMESPACE:-}" ]; then
    printf '%s\n' "${HUB_IMG}:${CNB_COMMIT_SHORT}" >> "$TAG_FILE"
    printf '%s\n' "${HUB_IMG}:latest" >> "$TAG_FILE"
  fi
  # 条件标签：HEAD 恰好是某个 git tag 的目标时 → 双版本 <app版本>-restic<restic版本>
  # （发布语义：只对显式打 tag 的 commit 出发布标签，日常构建不出）
  git fetch --tags origin 2>/dev/null || true   # CI 检出可能不带 tags，补拉（失败不阻断）
  if app_version=$(git describe --tags --exact-match HEAD 2>/dev/null); then
    app_version="${app_version#v}"
    APP_VERSION="${app_version}"   # 打 tag 构建时镜像 LABEL 用 tag 版本
    vtag="${app_version}-restic${RESTIC_VERSION}"
    printf '%s\n' "${CNB_IMG}:${vtag}" >> "$TAG_FILE"
    if [ -n "${DOCKERHUB_NAMESPACE:-}" ]; then
      printf '%s\n' "${HUB_IMG}:${vtag}" >> "$TAG_FILE"
    fi
    echo "发布双版本标签：${vtag}"
  else
    echo "当前 commit 无 git tag，跳过双版本标签"
  fi
}

do_build() {
  local args=()
  while IFS= read -r t; do
    [ -n "$t" ] && args+=("-t" "$t")
  done < "$TAG_FILE"
  docker build -f "${CTX}/docker/Dockerfile" \
    --build-arg "RESTIC_VERSION=${RESTIC_VERSION}" \
    --build-arg "APP_VERSION=${APP_VERSION}" \
    "${args[@]}" \
    "$CTX"
}

# 判断 docker push 的失败是否属于可重试的瞬时网络错误。
# 参数：$1 = 合并 stdout/stderr 的 push 日志路径
# 返回：0 = 瞬时网络错误（可重试）；1 = 确定性错误或未知错误（不可重试，立即红）
is_transient_push_error() {
  local log_file="$1"
  local pattern

  # 确定性错误优先判定：命中任一即不可重试，绝不吞掉鉴权/权限/引用/参数错误
  local deterministic=(
    'unauthorized' 'authentication required' 'access denied' 'permission denied'
    'denied:' '401 unauthorized' '403 forbidden' '404 not found'
    'manifest unknown' 'name unknown' 'invalid reference format'
    'tag does not exist' 'repository does not exist' 'no such host'
  )
  for pattern in "${deterministic[@]}"; do
    if grep -Fqi -- "$pattern" "$log_file"; then
      return 1
    fi
  done

  # 瞬时网络错误特征：registry 头部超时、连接重置/拒绝、TLS 握手超时、DNS 临时失败等
  local transient=(
    'timeout awaiting response headers' 'i/o timeout' 'io timeout'
    'connection reset' 'connection refused' 'connection timed out'
    'TLS handshake timeout' 'dial tcp' 'network is unreachable'
    'context deadline exceeded' 'temporary failure in name resolution'
    'unexpected EOF' 'unexpected connection close' 'transport is closing'
    '503 service unavailable' '504 gateway timeout'
  )
  for pattern in "${transient[@]}"; do
    if grep -Fqi -- "$pattern" "$log_file"; then
      return 0
    fi
  done

  # 未识别的错误一律不重试（保守：绝不掩盖真实失败）
  return 1
}

# 带有限重试的 docker push；重试耗尽或非瞬时错误均返回非零，由 set -e 让 CI 变红。
docker_push_with_retry() {
  local img="$1"
  local attempt=1
  local delay="${PUSH_RETRY_DELAY}"
  local rc=0
  local log_file
  log_file="$(mktemp "${TMPDIR:-/tmp}/ci-docker-push.XXXXXX")"

  while [ "$attempt" -le "$PUSH_MAX_ATTEMPTS" ]; do
    echo ">>> docker push ${img}（第 ${attempt}/${PUSH_MAX_ATTEMPTS} 次）"
    rc=0
    docker push "$img" 2>&1 | tee "$log_file" || rc=$?
    if [ "$rc" -eq 0 ]; then
      rm -f "$log_file" || true
      return 0
    fi
    if [ "$attempt" -ge "$PUSH_MAX_ATTEMPTS" ] || ! is_transient_push_error "$log_file"; then
      echo "!!! docker push 失败（退出码 ${rc}），不重试：${img}" >&2
      rm -f "$log_file" || true
      return "$rc"
    fi
    echo "!!! 瞬时网络错误，${delay}s 后重试：${img}" >&2
    sleep "$delay"
    delay=$((delay * 2))
    attempt=$((attempt + 1))
  done

  rm -f "$log_file" || true
  return 1
}

do_push_cnb() {
  while IFS= read -r img; do
    case "$img" in "${CNB_DOCKER_REGISTRY}/"*) docker_push_with_retry "$img" ;; esac
  done < "$TAG_FILE"
}

do_push_hub() {
  if [ -z "${DOCKERHUB_NAMESPACE:-}" ]; then
    echo "未配置 Docker Hub 凭据（dolphin738/my:docker.yml），跳过推送"
    return 0
  fi
  echo "${DOCKERHUB_TOKEN}" | docker login -u "${DOCKERHUB_USER}" --password-stdin
  while IFS= read -r img; do
    case "$img" in "${DOCKERHUB_NAMESPACE}/"*) docker_push_with_retry "$img" ;; esac
  done < "$TAG_FILE"
  docker logout
}

case "$ACTION" in
  all)
    resolve_tags
    do_build
    do_push_cnb
    do_push_hub
    ;;
  build)     resolve_tags; do_build ;;
  push-cnb)  do_push_cnb ;;
  push-hub)  do_push_hub ;;
  *) echo "未知动作：$ACTION（可选 all/build/push-cnb/push-hub）" >&2; exit 2 ;;
esac
