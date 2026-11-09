/** 与后端 app/schemas/api_schemas.py 一一对应的响应类型（§5.0 / §5.1）。 */

import type { ExcludeSpec } from '@/utils/excludeSpec'

export type JobStatus = 'pending' | 'running' | 'success' | 'failed' | 'interrupted' | 'cancelled'
export type JobType = 'backup' | 'restore' | 'forget' | 'check' | 'unlock' | 'init' | 'dump' | 'repair' | 'recover' | 'prune'

/** 统一错误响应体（所有非 2xx）。 */
export interface ErrorBody {
  code: string
  message: string
  data: Record<string, unknown> | null
}

/** 通用成功响应体（登出 / 改密）。 */
export interface OkResponse {
  code: string
}

/** 列表分页壳：?limit=&offset= → items/total/limit/offset（禁止前端自拼游标）。 */
export interface Page<T> {
  items: T[]
  total: number
  limit: number
  offset: number
}

/** E04 健康检查。 */
export interface HealthResponse {
  status: string
  db: string
}

/** E03 会话信息。 */
export interface MeResponse {
  authenticated: boolean
  must_change_password: boolean
  user: string
}

/** 首启一次性随机密码。 */
export interface BootstrapResponse {
  password: string
  must_change_password: boolean
  warning: string
}

/** E14 任务详情。 */
export interface JobOut {
  id: string
  type: JobType
  status: JobStatus
  trigger: string
  policy_id: number | null
  /** R-023：该 job 归属的仓库（后端缺省 `default`，恒存在）。 */
  repo_id: string
  /** R-026：该 job 由哪个备份任务产生（legacy job 为 null；删除任务后置 null）。 */
  task_id: number | null
  snapshot_id: string | null
  bytes_done: number | null
  files_done: number | null
  skipped_count: number
  last_event_id: number
  log_path: string
  summary: string | null
  started_at: string | null
  finished_at: string | null
  exit_code: number | null
  created_at: string
}

/** E30 仓库状态（服务端 30s 缓存）。 */
export interface RepoCapacity {
  size: number | null
  snaps: number | null
}

/** R-023 设置仓库密码请求（password 为空 = 后端生成强随机密码）。 */
export interface RepoPasswordRequest {
  /** 空/null → 后端生成；非空 → 按此值写入（响应不回显）。 */
  password?: string | null
  /** 密码文件已存在时也覆盖——后端仅在仓库当前打不开（密码错误等）时接受。 */
  force?: boolean
}

/** R-023 设置仓库密码结果（password 仅 generated 时一次性回显）。 */
export interface RepoPasswordResponse {
  ok: boolean
  /** 本次是否为后端生成（决定 password 是否回显）。 */
  generated: boolean
  /** 仅 generated=true 时非空：**一次性展示**，不落库、不落日志。 */
  password: string | null
  /** 容器内路径（供运维在宿主机挂载点定位该文件）。 */
  path: string
}

export interface RepoStatusResponse {
  /** repo.url 是否已配置（L3：未配置与连接失败分色——warning / error）。 */
  configured: boolean
  connected: boolean
  locked: boolean
  capacity: RepoCapacity
  last_error: string | null
  /** 结构化失败分类（locked/password/not_initialized/credentials/network/timeout/unknown）；
   *  connected=true 时为 null——行内「初始化 / 重设密码」按钮判定的唯一依据。 */
  failure_kind: string | null
}

/** 仓库密钥身份的一条记录（GET /api/repos/{id}/keys）。
 *
 * 只含展示字段：`data`（master key 密文）与 KDF 参数 `salt/N/r/p` **不经 API 下发**
 * （它们是暴破难度指纹，对用户无操作价值）。
 */
export interface RepoKeyOut {
  /** 8 位短 id（与 `restic key list` 表格列一致）。 */
  id: string
  /** 完整 64 位 hex（复制到 CLI 排障，如 `restic key remove`）。 */
  id_full: string
  user: string
  host: string
  created: string
  /** restic 的 created 按子进程时区渲染且无时区标记 → 后端带上该时区（默认 UTC）。
   *  原样显示即可（不做换算，避免展示层引入第二套时间语义）。 */
  created_tz: string
  /** 是否为当前访问仓库所用的 key（restic 保证唯一）。 */
  current: boolean
  /** user/host 是否均为中性值（`svc-backup@repo`）。 */
  neutral: boolean
}

/** 仓库密钥身份整体状态：neutralized / exposing / mixed / unknown。 */
export type RepoKeysOverall = 'neutralized' | 'exposing' | 'mixed' | 'unknown'

/** 只读密钥身份（`restic key list --json` 的展示子集）。 */
export interface RepoKeysOut {
  repo_id: string
  overall: RepoKeysOverall
  keys: RepoKeyOut[]
  /** 探测失败原因；非空时 keys 必为空（UI 须显示原因，不留空白）。 */
  probe_error: string | null
}

/** R-023 仓库输出（repos 表事实源；type 派生不落库，passfile_status 只读派生）。 */
export interface RepoOut {
  id: string
  name: string
  type: string
  url: string | null
  host_tag: string | null
  url_source: string
  host_tag_source: string
  passfile_status: string
  created_at: string
}

/** R-023 新建仓库请求（url/host_tag 可空，日后再补）。 */
export interface RepoCreateRequest {
  /** A8：可选；留空（null/空串）时服务端生成 r<YYMMDD>-xxxxxx。 */
  id?: string | null
  name: string
  url?: string | null
  host_tag?: string | null
}

/** A8 服务端生成的候选仓库标识（r<YYMMDD>-<6 位随机>），供新建向导预填。 */
export interface RepoIdSuggestion {
  id: string
}

/** R-023 更新仓库请求（三态：null=不变 / ""=清除 / 非空=设置）。 */
export interface RepoUpdateRequest {
  name?: string | null
  url?: string | null
  host_tag?: string | null
}

/** SSE 事件负载：event: progress */
export interface JobProgressPayload {
  event_id?: number
  percent?: number | null
  bytes_done?: number | null
  total_bytes?: number | null
  files_done?: number | null
  total_files?: number | null
  skipped_delta?: number
}

/** SSE 事件负载：event: log（FileRecord 带 path/name，LogLine 带 text） */
export interface JobLogPayload {
  event_id?: number
  path?: string
  name?: string
  text?: string
}

/** SSE 终态负载：event: done / event: error */
export interface JobDonePayload {
  status: JobStatus
  exit_code: number | null
  snapshot_id: string | null
  skipped_count: number
  bytes_done: number | null
  files_done: number | null
  summary: string | null
}

/** E12 触发任务响应（202）。 */
export interface JobCreateResponse {
  id: string
  status: JobStatus
  type: JobType
}

/** 任务历史「立即清理」响应（裁决5：仅清 jobs 终态行与任务日志，不触碰审计日志）。 */
export interface JobCleanupResponse {
  jobs_deleted: number
  log_files_deleted: number
  log_bytes_freed: number
  jobs_days: number
  logs_days: number
}

/** E27 任务日志尾部。 */
export interface JobLogResponse {
  id: string
  log_path: string
  tail_bytes: number
  content: string
  truncated: boolean
}

/** E29 仓库连通性测试（失败不静默：ok=false + reason）。 */
export interface RepoTestResponse {
  ok: boolean
  latency_ms: number
  reason: string | null
  /** 结构化失败分类（同 RepoStatusResponse.failure_kind）；成功时为 null。 */
  failure_kind: string | null
}

/** A1 rclone 只读探测（Q17：不生成、不编辑、不展示 conf 内凭据）。 */
export interface RcloneRemotesOut {
  /** rclone 二进制可用且探测成功（与 conf 是否存在无关）。 */
  available: boolean
  /** conf 文件在容器内真实存在。 */
  conf_present: boolean
  /** 生效的 conf 路径（RCLONE_CONFIG 设置值；未设置为 null）。 */
  conf_path: string | null
  /** 远端名清单（已去行尾冒号）。 */
  remotes: string[]
  /** 不可用/缺 conf 时的可操作原因。 */
  reason: string | null
  /** conf 已启用 rclone 配置加密（后端 RcloneRemotesOut 同名字段）。 */
  conf_encrypted: boolean
  /** conf 已加密但当前口令无法解开（锁死态：除解锁外禁止写入）。 */
  conf_locked: boolean
}

// ---------------------------------------------------------------- rclone 配置管理

/** rclone conf 单段只读视图（**凭据零回显**：只给非凭据参数 + has_* 布尔 + 形态布尔）。 */
export interface RcloneConfigItem {
  /** 段名（远端名）。 */
  remote: string
  /** conf 段 type（未注册类型也展示，前端灰显不可编辑）。 */
  type: string
  /** type 在注册表内 → 可字段级编辑（一期 crypt / webdav）。 */
  managed: boolean
  /** 非凭据参数（managed 段才有；非 managed 段恒空）。 */
  params: Record<string, string>
  /** 凭据键 → 是否已配置（不含值）。 */
  has_credentials: Record<string, boolean>
  /**
   * 凭据键 → 落盘形态是否 obscure 产物（方案 A sidecar 记录；null = 形态未知——
   * 非本服务写入 / conf 被外部改过，就地转换会跳过）。
   */
  credential_obscured?: Record<string, boolean | null>
  /**
   * 直接引用本 remote 的仓库数（含归档仓库）。
   *
   * ``>0`` 时禁止删除（删除保护方案 P0，裁决 1）：删除会让这些仓库的快照
   * 全部无法打开/恢复。
   */
  used_by_repos?: number
}

/** rclone 远端占用明细（删除保护方案 P0，裁决 2/4）：引用仓库 + crypt 传递依赖。 */
export interface RcloneRemoteUsageOut {
  /** 远端名。 */
  remote: string
  /** 直接引用该 remote 的仓库。 */
  repos: { id: string; name: string }[]
  /** 以该 remote 为底层的 crypt 段名（传递依赖）。 */
  dependent_remotes: string[]
  /** 该 remote 自身是否 crypt 类型。 */
  crypt: boolean
}

/** 仓库占用明细（删除保护方案 P1，裁决 5/6）：镜像引用 + 快照**总条数**。 */
export interface RepoUsageOut {
  repo_id: string
  /** 把本仓当镜像目的地的任务（非空 → 后端删除 409 REPO_IN_USE_AS_MIRROR）。 */
  mirror_refs: { id: number; name: string }[]
  /** 仓库内快照总条数；null = 此刻不可知（**不可当 0 展示**）。 */
  snapshot_total: number | null
}

/** 批量改指向结果（把引用某 remote 的仓库切到另一个 remote）。 */
export interface RepoRepointOut {
  old_remote: string
  new_remote: string
  repos: { id: string; url: string }[]
}

/** 归档的 rclone 配置段（**永远没有值**：只有键名清单，后端零回显）。 */
export interface RcloneArchiveItemOut {
  remote: string
  type: string
  deleted_at: string
  /** 删除时刻被多少个仓库 url 引用（0 = 删时无引用）。 */
  used_by_repos: number
  /** 该段的键名清单（可安全展示；不含值）。 */
  keys: string[]
}

export interface RcloneArchivesOut {
  items: RcloneArchiveItemOut[]
}

/** 归档仓库（可一键恢复：行、凭据、密码文件都还在）。 */
export interface ArchivedRepoOut {
  repo_id: string
  name: string
  type: string
  url: string | null
  archived_at: string
  passfile_status: string
}

/** 墓碑（归档记录）：只记「这里曾经有过什么」，不含密码与凭据。 */
export interface RepoTombstoneOut {
  repo_id: string
  name: string
  type: string
  url_display: string | null
  archived_at: string
  /** 归档时快照数；null = 当时不可知。 */
  snapshot_count: number | null
  /** 走过 purge_disk：目录内容 + 密码文件已销毁，不可恢复。 */
  data_destroyed: boolean
  /** 非空 = ID 已释放（新仓库可复用该 id）。 */
  released_at: string | null
}

export interface ArchiveListOut {
  repos: ArchivedRepoOut[]
  tombstones: RepoTombstoneOut[]
}

/** rclone conf 全段查询快照。 */
export interface RcloneConfigsOut {
  conf_path: string
  conf_present: boolean
  configs: RcloneConfigItem[]
  /** rclone 可用（不可用时 reason 带可操作原因，列表为空）。 */
  available: boolean
  reason: string | null
  /** conf 已启用 rclone 配置加密（后端 RcloneConfigsOut 同名字段）。 */
  conf_encrypted: boolean
  /** conf 已加密但当前口令无法解开（锁死态：除解锁外禁止写入）。 */
  conf_locked: boolean
}

// ---------------------------------------------------------------- rclone conf 加密口令（三态）

/** GET /api/rclone/conf-encryption：三态 + 口令文件存在性（口令明文永不回显）。 */
export interface RcloneConfEncryptionOut {
  conf_encrypted: boolean
  conf_locked: boolean
  password_present: boolean
  conf_path: string
  pass_path: string
}

/** POST .../enable：省略或 null = 后端生成 32 位；空串由后端 422 拒绝。
 *  backup 省略即 true：把启用前的明文 conf 写到 <passfile_root>/conf-backup.conf。 */
export interface RcloneConfEnableRequest {
  password?: string | null
  backup?: boolean
}

/** POST .../rekey：新旧口令均不得为空。 */
export interface RcloneConfRekeyRequest {
  old_password: string
  new_password: string
}

/** POST .../disable：停用加密需当前口令。 */
export interface RcloneConfDisableRequest {
  current_password: string
}

/** POST .../unlock：锁死态恢复可解态需现有口令。 */
export interface RcloneConfUnlockRequest {
  password: string
}

/** enable / rekey 的一次性明文（只在本次响应体出现，不进日志/审计）。 */
export interface RcloneConfPasswordOnceOut {
  code: string
  password_once: string | null
}

/** 新增/编辑 rclone conf 段请求（params 只接受注册表内已知键）。 */
export interface RcloneConfigWriteRequest {
  type: string
  params: Record<string, string>
  /**
   * 提交的凭据**本身已是** rclone 混淆产物（从别处复制来的串）→ 原样落盘（`--no-obscure`）。
   * 默认 false = 按明文提交，服务端混淆一次后落盘（`--obscure`）。
   *
   * 落盘形态**恒为混淆**（裁决 17）：明文写进 conf 对 crypt/webdav 一律不可用
   * （rclone 实测 `failed to decrypt password`），故不再提供「明文存储」选项。
   */
  value_obscured?: boolean
}

/** 写操作结果（凭据零回显）。 */
export interface RcloneConfigWriteOut {
  remote: string
  type: string
  conf_path: string
  /** create | update | delete */
  action: string
  remotes_after: string[]
}

/**
 * E06 配置项：敏感项只回 has_value + source，不回明文。
 *
 * 三态（degraded 与 has_value 组合区分，互不混淆）：没配过 = has_value:false 且
 * degraded:false；有值 = has_value:true；失效 = has_value:false 且 degraded:true
 * （该键的密钥源读不出来，degraded_reason 给原因，不当作「没配过」）。
 */
export interface ConfigItem {
  key: string
  value: string | null
  has_value: boolean
  source: 'ui' | 'env'
  sensitive: boolean
  degraded: boolean
  degraded_reason: string | null
}

/** E06 配置读。 */
export interface ConfigResponse {
  items: ConfigItem[]
  passfile_status: string
}

/** E05 目录浏览条目（display_path 为原路径语义）。 */
export interface SourceItem {
  name: string
  type: string
  display_path: string
  /** 是否为容器挂载点（供源树节点徽章）。 */
  is_mountpoint: boolean
}

/** E05 目录浏览响应（游标分页；mounts 仅根目录请求返回，供快跳 chips）。 */
export interface SourceBrowseResponse {
  path: string
  items: SourceItem[]
  mounts: string[]
  next_cursor: string | null
}

/** E33 文件系统条目：path 为容器绝对路径，is_mountpoint 标注其为挂载点。 */
export interface FsItem {
  name: string
  type: string
  path: string
  is_mountpoint: boolean
}

/** E33 浏览响应；mounts 为容器挂载点列表（根目录请求才有，供快跳使用）。 */
export interface FsBrowseResponse {
  path: string
  items: FsItem[]
  mounts: string[]
  next_cursor: string | null
}

/** E33 创建目录响应；created=false = 目标目录已存在（幂等成功，不是错误）。 */
export interface FsMkdirResponse {
  path: string
  created: boolean
}

/** E32 内置排除集（只读）。items/core 为容器前缀形态（wire 兼容保留）；
 * display_items/display_core 是剥好前缀的展示形态，前端只用这俩。 */
export interface ExclusionsResponse {
  items: string[]
  core: string[]
  display_items: string[]
  display_core: string[]
  total: number
}

/** E31 / E36 dry-run 预览条目。 */
export interface DryRunItem {
  path: string
  display_path: string
  /** dir | file。restic `--verbose` 用路径尾斜杠标记目录，后端已归一。
   *  **不能靠「有子路径」反推**：空目录（仓库分片目录 data/00… 大多为空）没有子路径。 */
  type: string
  size: number | null
}

/** E31 黄色警告（伪文件系统目录名，不拦截）。 */
export interface DryRunWarning {
  type: string
  path: string
}

/** E31 dry-run 响应。 */
export interface DryRunResponse {
  items: DryRunItem[]
  warnings: DryRunWarning[]
  truncated: boolean
  error: string | null
}

/** E08 策略输出。 */
export interface PolicyOut {
  id: number
  name: string
  is_default: boolean
  enabled: boolean
  tag: string | null
  sources: string[]
  excludes: string[]
  keep_last: number
  keep_hourly: number
  keep_daily: number
  keep_weekly: number
  keep_monthly: number
  keep_yearly: number
  group_by: string
  cron: string | null
  one_file_system: boolean
  compression: string
  check_sample_ratio: number
  prune_interval_days: number
  limit_up: number
  limit_down: number
  last_run_at: string | null
  created_at: string
  updated_at: string
}

/** E09/E10 策略写请求体（is_default 由服务端控制，不接受客户端指定）。 */
export interface PolicyUpsertRequest {
  name: string
  enabled: boolean
  tag: string | null
  sources: string[]
  excludes: string[]
  keep_last: number
  keep_hourly: number
  keep_daily: number
  keep_weekly: number
  keep_monthly: number
  keep_yearly: number
  group_by: string
  cron: string | null
  one_file_system: boolean | null
  compression: string
  check_sample_ratio: number
  prune_interval_days: number
  limit_up: number
  limit_down: number
}

// ---------------------------------------------------------------- 多备份任务（R-026，增量设计 §2）

/** E34 卡片状态（派生，无状态机列）：paused > 活跃 job > 最近 backup 终态 > never_run。 */
export type TaskCardStatus =
  | 'paused'
  | 'running'
  | 'pending'
  | 'success'
  | 'failed'
  | 'interrupted'
  | 'cancelled'
  | 'never_run'

/** E34 任务卡片输出（仪表盘列表）。 */
export interface TaskCard {
  id: number
  name: string
  enabled: boolean
  /** 自动生成只读：task-<id>。 */
  tag: string
  cron: string | null
  status: TaskCardStatus
  last_run_at: string | null
  /** 最近一次 backup job 终态（success/failed/interrupted/cancelled）。 */
  last_result: string | null
  /** 最近一次终态 backup 的耗时（毫秒）；无则 null。 */
  last_duration_ms: number | null
  /** 该任务快照数（按 task.tag 分组计数）；不可知为 null（不可退化成 0）。 */
  snapshot_count: number | null
  /** 任务级限速（KiB/s，0=不限）；状态条只读展示（owner 2026-10-22 任务级裁决）。 */
  limit_up: number
  /** 任务级限速（KiB/s，0=不限）。 */
  limit_down: number
  /** null = 仅手动或已暂停。 */
  next_run_at: string | null
  /** 有活跃 job 时非空（卡片内联进度/取消/日志入口）。 */
  running_job_id: string | null
  /** true 时 UI 拦截 Start，引导去 dry-run 预览（R-026-08）。 */
  dry_run_pending: boolean
  /** 保留清理到期提示（只提示，不自动执行）。 */
  prune_due: boolean
  updated_at: string
}

/** E34b 任务详情/编辑预填（sources/excludes 为容器形态，display_* 为展示形态，前端只用 display_*）。 */
export interface BackupTask {
  id: number
  repo_id: string
  name: string
  enabled: boolean
  tag: string
  sources: string[]
  display_sources: string[]
  excludes: string[]
  display_excludes: string[]
  /** 批次② 结构化过滤条件（后端回传；旧任务/未持久化时缺省，前端由 excludes 反推）。 */
  exclude_spec?: ExcludeSpec
  keep_last: number
  keep_hourly: number
  keep_daily: number
  keep_weekly: number
  keep_monthly: number
  keep_yearly: number
  /** A2 时间线保留（restic duration，如 1y5m7d2h；空串 = 未启用）。 */
  keep_within: string
  keep_within_hourly: string
  keep_within_daily: string
  keep_within_weekly: string
  keep_within_monthly: string
  keep_within_yearly: string
  /** A2 --keep-tag 清单（命中任一的快照保留；空数组 = 未启用）。 */
  keep_tags: string[]
  group_by: string
  cron: string | null
  one_file_system: boolean
  compression: string
  check_sample_ratio: number
  prune_interval_days: number
  limit_up: number
  limit_down: number
  /** C3 调度触发失败后的最大重试次数（0 = 不重试，上限 5）。 */
  retry_count: number
  /** C4 多目的地：备份成功后镜像到的仓库 id（空数组 = 单目的地）。 */
  mirror_repo_ids: string[]
  dry_run_pending: boolean
  last_run_at: string | null
  created_at: string
  updated_at: string
}

/** E35/E35b 任务写请求体（全量语义，无 tag 字段——服务端生成）。 */
export interface TaskUpsertRequest {
  name: string
  enabled: boolean
  /** 展示形态（如 /etc）；服务端归一为容器形态入库。 */
  sources: string[]
  excludes: string[]
  /** 批次② 结构化过滤条件（快捷卡 + 规则）；后端据此展平并持久化。 */
  exclude_spec?: ExcludeSpec
  keep_last: number
  keep_hourly: number
  keep_daily: number
  keep_weekly: number
  keep_monthly: number
  keep_yearly: number
  /** A2 时间线保留（restic duration，如 1y5m7d2h；空串 = 未启用）。 */
  keep_within: string
  keep_within_hourly: string
  keep_within_daily: string
  keep_within_weekly: string
  keep_within_monthly: string
  keep_within_yearly: string
  /** A2 --keep-tag 清单（命中任一的快照保留；空数组 = 未启用）。 */
  keep_tags: string[]
  group_by: string
  /** 空串按缺省传 null（仅手动）。 */
  cron: string | null
  one_file_system: boolean | null
  compression: string
  check_sample_ratio: number
  prune_interval_days: number
  limit_up: number
  limit_down: number
  /** C3 调度触发失败后的最大重试次数（0 = 不重试，上限 5）。 */
  retry_count?: number
  /** C4 多目的地：备份成功后镜像到的仓库 id（空数组 = 单目的地）。 */
  mirror_repo_ids?: string[]
}

/** E36 任务域 dry-run 请求（均可选，缺省取任务存量值）。 */
export interface TaskDryRunRequest {
  sources?: string[]
  excludes?: string[]
  /** 批次② 结构化过滤条件（向导未保存改动时下发，预览与真实备份同口径）。 */
  exclude_spec?: ExcludeSpec
}

/** E17 快照条目（paths 为原路径语义；P1 size 恒为 null）。 */
export interface SnapshotOut {
  id: string
  time: string | null
  host: string | null
  tags: string[]
  paths: string[]
  size: number | null
}

/** P3 快照内文件搜索响应（R6）：游标语义与 E18 同口径。
 *  `total` 是**命中总数**而非本页条数（搜索框要显示「N 个结果」，不该靠翻页累加去猜）。 */
export interface SnapshotFileSearchResponse {
  snapshot_id: string
  query: string
  items: SnapshotFileOut[]
  total: number
  next_cursor: string | null
  /** restic 输出被截断时为真（此时 total/items 只是已收流部分的结论）。 */
  truncated: boolean
}

/** E18 文件树条目（display_path 为原路径语义）。 */
export interface SnapshotFileOut {
  name: string
  type: string
  path: string
  display_path: string
  size: number | null
  mtime: string | null
}

/** E18 文件树响应（游标分页）。 */
export interface SnapshotFilesResponse {
  snapshot_id: string
  path: string
  items: SnapshotFileOut[]
  next_cursor: string | null
  truncated: boolean
}

/** E21 forget 预览中的单条快照（paths 为原路径语义，与 E17 口径一致）。 */
export interface ForgetPreviewSnapshot {
  id: string
  time: string | null
  host: string | null
  tags: string[]
  paths: string[]
}

/** E21 forget 预览响应：remove 为将被裁剪的快照；params 为参数回显（确认提交 E12 原样透传）。 */
export interface ForgetPreviewResponse {
  remove: ForgetPreviewSnapshot[]
  remove_count: number
  keep_count: number
  group_count: number
  params: Record<string, unknown>
  truncated: boolean
}

/** R-016 独立回收预览响应（restic prune --dry-run 只读探测）。 */
export interface PrunePreviewResponse {
  /** 本次会删除的数据块数（>0 即仓库有可回收空间；restic 0.17+ 输出 blobs，旧版 packs）。 */
  would_remove_packs: number
  /** 预计可释放字节数（restic 输出无法稳定解析时为 null）。 */
  freed_bytes: number | null
  /** 可释放体积的 humanized 文本（如 "568.123 MiB"，无则 null）。 */
  freed_text: string | null
  /** 仓库已干净（无任何未引用数据块，无需回收）。 */
  clean: boolean
  /** 原始 dry-run 输出行（前端逐行展示，便于用户自行核对 restic 结论）。 */
  lines: string[]
}

/** E21 forget 预览请求（keep_* 不设 = 不启用该维度；至少一个必填，服务端 422 兜底）。 */
export interface ForgetPreviewRequest {
  tag?: string
  group_by?: string
  keep_last?: number | null
  keep_hourly?: number | null
  keep_daily?: number | null
  keep_weekly?: number | null
  keep_monthly?: number | null
  keep_yearly?: number | null
  /** A2 时间线保留（restic duration，如 1y5m7d2h；空串/不传 = 未启用）。 */
  keep_within?: string | null
  keep_within_hourly?: string | null
  keep_within_daily?: string | null
  keep_within_weekly?: string | null
  keep_within_monthly?: string | null
  keep_within_yearly?: string | null
  /** A2 --keep-tag 清单（命中任一的快照保留；空数组 = 未启用）。 */
  keep_tags?: string[]
  prune?: boolean
}

/** A3 单条被改标签的快照：旧 id → 新 id（restic tag 改标签会生成新快照对象）。 */
export interface TagChanged {
  old_snapshot_id: string
  new_snapshot_id: string
}

/** A3 打/去标签响应：改动条数 + 逐条新旧 id 映射。 */
export interface TagSnapshotsResponse {
  changed_count: number
  changed: TagChanged[]
  truncated: boolean
}

/** A3 快照打/去标签请求（restic tag --add/--remove）。 */
export interface TagSnapshotsRequest {
  /** 目标快照 ID 列表（与 tag_filter/host 二选一；都空则服务端 422 拒，避免改全部）。 */
  snapshot_ids?: string[]
  /** 要添加的标签（打标签）。 */
  add?: string[]
  /** 要移除的标签（去标签）。 */
  remove?: string[]
  /** 按现有 tag 过滤目标快照（--tag 选择语义，可多选）。 */
  tag_filter?: string[] | null
  /** 按 host 过滤目标快照（--host）。 */
  host?: string | null
}

/** E19 恢复响应（202）：restore_target 由服务端计算的时间戳子目录，前端不自己拼。 */
export interface RestoreResponse {
  job_id: string
  restore_target: string
}

// ---------------------------------------------------------------- 批次 D（R-015 原位恢复）

/** E20 覆盖预览条目：同一路径在快照侧与磁盘侧的 mtime / size 双侧对照。
 *
 * `path` 是容器形态（如 /sources/etc/nginx），`display_path` 才是原路径语义（如 /etc/nginx）——
 * 前端一律只用 `display_path`（S1：容器形态路径不直接面向用户）。
 * 时间串为后端直出的 ISO-8601 原文；`snapshot_size` 为 null 表示快照侧未给出大小。
 */
export interface RestorePreviewItem {
  path: string
  display_path: string
  snapshot_mtime: string | null
  disk_mtime: string | null
  snapshot_size: number | null
  disk_size: number
}

/** E20 覆盖预览响应（游标分页）。
 *
 * `next_cursor` 是服务端下发的不透明游标：前端只透传不自造、不解析（与 E18/E33 同纪律）。
 * `overwrite_count` / `total_bytes` 是**整次预览**的汇总值（非当前页），随每页一起回传。
 * `total_bytes` 语义 = **将写入磁盘的字节**（快照侧 snapshot_size 求和，restic 缺失计 0），
 * 不是被覆盖文件的磁盘侧大小之和；UI 口径「本次原位恢复将写入约 N 字节」。
 */
export interface RestorePreviewResponse {
  overwrite_count: number
  items: RestorePreviewItem[]
  total_bytes: number
  next_cursor: string | null
  truncated: boolean
}

/** E23 通知配置（R-018）：敏感 URL 只回 *_set 布尔，不回明文（与 E06 cred.* 同口径）。 */
export interface NotifyConfigResponse {
  healthchecks_url_set: boolean
  webhook_url_set: boolean
  webhook_template: string
  meow_nickname: string
  /** MeoW 消息显示类型（API §3.2 查询参数 msgType）：text 纯文本 / html 渲染 HTML。 */
  meow_msg_type: 'text' | 'html'
  /** 仅 msgType=html 生效的显示高度（像素，查询参数 htmlHeight）。 */
  meow_html_height: number
  /** 可选：通知跳转链接（API §3.2 Body 字段 url）。 */
  meow_url: string
  /** 可选：通知图标 URL（API §3.2 Body 字段 imgUrl，建议 216×216 PNG）。 */
  meow_img_url: string
  /** MeoW 套餐等级（决定本地限流档位：free/premium/lifetime）。 */
  meow_plan: 'free' | 'premium' | 'lifetime'
  on_success: boolean
  skipped_threshold: number
  webhook_redact: boolean
  meow_redact: boolean
  /** C2 SMTP 邮件（密码只回 mail_password_set）。 */
  mail_host: string
  mail_port: number
  mail_username: string
  mail_password_set: boolean
  mail_from: string
  mail_to: string
  mail_security: 'none' | 'starttls' | 'tls'
  mail_redact: boolean
}

/** E23 写入：URL 字段三态（undefined=不变 / ''=清除 / 非空=设置），其余 undefined=不变。 */
export interface NotifyConfigPatch {
  healthchecks_url?: string
  webhook_url?: string
  webhook_template?: string
  meow_nickname?: string
  meow_msg_type?: 'text' | 'html'
  meow_html_height?: number
  meow_url?: string
  meow_img_url?: string
  meow_plan?: 'free' | 'premium' | 'lifetime'
  on_success?: boolean
  skipped_threshold?: number
  webhook_redact?: boolean
  meow_redact?: boolean
  /** C2 SMTP 邮件；mail_password 三态（undefined=不变 / ''=清除 / 非空=设置）。 */
  mail_host?: string
  mail_port?: number
  mail_username?: string
  mail_password?: string
  mail_from?: string
  mail_to?: string
  mail_security?: 'none' | 'starttls' | 'tls'
  mail_redact?: boolean
}

/** E24 单渠道测试结果（失败必须带原因）。 */
export interface NotifyTestChannel {
  channel: 'healthchecks' | 'webhook' | 'meow' | 'mail'
  ok: boolean
  reason: string | null
}

/** E24 测试消息响应。 */
export interface NotifyTestResponse {
  ok: boolean
  latency_ms: number
  channels: NotifyTestChannel[]
  reason: string | null
}

// ---------------------------------------------------------------- P2 收尾批次 A（R-020 / R-021）

/** 审计结果枚举（与后端 AuditResult 白名单一一对应）。 */
export type AuditResult = 'ok' | 'denied' | 'failed'

/** E26 审计日志行（§4.6 字段全集；detail 为 JSON 文本原文，前端只展示不改写）。 */
export interface AuditOut {
  id: number
  ts: string
  action: string
  target: string | null
  detail: string | null
  result: AuditResult
  created_at: string
}

/** E26 响应：分页壳 + actions 动作名枚举（SELECT DISTINCT，前端筛选下拉数据源）。 */
export interface AuditPageResponse extends Page<AuditOut> {
  actions: string[]
}

/** E25 缓存占用响应（Q14 基线：du 超时回部分值 + truncated，不 5xx）。 */
export interface CacheUsageResponse {
  path: string
  size_bytes: number
  items_count: number
  measured_at: string
  truncated: boolean
}

// ---------------------------------------------------------------- E39 系统时间/时区同步

/** NTP 探测结果（失败必须带 reason 机器码，禁止静默）。 */
export interface NtpProbe {
  available: boolean
  server: string | null
  offset_ms: number | null
  rtt_ms: number | null
  reason: string | null
}

/** E39 服务器时间快照（GET /api/system/time）。 */
export interface SystemTimeResponse {
  /** 服务器 UTC 时刻（ISO 8601，秒级，Z 后缀）。 */
  server_time: string
  /** 生效时区名（config.timezone → settings.tz → UTC）。 */
  timezone: string
  /** 生效时区下的本地时间（ISO 8601 带偏移）。 */
  local_time: string
  /** 本地时间偏移（如 +08:00）。 */
  utc_offset: string
  /** 服务器当前 Unix 毫秒（前端实时时钟基准，避免用本机时钟）。 */
  epoch_ms: number
  /** 本次探测的生效 NTP 链（主备配置或内置默认链）。 */
  ntp_servers: string[]
  ntp: NtpProbe
}

/** E39 同步结论（POST /api/system/time/sync；applied=false 时必须带 reason）。 */
export interface TimeSyncResponse {
  ok: boolean
  applied: boolean
  offset_ms: number | null
  server: string | null
  reason: string | null
}

/** 部署形态与浏览根（GET /api/system/runtime，设计方案 §3.2 单一事实源）。
 * `browse_root` 是源树根的唯一取数来源（docker→/sources、host→/）；
 * `deny_prefixes` 仅 host 模式非空，供源树隐藏不可选区域（后端仍二次拦截）。 */
export interface SystemRuntimeResponse {
  deploy_mode: 'docker' | 'host'
  browse_root: string
  sources_root: string
  /** 恢复根（生效值，部署形态派生）：docker=/restore、host=/（「选择位置」树根 + 时间戳子目录落点）。 */
  restore_root: string
  /** 原位目标换算前缀（生效值）：docker=/sources、host=/（host 下 display 已含前缀，换算恒等）。 */
  inplace_root: string
  deny_prefixes: string[]
}

// ---------------------------------------------------------------- 批次 B（R-017 check 视图）

/** E22 check 错误行（parser 从 `check --json` 逐行 error 提取）。 */
export interface CheckErrorItem {
  message: string
}

/** E22 check 视图（V4 定稿：summary + error 行驱动，无进度集）。
 *
 * 计数语义（后端 T04 实际契约，2026-10-14 对齐）：
 * - `error_count` = 错误行数（截断场景可能少于 summary 计数）——UI 告警口径用它；
 * - `num_errors` = restic summary 原值（与 error_count 独立，仅展示）；
 * - `broken_packs` = 损坏 pack id 的**保序列表**（64hex，修复动作数据源）；
 *   健康仓库为空列表（后端解析层已把 Go nil 的 null 归一，前端不需容错 null）。
 */
export interface CheckView {
  errors: CheckErrorItem[]
  error_count: number
  num_errors: number
  broken_packs: string[]
  suggest_repair_index: boolean
  suggest_prune: boolean
  read_data: boolean
}

/** E22 响应 = E14 JobOut + check 专属解析视图（不建新表，Q9 基线）。 */
export interface CheckDetailResponse extends JobOut {
  check_view: CheckView
}

/** E38 报表单日桶（R-024；无运行日 total=0、ratio=null）。 */
export interface ReportBucket {
  date: string
  total: number
  success: number
  failed: number
  ratio: number | null
}

/** E38 备份成功率报表（按配置时区分桶，零运行日补齐）。 */
export interface BackupSuccessReport {
  days: number
  timezone: string
  from_date: string
  to_date: string
  buckets: ReportBucket[]
  total: number
  success: number
  failed: number
  ratio: number | null
}

/** C4 仓库密钥轮换请求（restic key passwd；新密码只经请求体，不回显）。 */
export interface RepoKeyRotateRequest {
  repo_id: string
  new_password: string
}

/** C4 仓库密钥轮换响应。 */
export interface KeyRotateResponse {
  ok: boolean
  repo_id: string
}

/** C4 手动 copy（搬家场景）请求。 */
export interface ManualCopyRequest {
  source_repo_id: string
  target_repo_id: string
  tags?: string[]
}

/** C4 手动 copy 响应（exit_code -1 = 超时中断，增量可续传）。
 *
 * `ok` 只代表 restic 退出码为 0，**不代表真的复制了东西**（同仓 / 快照已全部存在 /
 * `--tag` 无匹配时 restic 也返回 0）。真实增量看 `copied`：
 * `>0` 新增条数；`0` 目标已包含全部（界面须提示「未新增」）；`null` 后置复核不可用。 */
export interface ManualCopyResponse {
  ok: boolean
  source_repo_id: string
  target_repo_id: string
  exit_code: number
  message: string
  copied?: number | null
  target_total?: number | null
  /** restic 原始输出的留存文件名（目录属部署事实，不经 API 暴露）；留存失败为 null。 */
  log_name?: string | null
}


// ---------------------------------------------------------------- 单任务配置包（E36b）
// 阶段 ②（owner 2026-11-08，D5/D6）：全量「配置迁移」已由「全站备份 / 恢复」取代，
// 前端只保留 **单任务导出**（仪表盘 Export，走 E36b）所需的最小契约——导入端
// ``POST /api/config/import` 后端仍收窄保留（只接受 `kind=backup-task`），当前前端
// 无入口（与拆除前的实测一致）。

/** 单任务导出请求（导出口令至少 10 位，保护加密凭据段）。 */
export interface ConfigExportRequest {
  password: string
}

/** 单任务导出包（前端只透传，不解释内容；secrets 为加密凭据段）。 */
export interface ConfigExportPack {
  format: string
  version: number
  created_at: string
  encryption: Record<string, unknown>
  data: Record<string, unknown>
}

// ---------------------------------------------------------------- 全站数据备份 / 恢复（v1.5，W5 前端）
// 端点：POST /api/site-backup/{export,inspect,import}（方案 §3.2 / §4.2）。
// 字段名与后端 `app/schemas/api_schemas.py` 一一对应（两侧由
// `backend/tests/test_api_field_parity.py` 逐字段看守）；**手写而非生成**——生成类型会把
// 带默认值的字段一律标 optional，比真实响应更宽（该测试头注释记录了取舍理由）。

/** 全站备份包 v2 可选业务段（A 级 D7 / Q9；元数据 5 键恒定随包、不参与勾选）。 */
export type SiteSection = 'repos' | 'tasks' | 'config' | 'passfiles' | 'rclone' | 'admin'

/** E69 全站备份包导出请求：导出口令 + 段选择 + 是否随包携带 rclone.conf（D1）。 */
export interface SiteExportRequest {
  /** 口令下限 10 位（与 `pack_crypto.PASSWORD_MIN_LENGTH` 同值，前端先拦一道避免 422）。 */
  password: string
  /** true = 包内携带 rclone.conf（含网盘 OAuth token / obscure 混淆密码 = 等价凭据）。 */
  include_rclone_conf: boolean
  /** 随包携带的业务段；省略 = 全段 = 完整包（Q8，后端 default_factory 兜底）。
   * W3 起由导出卡片 3 组开关产出（四件套整组联动），后端 _validate_sections 422 兜底。
   * 声明为可选仅因省略时后端会补默认全段，不代表前端可以漏传。 */
  sections?: SiteSection[]
}

/** 全站备份包原文（§2.2 外层结构 + v2 段标签）：前端只透传，不解密、不解释 `payload`。 */
export interface SiteBackupPack {
  /** `restic-web-site-backup`（与旧配置迁移包 `restic-web-config-export` 区分，§2.2）。 */
  format: string
  /** 包格式版本（§2.4 / D7：当前只接受 2，v1 全站包作废）。 */
  version: number
  /** 包外层创建时间（ISO 8601 UTC）；非空目标导入时 `acknowledge` 必须逐字等于此值。 */
  created_at: string
  /** v2 段标签：true = 部分包（半包只能以 partial 模式导入），与 sections 一并纳入 AAD。
   * 前端只透传、不解释包内容，故声明可选；v1 包无此键、由服务端 parse 拒绝。 */
  partial?: boolean
  /** v2 段标签：随包携带的业务段清单（外层明文、AAD 绑定；载荷仍 11 键）。 */
  sections?: SiteSection[]
  /** PBKDF2 + AES-256-GCM 头部（salt / iterations / aad 等；内容不透明，前端不读）。 */
  encryption: Record<string, unknown>
  /** base64(nonce || ciphertext || tag)——明文头以下全部内容都在这里。 */
  payload: string
}

/** E70 全站备份包预检请求（只读，零业务写入）。 */
export interface SiteInspectRequest {
  pack: SiteBackupPack
  /** 与导出口令同口径；空口令由后端 422 前置拒绝。 */
  password: string
}

/** E71 全站备份包导入请求（在预检之外要求落地语义与二次确认串）。 */
export interface SiteImportRequest {
  pack: SiteBackupPack
  password: string
  /** `replace` 整机替换 / `partial` 部分恢复，**必填**（防误调；均不提供合并语义）。
   * 须与包外层 `partial` 标签一致，不一致由后端 422 拒绝（Q16）。 */
  mode: 'replace' | 'partial'
  /** 目标非空时须逐字等于包外层 `created_at`；空库可不传（空串）。 */
  acknowledge: string
  /** **契约占位、A 级不生效**：导入端段清单的唯一权威是包外层头（AAD 已认证）。
   * 传了不会覆盖包内容；B 级 W-B1 会把它扩成「段 → 条目」两级并在服务端生效。 */
  sections?: SiteSection[]
}

/** 包自述摘要（inspect 回显；全部取自解密后的载荷，不含任何凭据）。 */
export interface PackSummary {
  format: string
  version: number
  created_at: string
  schema_version: number
  app_version: string
  /** 源机部署形态（诊断展示用，不参与校验）。 */
  deploy_mode: string | null
  repos: number
  tasks: number
  config_keys: number
  passfiles: number
  rclone_conf_included: boolean
  rclone_conf_encrypted: boolean
  rclone_forms: number
  rclone_pass_included: boolean
  warnings: string[]
}

/** 目标机现状摘要（inspect 预览与 import 报告共用；只有计数与布尔，无凭据）。 */
export interface SiteTargetSummary {
  /** 全部仓库行数（含默认仓库）。 */
  repos: number
  /** 已配置仓库数（`repos.default` 由迁移预置，不算「已配置」）。 */
  repos_configured: number
  tasks: number
  config_keys: number
  /** 将被 replace 清空的作业历史行数（§4.4 副作用明示，确认前必须看得见）。 */
  jobs: number
  /** 活跃作业清单（任务名 + 类型 + 开始时间）；非空时导入被 409 拒绝（D3）。 */
  active_jobs: string[]
  restic_available: boolean
  passfile_writable: boolean
  rclone_conf_writable: boolean
  rclone_conf_encrypted: boolean
  /** 回滚点保留份数（`settings.site_restore_keep_count`，D4）。 */
  rollback_keep_count: number
}

/** E70 预检报告：包摘要 + 目标现状 + 阻碍项（非空即不可导入，与 import 侧 422 同源）。 */
export interface SiteInspectReport {
  pack: PackSummary
  target: SiteTargetSummary
  blockers: string[]
}

/** E71 导入结果报告（成功后 `sessions` 已清空，前端须引导重新登录）。 */
export interface SiteImportReport {
  /** 各段实际写入行数：repos / tasks / config / forms / passfiles / rclone_conf / rclone_pass。 */
  applied: Record<string, number>
  /** 被归一为界面值的 config 键（源机由 env 覆盖，仅供诊断回显）。 */
  normalized_env_keys: string[]
  warnings: string[]
  /** 本次回滚点**目录名**（不含路径——容器形态路径不出 API）。 */
  rollback_dir: string
  /** Q24：只有「数据四件套」落地才清 sessions（半包只导 admin / rclone 时为 false）。 */
  logged_out: boolean
}
