/**
 * W9 数据层护栏：siteRestore.ts 的 9 个端点出口 + R-028-11 文案纪律。
 *
 * 只 mock @/api/http 的 request（W11 起旧 A 级数据层已删）：
 * 断言路径 / 方法 / 请求体原样透传，不 mock 组件、不碰 EventSource。
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { request } from '@/api/http'
import enUS from '@/i18n/locales/en-US'
import zhCN from '@/i18n/locales/zh-CN'

import {
  SITE_V3_PACK_FORMAT,
  SITE_V3_PACK_VERSION,
  applySiteRestore,
  backupSitePack,
  clearSitePack,
  downloadSiteBackupUrl,
  getLastBackup,
  exportSiteV3Pack,
  getSiteRestoreRun,
  listSiteRestorePoints,
  planSiteRestore,
  rollbackSiteRestore,
  uploadSitePack,
} from '@/api/siteRestore'

vi.mock('@/api/http', () => ({ request: vi.fn() }))

const requestMock = vi.mocked(request)

function lastCall(): [string, { method?: string; body?: unknown }] {
  const call = requestMock.mock.calls[requestMock.mock.calls.length - 1]
  if (!call) throw new Error('request 未被调用')
  return [call[0] as string, (call[1] ?? {}) as { method?: string; body?: unknown }]
}

beforeEach(() => {
  vi.clearAllMocks()
  requestMock.mockResolvedValue({} as never)
})

describe('siteRestore.ts — 9 端点出口', () => {
  it('常量：v3 format / version', () => {
    expect(SITE_V3_PACK_FORMAT).toBe('restic-web-site-backup')
    expect(SITE_V3_PACK_VERSION).toBe(3)
  })


  it('E85 backup → POST /api/site-backup/backup（回执不解析包体）', async () => {
    requestMock.mockResolvedValueOnce({
      backup_filename: 'restic-web-site-v3-abcdef123456.json',
      manifest_short: 'abcdef123456', units: 3, blocks: 6,
    } as never)
    const receipt = await backupSitePack({ password: 'long-password-x', units: null, include_rclone: true })
    const [path, options] = lastCall()
    expect(path).toBe('/api/site-backup/backup')
    expect(options.method).toBe('POST')
    expect(options.body).toEqual({ password: 'long-password-x', units: null, include_rclone: true })
    expect(receipt.manifest_short).toBe('abcdef123456')
  })

  it('E87 last-backup → GET /api/site-backup/last-backup（回执可空）', async () => {
    requestMock.mockResolvedValueOnce(null as never)
    const empty = await getLastBackup()
    expect(lastCall()[0]).toBe('/api/site-backup/last-backup')
    expect(empty).toBeNull()
    requestMock.mockResolvedValueOnce({ backup_filename: 'restic-web-site-v3-abcdef123456.json', manifest_short: 'abcdef123456', units: 2, blocks: 4 } as never)
    const receipt = await getLastBackup()
    expect(lastCall()[1].method).toBeUndefined()
    expect(receipt?.manifest_short).toBe('abcdef123456')
  })

  it('E86 download URL：文件名经 encodeURIComponent，不含口令', () => {
    expect(downloadSiteBackupUrl('restic-web-site-v3-abcdef123456.json')).toBe(
      '/api/site-backup/exports/restic-web-site-v3-abcdef123456.json/download',
    )
    expect(downloadSiteBackupUrl('a/b.json')).toBe('/api/site-backup/exports/a%2Fb.json/download')
  })

  it('E69 export → POST /api/site-backup/export', async () => {
    await exportSiteV3Pack({ password: 'long-password-x', units: null, include_rclone: true })
    const [path, options] = lastCall()
    expect(path).toBe('/api/site-backup/export')
    expect(options.method).toBe('POST')
    expect(options.body).toEqual({ password: 'long-password-x', units: null, include_rclone: true })
  })

  it('E73 packs → POST /api/site-backup/packs，整包透传（不含口令）', async () => {
    const pack = { format: SITE_V3_PACK_FORMAT, version: 3 }
    await uploadSitePack({ pack })
    const [path, options] = lastCall()
    expect(path).toBe('/api/site-backup/packs')
    expect(options.method).toBe('POST')
    expect(options.body).toEqual({ pack })
    expect(JSON.stringify(options.body)).not.toContain('password')
  })

  it('E80 DELETE /api/site-backup/packs/{id}，pack_id 经 encodeURIComponent', async () => {
    await clearSitePack('p/1')
    const [path, options] = lastCall()
    expect(path).toBe('/api/site-backup/packs/p%2F1')
    expect(options.method).toBe('DELETE')
  })

  it('E74 plan → POST /api/site-backup/plan', async () => {
    await planSiteRestore({ pack_id: 'p1', password: 'pw', units: ['u1'] })
    const [path, options] = lastCall()
    expect(path).toBe('/api/site-backup/plan')
    expect(options.method).toBe('POST')
    expect(options.body).toEqual({ pack_id: 'p1', password: 'pw', units: ['u1'] })
  })

  it('E75 apply → POST /api/site-backup/apply（分级确认字段原样透传）', async () => {
    await applySiteRestore({ plan_fingerprint: 'fp', confirm_short: 'abcd1234', ack_snapshots: true })
    const [path, options] = lastCall()
    expect(path).toBe('/api/site-backup/apply')
    expect(options.method).toBe('POST')
    expect(options.body).toEqual({ plan_fingerprint: 'fp', confirm_short: 'abcd1234', ack_snapshots: true })
  })

  it('E76 runs → GET /api/site-backup/runs/{id}（无 body）', async () => {
    await getSiteRestoreRun('r/1')
    const [path, options] = lastCall()
    expect(path).toBe('/api/site-backup/runs/r%2F1')
    expect(options.method).toBeUndefined()
    expect(options.body).toBeUndefined()
  })

  it('E78 restore-points → GET /api/site-backup/restore-points', async () => {
    await listSiteRestorePoints()
    const [path] = lastCall()
    expect(path).toBe('/api/site-backup/restore-points')
  })

  it('E79 rollback → POST /api/site-backup/restore-points/{id}/rollback', async () => {
    await rollbackSiteRestore('pt/1')
    const [path, options] = lastCall()
    expect(path).toBe('/api/site-backup/restore-points/pt%2F1/rollback')
    expect(options.method).toBe('POST')
  })

  it('本层不构造 EventSource（E77 SSE 由 W10 useJobStream 承接）', () => {
    expect(typeof (globalThis as Record<string, unknown>).EventSource).toBe('undefined')
  })
})

describe('R-028-11 文案纪律', () => {
  it('中英 siteRestore 键集差集为空', () => {
    const zh = (zhCN as Record<string, unknown>).settings as Record<string, unknown>
    const en = (enUS as Record<string, unknown>).settings as Record<string, unknown>
    const keys = (node: unknown, prefix = ''): string[] => {
      if (node === null || typeof node !== 'object') return []
      return Object.entries(node as Record<string, unknown>).flatMap(([k, v]) => {
        const p = prefix ? `${prefix}.${k}` : k
        return v !== null && typeof v === 'object' ? keys(v, p) : [p]
      })
    }
    const zhKeys = keys(zh.siteRestore).sort()
    const enKeys = keys(en.siteRestore).sort()
    expect(zhKeys.length).toBeGreaterThan(50)
    expect(zhKeys).toEqual(enKeys)
  })

  it('siteRestore 块不出现字面时长（15 + 分钟 / 15 + minute）', async () => {
    const fs = await import('node:fs')
    for (const file of ['zh-CN.ts', 'en-US.ts']) {
      const src = fs.readFileSync(`src/i18n/locales/${file}`, 'utf8')
      const start = src.indexOf('siteRestore: {')
      const end = src.indexOf('reports: {', start)
      const block = src.slice(start, end)
      expect(block.length).toBeGreaterThan(1000)
      expect(block).not.toMatch(/15|分钟|minute/i)
    }
  })

  it('有效期文案带 ttl 占位键，不写死数字', () => {
    const zh = (zhCN as Record<string, any>).settings.siteRestore
    expect(zh.ttlLabel).toBeTruthy()
    expect(zh.ttlUnit).toBeTruthy()
    expect(zh.expiresSoon).not.toMatch(/d/)
    expect(zh.expired).not.toMatch(/d/)
  })
})
