/**
 * 全站备份 / 恢复 v2 数据层（W9，E69 / E73–E82；E81 由 api/siteUnits.ts 承接）。
 *
 * 所有写 / 读端点统一走 http.ts::request 唯一出口：cookie 鉴权（credentials:
 * include）与 CSRF 同源校验由服务端 _PROTECTED + CSRFOriginMiddleware 承担，
 * 这里不另起 fetch、不持有 EventSource、不加 query 凭据（S4/S5/S8）。
 *
 * E77（runs/{id}/stream）是 SSE：按项目纪律「组件不直接持有 EventSource、SSE
 * 数据不进响应式树」，其订阅由批次 3 的 composables/useSiteRunStream 承接（专用
 * 帧型 progress / report / done，不用绑死 /api/jobs 的 useJobStream）；本层只提供
 * **续看**的轮询端点 getSiteRestoreRun（设计 §10.9.5：GET /runs 才是刷新页面唯一
 * 真源，SSE 只是加速），不在此构造 EventSource。
 *
 * S3：口令只经请求体往返，不落 localStorage / sessionStorage、不进 URL、不进日志。
 * 有效期一律由响应的 ttl_seconds 渲染（R-028-11：UI 不写死字面时长）。
 */

import { request } from './http'
import type {
  SiteApplyReport,
  SiteApplyRequest,
  SiteEvictRequest,
  SitePackClearReport,
  SitePackExportRequest,
  SitePackUploadReport,
  SitePackUploadRequest,
  SitePlanReport,
  SitePlanRequest,
  SiteRestorePointOut,
  SiteRollbackReport,
  SiteRunReport,
} from './types'

/** v3 包 format 标识（与旧配置迁移包区分；前端选文件时先做形态过滤）。 */
export const SITE_V3_PACK_FORMAT = 'restic-web-site-backup'
/** v3 包版本：旧版包（2 / config_v1）不读取，上传暂存步即被 422 拒绝。 */
export const SITE_V3_PACK_VERSION = 3

/** E85 备份回执：服务端生成的文件名 / 短码 / 计数（不含包体、口令或路径）。 */
export interface SiteBackupReceipt {
  backup_filename: string
  manifest_short: string
  units: number
  blocks: number
}

export function backupSitePack(body: SitePackExportRequest): Promise<SiteBackupReceipt> {
  return request<SiteBackupReceipt>('/api/site-backup/backup', { method: 'POST', body })
}

/** E87 末次备份回执（只读）；无备份时返回 null，供前端刷新后恢复下载按钮。 */
export function getLastBackup(): Promise<SiteBackupReceipt | null> {
  return request<SiteBackupReceipt | null>('/api/site-backup/last-backup')
}

/** E86 下载已落盘备份包的地址；给 <a download> 或 window.location 赋值即可触发附件下载（cookie 鉴权随行）。 */
export function downloadSiteBackupUrl(name: string): string {
  return `/api/site-backup/exports/${encodeURIComponent(name)}/download`
}

/** E69 POST /export：导出 v3 包。响应为 application/json 附件，request 解析成对象。 */
export function exportSiteV3Pack(body: SitePackExportRequest): Promise<SitePackV3Pack> {
  return request<SitePackV3Pack>('/api/site-backup/export', { method: 'POST', body })
}

/** E73 POST /packs：上传暂存（不输口令；旧包在此即被 422 SITE_PACK_LEGACY 拒绝）。 */
export function uploadSitePack(body: SitePackUploadRequest): Promise<SitePackUploadReport> {
  return request<SitePackUploadReport>('/api/site-backup/packs', { method: 'POST', body })
}

/** E80 DELETE /packs/{pack_id}：立即清除暂存；引用该包的 plan 立即失效。 */
export function clearSitePack(packId: string): Promise<SitePackClearReport> {
  return request<SitePackClearReport>(`/api/site-backup/packs/${encodeURIComponent(packId)}`, {
    method: 'DELETE',
  })
}

/** E74 POST /plan：同步只读预检（零业务写入、不写审计）。 */
export function planSiteRestore(body: SitePlanRequest): Promise<SitePlanReport> {
  return request<SitePlanReport>('/api/site-backup/plan', { method: 'POST', body })
}

/** E75 POST /apply：异步执行；立即回 run_id，续看走 getSiteRestoreRun / SSE。 */
export function applySiteRestore(body: SiteApplyRequest): Promise<SiteApplyReport> {
  return request<SiteApplyReport>('/api/site-backup/apply', { method: 'POST', body })
}

/** E76 GET /runs/{run_id}：作业现状（刷新页面唯一真源，SSE 只是加速）。 */
export function getSiteRestoreRun(runId: string): Promise<SiteRunReport> {
  return request<SiteRunReport>(`/api/site-backup/runs/${encodeURIComponent(runId)}`)
}

/** E78 GET /restore-points：恢复点列表（只回显示名 / 状态，不回不透明 unit_id）。
 * M1：另含 marked 态与 can_request_evict 判据；被淘汰的目录不再出现。 */
export function listSiteRestorePoints(): Promise<SiteRestorePointOut[]> {
  return request<SiteRestorePointOut[]>('/api/site-backup/restore-points')
}

/** E82 POST /restore-points/{id}/evict-request：打标 / 撤销待清理（本身不删任何东西）。
 * 实际删除只在每日维护周期复核标记与 phase 后执行，撤销在删除前一直有效。 */
export function requestPointEviction(
  pointId: string,
  requested: boolean,
): Promise<SiteRestorePointOut> {
  const body: SiteEvictRequest = { requested }
  return request<SiteRestorePointOut>(
    `/api/site-backup/restore-points/${encodeURIComponent(pointId)}/evict-request`,
    { method: 'POST', body },
  )
}

/** E79 POST /restore-points/{id}/rollback：成功后回滚（自身也留新的一代）。 */
export function rollbackSiteRestore(pointId: string): Promise<SiteRollbackReport> {
  return request<SiteRollbackReport>(
    `/api/site-backup/restore-points/${encodeURIComponent(pointId)}/rollback`,
    { method: 'POST' },
  )
}

/** E69 导出的 v3 包原文：前端只透传、不解密、不解释块内容。 */
export interface SitePackV3Pack {
  format: string
  version: number
  manifest: Record<string, unknown>
  envelope: Record<string, unknown>
  blocks: unknown[]
}
