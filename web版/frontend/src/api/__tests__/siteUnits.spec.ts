/**
 * 批次 3 阶段一单元清单（#1）：组装口径与导出请求 units 的 owner 口径。
 *
 * 反向断言重点：置灰单元不能混进导出 payload（否则后端会把缺口令文件的仓库也纳入，
 * fail-closed 直接 422）；全选且无置灰时才允许退化成 null（整站接管预设）。
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { request } from '@/api/http'
import { listRepos } from '@/api/repo'
import { getConfig } from '@/api/config'
import type { RepoOut } from '@/api/types'
import {
  loadExportUnits,
  selectedUnitsToPayload,
  type SiteExportUnit,
} from '@/api/siteUnits'

vi.mock('@/api/http', () => ({ request: vi.fn() }))
vi.mock('@/api/repo', () => ({ listRepos: vi.fn() }))
vi.mock('@/api/config', () => ({ getConfig: vi.fn() }))

const requestMock = vi.mocked(request)

function repo(id: string, name: string, passfileStatus: string): RepoOut {
  return {
    id, name, type: 'local', url: null, host_tag: null,
    url_source: 'ui', host_tag_source: 'ui', passfile_status: passfileStatus,
    created_at: '2026-11-11T00:00:00Z',
  }
}

function unit(id: string, disabled: boolean): SiteExportUnit {
  const kind: SiteExportUnit['kind'] = id === 'global' ? 'global' : id === 'admin' ? 'admin' : 'repo'
  return {
    id, name: id, kind,
    tasks: 0, creds: 0, configRows: 0,
    passfileConfigured: !disabled, disabled,
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  requestMock.mockResolvedValue({ items: [], total: 3, limit: 1, offset: 0 } as never)
})

describe('loadExportUnits（#1）', () => {
  it('仓库名 / 任务数 / 凭据组数 / 置灰态 + 两个固定单元全部来自既有端点', async () => {
    vi.mocked(listRepos).mockResolvedValue([
      repo('r1', '默认仓库', 'configured'),
      repo('r2', '冷备', 'missing'),
    ])
    vi.mocked(getConfig).mockResolvedValue({
      items: [
        { key: 'cred.r1.b2_key', value: null, has_value: true, source: 'ui', sensitive: true, degraded: false, degraded_reason: null },
        { key: 'cred.r1.secret', value: null, has_value: true, source: 'ui', sensitive: true, degraded: false, degraded_reason: null },
        { key: 'notify.webhook.url', value: null, has_value: true, source: 'ui', sensitive: true, degraded: false, degraded_reason: null },
      ],
      passfile_status: 'configured',
    })

    const units = await loadExportUnits()

    expect(units).toHaveLength(4)
    expect(units[0]).toMatchObject({ id: 'r1', name: '默认仓库', tasks: 3, creds: 2, disabled: false })
    expect(units[1]).toMatchObject({ id: 'r2', disabled: true })
    expect(units[2]).toMatchObject({ id: 'global', creds: 1, configRows: 3, disabled: false })
    expect(units[3]).toMatchObject({ id: 'admin', disabled: false })
    expect(requestMock.mock.calls.map((c) => c[0])).toEqual([
      '/api/repos/r1/backup-tasks',
      '/api/repos/r2/backup-tasks',
    ])
    expect(requestMock.mock.calls[0][1]).toMatchObject({ query: { limit: 1 } })
  })

  it('单仓任务列表失败不拖垮整张清单（计数为 0，导出侧仍会 fail-closed）', async () => {
    vi.mocked(listRepos).mockResolvedValue([repo('r1', '默认仓库', 'configured')])
    vi.mocked(getConfig).mockResolvedValue({ items: [], passfile_status: 'configured' })
    requestMock.mockRejectedValueOnce(new Error('network'))
    const units = await loadExportUnits()
    expect(units[0]?.tasks).toBe(0)
    expect(units).toHaveLength(3)
  })
})

describe('selectedUnitsToPayload（#1 / P0-4）', () => {
  const all = [unit('r1', false), unit('global', false), unit('admin', false)]
  const withDisabled = [unit('r1', false), unit('r2', true), unit('global', false), unit('admin', false)]

  it('全选且无置灰 → null（整站接管预设）', () => {
    expect(selectedUnitsToPayload(all, new Set(['r1', 'global', 'admin']))).toBeNull()
  })

  it('取消一个 → 显式数组，只含勾选项', () => {
    expect(selectedUnitsToPayload(all, new Set(['r1', 'global']))).toEqual(['r1', 'global'])
  })

  it('存在置灰仓库 → 不能退化成 null，且置灰项永不进 payload（反向断言）', () => {
    const payload = selectedUnitsToPayload(withDisabled, new Set(['r1', 'r2', 'global', 'admin']))
    expect(payload).not.toBeNull()
    expect(payload).toEqual(['r1', 'global', 'admin'])
    expect(payload).not.toContain('r2')
  })

  it('空选 → 空数组（前端按钮禁用，后端也有 422 兜底）', () => {
    expect(selectedUnitsToPayload(all, new Set())).toEqual([])
  })
})
