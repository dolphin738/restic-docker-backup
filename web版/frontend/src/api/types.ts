/** 与后端 app/schemas/api_schemas.py 一一对应的响应类型（§5.0 / §5.1）。 */

import type { ExcludeSpec } from '@/utils/excludeSpec'
import type { components } from './schema'

/** 任务状态（P1-12）：不再手写，直接取自 `openapi.json` 生成的 `schema.d.ts`。
 *  后端唯一真源是 `app/schemas/enums.py` 的 `JobStatus`（进 wire 契约），
 *  手写第三份曾两次漂移（任务历史页筛选漏 repair/recover、后漏 prune）。
 *  漂移面由 `src/__tests__/enum-single-source.spec.ts` 钉住。 */
export type JobStatus = components['schemas']['JobStatus']
/** 任务类型（P1-12）：同上，派生自生成物而非手写。 */
export type JobType = components['schemas']['JobType']
/** 仓库类型（A2 遗留 / E5 Q5）：派生自后端 RepoType 枚举进 OpenAPI 的生成物；
 *  后端唯一真源 app/schemas/enums.py::RepoType，手写第八份曾漂移。 */
export type RepoType = components['schemas']['RepoType']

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

/** E17 快照条目（paths 为原路径语义；size 取 snapshots --json 的 summary.total_bytes_processed，无 summary 时为 null）。 */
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
  /** 通知来源实例标签（空串 = 未配置，运行期回落主机名/env）。 */
  instance_name: string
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
  /** 来源实例标签：'' = 清除（回落主机名/env），非空 = 设置。 */
  instance_name?: string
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

/** 通知渠道 key（与后端 NotifyChannel 白名单同口径，页面/API/响应三处共用）。 */
export type NotifyChannel = 'healthchecks' | 'webhook' | 'meow' | 'mail'

/** E24 单渠道测试结果（失败必须带原因）。 */
export interface NotifyTestChannel {
  channel: NotifyChannel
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


// ---------------------------------------------------------------- 全站备份 / 恢复 v2（W9 接线）
// 端点：E69 / E73–E80（设计 §10.9.5 / ADR 0004）。字段名与后端
// app/schemas/api_schemas.py 的 12 个 Site* 模型一一对应，由
// backend/tests/test_api_field_parity.py 逐字段看守；**手写而非生成**——生成类型
// 把带默认值的字段一律标 optional，比真实响应更宽（见该测试头注释）。
// W11：旧 v1.5 的 8 个类型已随破立同批删除，本段是 v2 唯一契约。

/** E69 v3 包导出请求：units 省略 = 全选（整站接管走同一条 plan→apply 路径）。 */
export interface SitePackExportRequest {
  password: string
  units: string[] | null
  include_rclone: boolean
}

/** E73 上传暂存：整包 JSON 全文（不含口令，旧包在此即拒）。 */
export interface SitePackUploadRequest {
  pack: Record<string, unknown>
}

/** E73 上传回执：前端按 ttl_seconds 起倒计时（不比客户端绝对时间）。 */
export interface SitePackUploadReport {
  pack_id: string
  sha256: string
  size_bytes: number
  ttl_seconds: number
  expires_at: string
  created_at: string
}

/** E80 清除暂存回执。 */
export interface SitePackClearReport {
  pack_id: string
  cleared: boolean
}

/** E74 预检请求：pack_id + 包口令 + 可选单元勾选。 */
export interface SitePlanRequest {
  pack_id: string
  password: string
  units: string[] | null
}

/** plan / apply 报告里的单元行（显示名，不含凭据值 / 条目 ID / config key 名）。 */
/** 单元三态机读码（打磨 #10）：接口只回码，中文/英文文案由 i18n 决定。
 *  用联合类型而非 string —— 写错码 `vue-tsc` 直接报错，不再靠中文字面量约定。 */
export type PlanUnitState = 'added' | 'overwritten' | 'untouched'

export interface SiteUnitRow {
  unit_id: string
  name: string
  kind: string
  state_code: PlanUnitState | null
  counts: Record<string, number>
  existing: Record<string, unknown>
  auto_included: boolean
}

/** E74 预检回执：指纹 / 有效期 / 三态 / 影响面 / 阻碍 / 确认档。 */
export interface SitePlanReport {
  plan_fingerprint: string
  pack_sha256: string
  manifest_short: string
  confirm_short: string
  target_fingerprint: string
  ttl_seconds: number
  expires_at: string
  selected: SiteUnitRow[]
  untouched: SiteUnitRow[]
  recommended: string[]
  edges: Array<Record<string, string>>
  blockers: Array<Record<string, string>>
  confirm_level: string
  warning: string | null
}

/** E75 执行请求：L1 短码 / L2 快照勾选由服务端复核。 */
export interface SiteApplyRequest {
  plan_fingerprint: string
  confirm_short: string
  ack_snapshots: boolean
}

/** E75 执行回执（立即回 run_id；E76 续看同一形状）。 */
export interface SiteApplyReport {
  run_id: string
  status: string
  manifest_short: string
  restore_point_id: string | null
  units: Array<Record<string, unknown>>
  write_counts: Record<string, number>
  untouched_ok: boolean
  error: string | null
  /** 批次 1 新增：会话是否真的被清（触碰 admin 且清库成功才为 true）。 */
  logged_out: boolean
  /** 单元显示名（R-028-02：不回 unit_id 当显示名）。 */
  unit_names: string[]
  confirm_level: string
  /** 逐单元进度：current/total/label/current_unit/completed/phase。 */
  progress: Record<string, unknown>
}

/** E76 作业现状（刷新页面唯一真源；report_json 是序列化后的报告文本）。 */
export interface SiteRunReport {
  id: string
  kind: string
  status: string
  plan_fingerprint: string
  write_set_json: string
  report_json: string
  restore_point_id: string | null
  error: string | null
  started_at: string | null
  finished_at: string | null
  created_at: string
}

/** E78 恢复点列表行：时间 / 短码 / 单元显示名 / 状态。 */
export interface SiteRestorePointOut {
  point_id: string
  created_at: string | null
  manifest_short: string | null
  unit_names: string[]
  /** available / used / unavailable / marked（M1 打标） */
  status_code: string
  kind: string | null
  /** M1：state.json 打标时间；撤销后缺省或 null */
  evict_requested_at?: string | null
  /** M1：仅 phase=manual 的现场为 true，前端不猜 phase */
  can_request_evict: boolean
}

/** E82 恢复点待清理打标 / 撤销（一个 toggle 覆盖两个方向）。 */
export interface SiteEvictRequest {
  requested: boolean
}

/** E79 回滚回执：被用代 + 新代 + 淘汰清单 + 未触碰面对账结果。 */
export interface SiteRollbackReport {
  point_id: string
  new_point_id: string
  status: string
  manifest_short: string
  unit_names: string[]
  write_counts: Record<string, number>
  untouched_ok: boolean
  evicted: string[]
  error: string | null
}

/** E69 导出回执（短码与审计同一值；W9 数据层不消费，供 W10 导出面板展示）。 */
export interface SitePackExportReport {
  manifest_short: string
  manifest_sha256: string
  pack_sha256: string
  units: string[]
  block_count: number
}

// ---------------------------------------------------------------- 存储清理 M3（手写契约）
// 端点：GET /api/maintenance/items、POST /api/maintenance/cleanup。
// 字段名 / 可选性逐字对齐后端定稿（owner 锁死，勿由 gen:api 覆盖、勿改字段名）。

/** 单个可清理项（8 项：jobs / audit / audit_archives / archives / staged /
 *  restore_points / site_restore_runs / sessions）。retention_days<=0 = 不启用。 */
export interface MaintenanceItem {
  name: string
  scope: 'db' | 'disk' | 'both'
  config_key: string | null
  retention_days: number
  default_days: number
  in_daily_run: boolean
  usage_rows: number | null
  usage_files: number | null
  usage_bytes: number | null
  usage_truncated: boolean
  last_run_at: string | null
}

/** GET /api/maintenance/items 的恢复点状态汇总（事故现场 / 待清理）。 */
export interface RestorePointsSummary {
  total: number
  manual: number
  marked: number
  /** 批次 9 / R-028-18：当前生效的恢复点保留代数上限（0 = 不按代数淘汰）。 */
  keep_count: number
  /** 合法最大值（后端单一真源，前端控件上限不硬编码）。 */
  keep_count_max: number
}

/** GET /api/maintenance/items 响应。 */
export interface MaintenanceItemsResponse {
  items: MaintenanceItem[]
  last_run_at: string | null
  restore_points_summary: RestorePointsSummary
  server_time: string
}

/** POST /api/maintenance/cleanup 请求体。 */
export interface MaintenanceCleanupRequest {
  name: string
  dry_run: boolean
}

/** POST /api/maintenance/cleanup 响应（预览与真删共用同一形状）。 */
export interface MaintenanceCleanupResponse {
  dry_run: boolean
  name: string
  scanned: number
  deleted: number
  freed_bytes: number
  estimated_deleted: number
  estimated_bytes: number
  skipped_reason: string | null
  failures: string[]
}
