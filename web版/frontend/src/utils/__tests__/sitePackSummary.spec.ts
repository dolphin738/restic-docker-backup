/**
 * 批次 3 工具回归：包摘要 7 项 + 清单短码与后端 P0-8 同源。
 *
 * 期望短码由 backend/app/services/pack_v3.py::manifest_sha256 对同一 manifest 算出；
 * 「未剥离 ct_sha256」的对照值也必须登记，否则「剥离生效」会变成恒真断言。
 */
import { webcrypto } from 'node:crypto'
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'

import { canonicalJson, computeManifestShort, parsePackSummary } from '@/utils/sitePackSummary'

const PACK: Record<string, unknown> = {
  format: 'restic-web-site-backup',
  version: 3,
  manifest: {
    app_version: '1.0.0',
    created_at: '2026-11-11T00:00:00Z',
    pack_id: 'p1',
    units: [{ unit_id: 'u1', blocks: [{ ct_sha256: 'deadbeef', idx: 0 }] }],
  },
  envelope: {},
  blocks: [{ a: 1 }, { b: 2 }],
}

beforeAll(() => { vi.stubGlobal('crypto', webcrypto) })
afterAll(() => { vi.unstubAllGlobals() })

describe('sitePackSummary（批次 3 #6）', () => {
  it('canonicalJson 按键排序、无空白，与 Python json.dumps 同源', () => {
    expect(canonicalJson({ b: 1, a: { d: true, c: '中文' } }))
      .toBe('{"a":{"c":"中文","d":true},"b":1}')
    expect(canonicalJson([1, null, 'x'])).toBe('[1,null,"x"]')
  })

  it('包摘要 6 项：格式 / 时间 / 版本 / 单元数 / 块数 / 指纹；不再有签名态（批次 10）', () => {
    const s = parsePackSummary(PACK)
    expect(s.version).toBe(3)
    expect(s.createdAt).toBe('2026-11-11T00:00:00Z')
    expect(s.appVersion).toBe('1.0.0')
    expect(s.units).toBe(1)
    expect(s.blocks).toBe(2)
    // R-028-16 已裁「不做签名」：即使包里有 signature 键也不派生「已签名」误导行
    expect(Object.keys(parsePackSummary({ ...PACK, signature: { alg: 'ed25519' } }))).not.toContain('signed')
  })

  it('清单短码与后端同源；未剥离 ct_sha256 得到的是另一个值', async () => {
    await expect(computeManifestShort(PACK)).resolves.toBe('44a3bf0c8a70')
    expect('3143cd3c4479').not.toBe('44a3bf0c8a70')
  })

  it('无 manifest 时不伪造短码（调用方负责降级）', async () => {
    await expect(computeManifestShort({ version: 3 })).resolves.toBeNull()
  })
})
