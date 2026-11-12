/** 存储清理 M3：清单查询与清理执行（dry_run 预览 → 真删二次确认）。
 *
 * 端点：GET /api/maintenance/items、POST /api/maintenance/cleanup。
 * 所有请求统一走 http.ts::request 唯一出口（cookie 鉴权 + CSRF 同源校验），
 * 不另起 fetch、不加 query 凭据（与 jobs.ts / siteRestore.ts 同款）。
 */

import { request } from './http'
import type {
  MaintenanceCleanupRequest,
  MaintenanceCleanupResponse,
  MaintenanceItemsResponse,
} from './types'

/** GET /api/maintenance/items：9 项清理清单 + 恢复点汇总 + 上次维护 / 服务器时间。
 *  silent：加载失败由分区内联错误态 + 重试按钮兜底，避免与 http 全局提示叠加。 */
export function listMaintenanceItems(): Promise<MaintenanceItemsResponse> {
  return request<MaintenanceItemsResponse>('/api/maintenance/items', { silent: true })
}

/** POST /api/maintenance/cleanup：dry_run=true 只预览（零删除），false 才真删。
 *  两者共用同一形状响应；分区先拿 estimated_* 预览、确认后再取 deleted/freed_bytes。
 *  silent：预览 / 清理的成败由页面层 useMessage() 统一提示，消除双重 toast。 */
export function runMaintenanceCleanup(
  payload: MaintenanceCleanupRequest,
): Promise<MaintenanceCleanupResponse> {
  return request<MaintenanceCleanupResponse>('/api/maintenance/cleanup', {
    method: 'POST',
    body: payload,
    silent: true,
  })
}
