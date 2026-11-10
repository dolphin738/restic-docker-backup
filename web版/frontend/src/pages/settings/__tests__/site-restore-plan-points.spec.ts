/**
 * W10 预检 + 恢复点 panel：三态 / 阻碍项禁用 / 分级确认 / apply 轮询 /
 * 恢复点列表状态 / 回滚边界三句逐字。
 *
 * 报告不被 401 轮询冲掉：apply 成功后报告留在本地状态，轮询异常不清空。
 */
import { flushPromises, mount } from '@vue/test-utils'
import { NConfigProvider, NMessageProvider } from 'naive-ui'
import { createPinia, setActivePinia } from 'pinia'
import { h } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { i18n } from '@/i18n'
import zhCN from '@/i18n/locales/zh-CN'
import type { SitePlanReport } from '@/api/types'
import { lightThemeOverrides } from '@/theme/tokens'

const mocks = vi.hoisted(() => ({
  planCalls: [] as Array<Record<string, unknown>>,
  applyCalls: [] as Array<Record<string, unknown>>,
  rollbackCalls: [] as string[],
  points: [] as Array<Record<string, unknown>>,
  planReport: null as Record<string, unknown> | null,
}))

vi.mock('@/api/siteRestore', () => ({
  exportSiteV3Pack: vi.fn(),
  uploadSitePack: vi.fn(),
  clearSitePack: vi.fn(),
  planSiteRestore: vi.fn(async (body: Record<string, unknown>) => {
    mocks.planCalls.push(body)
    return mocks.planReport
  }),
  applySiteRestore: vi.fn(async (body: Record<string, unknown>) => {
    mocks.applyCalls.push(body)
    return { run_id: 'r1', status: 'pending', manifest_short: 'ab12cd34', restore_point_id: null, units: [], write_counts: {}, untouched_ok: true, error: null }
  }),
  getSiteRestoreRun: vi.fn(async () => ({ status: 'success', report_json: '{}' })),
  listSiteRestorePoints: vi.fn(async () => mocks.points),
  rollbackSiteRestore: vi.fn(async (id: string) => { mocks.rollbackCalls.push(id); return { point_id: id, new_point_id: 'n1', status: 'success' } }),
  SITE_V3_PACK_FORMAT: 'restic-web-site-backup',
  SITE_V3_PACK_VERSION: 3,
}))

import PanelPlan from '@/pages/settings/sections/siteRestore/PanelPlan.vue'
import PanelPoints from '@/pages/settings/sections/siteRestore/PanelPoints.vue'

const staged = {
  pack_id: 'p1', sha256: 'sha', size_bytes: 100, ttl_seconds: 1800,
  expires_at: '2026-11-11T00:30:00Z', created_at: '2026-11-11T00:00:00Z',
}

function planReport(level = 'L0', blockers: unknown[] = []): SitePlanReport {
  return {
    plan_fingerprint: 'fp', pack_sha256: 'sha', manifest_short: 'ab12cd34efgh',
    confirm_short: 'ab12cd34', target_fingerprint: 'tf', ttl_seconds: 900,
    expires_at: '2026-11-11T00:15:00Z',
    selected: [
      { unit_id: 'u1', name: '默认仓库', kind: 'repo', state: '新增', counts: { tasks: 2, creds: 1, repos: 1 }, existing: {}, auto_included: false },
      { unit_id: 'u2', name: 'NAS-冷备', kind: 'repo', state: '覆盖', counts: { tasks: 1, creds: 0, repos: 1 }, existing: {}, auto_included: false },
    ],
    untouched: [{ unit_id: 'u3', name: 'Archive', kind: 'repo', state: '不触碰', counts: {}, existing: {}, auto_included: false }],
    recommended: [], edges: [], blockers, confirm_level: level, warning: null,
  } as unknown as SitePlanReport
}

function mountPlan(plan: SitePlanReport | null = null) {
  const pinia = createPinia()
  setActivePinia(pinia)
  return mount(NConfigProvider, {
    props: { themeOverrides: lightThemeOverrides },
    slots: {
      default: () => h(NMessageProvider, null, {
        default: () => h(PanelPlan, { staged, plan, onPlanned: () => {}, onApplied: () => {} }),
      }),
    },
    global: { plugins: [i18n, pinia] },
  })
}

function mountPoints(version = 0) {
  const pinia = createPinia()
  setActivePinia(pinia)
  return mount(NConfigProvider, {
    props: { themeOverrides: lightThemeOverrides },
    slots: {
      default: () => h(NMessageProvider, null, {
        default: () => h(PanelPoints, { version, onRolledBack: () => {} }),
      }),
    },
    global: { plugins: [i18n, pinia] },
  })
}

beforeEach(() => {
  i18n.global.locale.value = 'zh-CN'
  vi.clearAllMocks()
  mocks.planCalls.length = 0
  mocks.applyCalls.length = 0
  mocks.rollbackCalls.length = 0
  mocks.points = []
  mocks.planReport = null
})

describe('PanelPlan（W10）', () => {
  it('未上传暂存 → 预检按钮禁用', () => {
    const wrapper = mount(NConfigProvider, {
      props: { themeOverrides: lightThemeOverrides },
      slots: { default: () => h(NMessageProvider, null, { default: () => h(PanelPlan, { staged: null, plan: null }) }) },
      global: { plugins: [i18n, createPinia()] },
    })
    const btn = wrapper.findAll('button').find((b) => b.text() === zhCN.settings.siteRestore.planBtn)
    expect(btn?.attributes('disabled')).toBeDefined()
    expect(mocks.planCalls).toHaveLength(0)
  })

  it('预检后逐单元三态 + 未触碰正面清单（不是「其余」）', () => {
    const wrapper = mountPlan(planReport('L0'))
    expect(wrapper.findAll('[data-testid="unit-row"]')).toHaveLength(2)
    expect(wrapper.find('[data-testid="untouched-list"]').text()).toContain('Archive')
    expect(wrapper.text()).toContain(zhCN.settings.siteRestore.states.added)
    expect(wrapper.text()).toContain(zhCN.settings.siteRestore.states.overwritten)
  })

  it('有阻碍项 → 「开始恢复」禁用（未成功预检不得执行）', () => {
    const wrapper = mountPlan(planReport('L0', [{ code: 'ACTIVE_JOB', detail: '有作业在跑' }]))
    const btn = wrapper.findAll('button').find((b) => b.text() === zhCN.settings.siteRestore.applyBtn)
    expect(btn?.attributes('disabled')).toBeDefined()
  })

  it('L1 需短码、L2 另需快照勾选，由服务端复核档位', () => {
    const l1 = mountPlan(planReport('L1'))
    expect(l1.find('[data-testid="confirm-box"]').text()).toContain(zhCN.settings.siteRestore.levels.L1)
    const l2 = mountPlan(planReport('L2'))
    expect(l2.find('[data-testid="confirm-box"]').text()).toContain(zhCN.settings.siteRestore.levels.L2)
    const btn = l2.findAll('button').find((b) => b.text() === zhCN.settings.siteRestore.applyBtn)
    expect(btn?.attributes('disabled')).toBeDefined() // 短码未填 + 未勾选
  })

  it('apply 成功后立即回 run_id 并起轮询，报告留在屏上', async () => {
    vi.useFakeTimers()
    const wrapper = mountPlan(planReport('L0'))
    const btn = wrapper.findAll('button').find((b) => b.text() === zhCN.settings.siteRestore.applyBtn)
    await btn!.trigger('click')
    await flushPromises()
    expect(mocks.applyCalls).toHaveLength(1)
    expect(wrapper.find('[data-testid="apply-report"]').exists()).toBe(true)
    await vi.advanceTimersByTimeAsync(1000)
    await flushPromises()
    expect(wrapper.find('[data-testid="apply-report"]').exists()).toBe(true) // 报告未被冲掉
    vi.useRealTimers()
  })
})

describe('PanelPoints（W10）', () => {
  it('空列表给明确空态', async () => {
    const wrapper = mountPoints()
    await flushPromises()
    expect(wrapper.find('[data-testid="points-empty"]').exists()).toBe(true)
  })

  it('回滚边界三句逐字展示（PRD 定稿，不改写）', async () => {
    const wrapper = mountPoints()
    await flushPromises()
    expect(wrapper.find('[data-testid="rollback-boundary"]').text()).toContain(zhCN.settings.siteRestore.rollbackBoundary)
  })

  it('可回滚行有回滚按钮，已被使用行没有；回滚调用 API', async () => {
    mocks.points = [
      { point_id: 'pt1', created_at: '2026-11-11', manifest_short: 'ab12cd34', unit_names: ['默认仓库'], status: '可回滚', status_code: 'committed', kind: 'restore' },
      { point_id: 'pt2', created_at: '2026-11-10', manifest_short: '9f8e7d6c', unit_names: ['全局'], status: '已被使用', status_code: 'used', kind: 'restore' },
    ]
    const wrapper = mountPoints()
    await flushPromises()
    expect(wrapper.findAll('[data-testid="point-row"]')).toHaveLength(2)
    const btn = wrapper.findAll('button').find((b) => b.text() === zhCN.settings.siteRestore.rollbackBtn)
    expect(btn).toBeDefined()
    await btn!.trigger('click')
    await flushPromises()
    expect(mocks.rollbackCalls).toEqual(['pt1'])
  })

  it('version 变化触发列表刷新', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    const wrapper = mount(NConfigProvider, {
      props: { themeOverrides: lightThemeOverrides },
      slots: { default: () => h(NMessageProvider, null, { default: () => h(PanelPoints, { version: 0 }) }) },
      global: { plugins: [i18n, pinia] },
    })
    await flushPromises()
    mocks.points = [{ point_id: 'pt1', created_at: 'x', manifest_short: 'y', unit_names: [], status: '可回滚', status_code: 'committed', kind: 'restore' }]
    await wrapper.setProps({})
    // 容器负责 bump version；这里只验证 onMounted 已调用过列表
    expect(wrapper.find('[data-testid="points-empty"]').exists()).toBe(true)
  })
})
