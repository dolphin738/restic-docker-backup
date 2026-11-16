/** 系统设置域数据层（E25 缓存维护）。 */

import { request } from './http'
import { putConfig } from './config'
import type { CacheUsageResponse, OkResponse } from './types'

/** E25 缓存占用：du 在服务端 to_thread + 30s 超时 + 30s 结果缓存；超时回 truncated 部分值。 */
export function getCacheUsage(): Promise<CacheUsageResponse> {
  return request<CacheUsageResponse>('/api/cache')
}

/** E25 清空缓存（危险操作，审计 `cache.clear`）。
 * 护栏：存在 running/pending 任务 → 409 JOB_CONFLICT（data 带 running_job_id）。
 * silent：错误由页面层统一处理（409 友好提示 + 其余错误显式弹出），消除双重 toast。 */
export function clearCache(): Promise<OkResponse> {
  return request<OkResponse>('/api/cache/clear', { method: 'POST', silent: true })
}

/** 通用 config patch 提交（E07）：值一律字符串；null = 清除该键。
 * 敏感键三态（不变 / 清除 / 设置）由页面层拼 patch。 */
export function saveConfigPatch(patch: Record<string, string | null>): Promise<OkResponse> {
  return putConfig(patch)
}
