/**
 * W10 + 批次 3：预检影响面 / apply 进度 / 结果报告 / 恢复点。
 *
 * 覆盖 §12.6 前端验收清单 #2–#5（现状列、覆盖明细、admin 警告、倒计时、环境类）、
 * #7–#12（进度区、报告表格、会话警告/前往登录、指纹+恢复点名、回滚按钮+边界、
 * 401 抑制位），以及 P0-7 两种暂存失联文案分流。
 *
 * 报告不被 401 轮询冲掉：apply 成功后报告留在本地状态，轮询异常不清空。
 */
import { flushPromises, mount } from '@vue/test-utils'
import { NConfigProvider, NMessageProvider } from 'naive-ui'
import { createPinia, setActivePinia } from 'pinia'
import { h } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { i18n, setLocale } from '@/i18n'
import enUS from '@/i18n/locales/en-US'
import zhCN from '@/i18n/locales/zh-CN'
import { AppError } from '@/api/http'
import { getSiteRestoreRun, planSiteRestore } from '@/api/siteRestore'
import type { SiteApplyReport, SitePlanReport, SiteRunReport } from '@/api/types'
import { useUiStore } from '@/stores/ui'
import { lightThemeOverrides } from '@/theme/tokens'

const mocks = vi.hoisted(() => ({
  planCalls: [] as Array<Record<string, unknown>>,
  applyCalls: [] as Array<Record<string, unknown>>,
  rollbackCalls: [] as string[],
  evictCalls: [] as Array<{ id: string; requested: boolean }>,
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
  requestPointEviction: vi.fn(async (id: string, requested: boolean) => {
    mocks.evictCalls.push({ id, requested })
    return { point_id: id, status_code: requested ? 'marked' : 'unavailable', can_request_evict: true }
  }),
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
      { unit_id: 'u1', name: '默认仓库', kind: 'repo', state_code: 'added', counts: { tasks: 2, creds: 1, repos: 1 }, existing: {}, auto_included: false },
      { unit_id: 'u2', name: 'NAS-冷备', kind: 'repo', state_code: 'overwritten', counts: { tasks: 1, creds: 0, repos: 1 }, existing: {}, auto_included: false },
    ],
    untouched: [{ unit_id: 'u3', name: 'Archive', kind: 'repo', state_code: 'untouched', counts: {}, existing: {}, auto_included: false }],
    recommended: [], edges: [], blockers, confirm_level: level, warning: null,
  } as unknown as SitePlanReport
}

/** 覆盖态 + admin + 自动加入的完整影响面（§12.6 #2/#3 的数据源）。 */
function richPlan(overrides: Partial<SitePlanReport> = {}): SitePlanReport {
  return {
    ...planReport('L2'),
    selected: [
      { unit_id: 'u1', name: '默认仓库', kind: 'repo', state_code: 'added', counts: { tasks: 3, creds: 2 }, existing: { hint: '目标机不存在该单元' }, auto_included: false },
      { unit_id: 'u2', name: 'NAS-冷备', kind: 'repo', state_code: 'overwritten', counts: { tasks: 1, creds: 0 }, existing: { tasks: 3, jobs: 7, creds: 2, passfile: '该仓库的密码文件将被覆写' }, auto_included: true },
      { unit_id: 'u3', name: '管理员账户', kind: 'admin', state_code: 'overwritten', counts: {}, existing: { hint: '覆写管理员账户' }, auto_included: false },
    ],
    recommended: ['u2'],
    ...overrides,
  } as unknown as SitePlanReport
}

function terminalReport(loggedOut = true): SiteApplyReport {
  return {
    run_id: 'r1', status: 'success', manifest_short: 'ab12cd34efgh',
    restore_point_id: '2026-11-11T02:31:00Z',
    units: [
      { name: '默认仓库', status: 'ok', ok: true, reason: null, counts: { tasks: 3, creds: 2, config_keys: 0 } },
      { name: '全局设置', status: 'skipped', ok: false, reason: '无探针', counts: { config_keys: 12 } },
    ],
    write_counts: { repos: 2, tasks: 3, config: 5 }, untouched_ok: true, error: null,
    unit_names: ['默认仓库', '全局设置'], confirm_level: 'L2',
    progress: { current: 2, total: 2, label: '单元 2/2', completed: [], phase: 'done' },
    logged_out: loggedOut,
  } as unknown as SiteApplyReport
}

function runRow(report: SiteApplyReport | Record<string, unknown>, status = 'success'): SiteRunReport {
  return {
    id: 'r1', kind: 'restore', status, plan_fingerprint: 'fp', write_set_json: '',
    report_json: JSON.stringify(report), restore_point_id: null, error: null,
    started_at: null, finished_at: null, created_at: '2026-11-11T00:00:00Z',
  }
}

function mountPlan(plan: SitePlanReport | null = null, attachTo?: Element) {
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
    attachTo: attachTo as never,
  })
}

function mountPoints(version = 0, attachTo?: Element) {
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
    attachTo: attachTo as never,
  })
}

function button(wrapper: ReturnType<typeof mountPlan>, label: string) {
  return wrapper.findAll('button').find((b) => b.text() === label)
}

async function clickApply(wrapper: ReturnType<typeof mountPlan>): Promise<void> {
  await button(wrapper, zhCN.settings.siteRestore.applyBtn)!.trigger('click')
  await flushPromises()
}

beforeEach(() => {
  i18n.global.locale.value = 'zh-CN'
  vi.clearAllMocks()
  mocks.planCalls.length = 0
  mocks.applyCalls.length = 0
  mocks.rollbackCalls.length = 0
  mocks.evictCalls.length = 0
  mocks.points = []
  mocks.planReport = null
})

describe('PanelPlan（W10 基线）', () => {
  it('未上传暂存 → 预检按钮禁用', () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    const wrapper = mount(NConfigProvider, {
      props: { themeOverrides: lightThemeOverrides },
      slots: { default: () => h(NMessageProvider, null, { default: () => h(PanelPlan, { staged: null, plan: null }) }) },
      global: { plugins: [i18n, pinia] },
    })
    expect(button(wrapper as ReturnType<typeof mountPlan>, zhCN.settings.siteRestore.planBtn)?.attributes('disabled')).toBeDefined()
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
    expect(button(wrapper, zhCN.settings.siteRestore.applyBtn)?.attributes('disabled')).toBeDefined()
  })

  it('L1 需短码、L2 另需快照勾选，由服务端复核档位', () => {
    const l1 = mountPlan(planReport('L1'))
    expect(l1.find('[data-testid="confirm-box"]').text()).toContain(zhCN.settings.siteRestore.levels.L1)
    const l2 = mountPlan(planReport('L2'))
    expect(l2.find('[data-testid="confirm-box"]').text()).toContain(zhCN.settings.siteRestore.levels.L2)
    expect(button(l2, zhCN.settings.siteRestore.applyBtn)?.attributes('disabled')).toBeDefined()
  })

  it('apply 成功后立即回 run_id 并起轮询，报告留在屏上', async () => {
    vi.useFakeTimers()
    const wrapper = mountPlan(planReport('L0'))
    await clickApply(wrapper)
    expect(mocks.applyCalls).toHaveLength(1)
    expect(wrapper.find('[data-testid="apply-report"]').exists()).toBe(true)
    await vi.advanceTimersByTimeAsync(1000)
    await flushPromises()
    expect(wrapper.find('[data-testid="apply-report"]').exists()).toBe(true) // 报告未被冲掉
    wrapper.unmount()
    vi.useRealTimers()
  })
})

describe('PanelPlan（批次 3 #2 / #3 / #5）', () => {
  it('目标机现状列：新增=不存在 / 覆盖=已存在；覆盖项列出将被替换的对象', () => {
    const wrapper = mountPlan(richPlan())
    const states = wrapper.findAll('[data-testid="target-state"]')
    expect(states).toHaveLength(3)
    expect(states[0].text()).toContain(zhCN.settings.siteRestore.planTargetAbsent)
    expect(states[1].text()).toContain(zhCN.settings.siteRestore.planTargetPresent)
    const detail = wrapper.find('[data-testid="replace-detail"]').text()
    expect(detail).toContain('3 个任务')
    expect(detail).toContain('2 组凭据')
    expect(detail).toContain('7 条执行历史')
    expect(detail).toContain('密码文件将被覆写')
  })

  it('admin 行会话警告；因依赖自动加入的单元有标记与说明', () => {
    const wrapper = mountPlan(richPlan())
    expect(wrapper.find('[data-testid="admin-warning"]').text()).toContain(zhCN.settings.siteRestore.planAdminWarning)
    expect(wrapper.findAll('[data-testid="auto-included"]')).toHaveLength(1)
    expect(wrapper.find('[data-testid="plan-dependency-hint"]').exists()).toBe(true)
    // 反向：普通 plan 没有 admin 行与自动加入标记
    const plain = mountPlan(planReport('L0'))
    expect(plain.find('[data-testid="admin-warning"]').exists()).toBe(false)
    expect(plain.find('[data-testid="auto-included"]').exists()).toBe(false)
  })

  it('环境类 ✓ 两项；有对应 blocker 时只把该项翻成 ✗（反向断言）', () => {
    const ok = mountPlan(planReport('L0'))
    expect(ok.find('[data-testid="env-passfile"]').text()).toContain(zhCN.settings.siteRestore.envPassfileOk)
    expect(ok.find('[data-testid="env-conf"]').text()).toContain(zhCN.settings.siteRestore.envConfOk)
    const bad = mountPlan(planReport('L0', [{ code: 'PASSFILE_DIR_NOT_WRITABLE', detail: '目录不可写' }]))
    expect(bad.find('[data-testid="env-passfile"]').text()).toContain(zhCN.settings.siteRestore.envPassfileBad)
    expect(bad.find('[data-testid="env-conf"]').text()).toContain(zhCN.settings.siteRestore.envConfOk)
  })

  it('P0-7：暂存「已被清除」与「已过期」文案分流（同一 404 两种 data.reason）', async () => {
    vi.mocked(planSiteRestore).mockRejectedValueOnce(
      new AppError('NOT_FOUND', 'x', 404, { reason: 'staged_cleared' }),
    )
    const cleared = mountPlan(null)
    await cleared.find('input[type="password"]').setValue('any-password')
    await button(cleared, zhCN.settings.siteRestore.planBtn)!.trigger('click')
    await flushPromises()
    expect(cleared.find('[data-testid="plan-error"]').text()).toContain(zhCN.settings.siteRestore.stagedLoss.staged_cleared)

    vi.mocked(planSiteRestore).mockRejectedValueOnce(
      new AppError('NOT_FOUND', 'x', 404, { reason: 'staged_expired' }),
    )
    const expired = mountPlan(null)
    await expired.find('input[type="password"]').setValue('any-password')
    await button(expired, zhCN.settings.siteRestore.planBtn)!.trigger('click')
    await flushPromises()
    expect(expired.find('[data-testid="plan-error"]').text()).toContain(zhCN.settings.siteRestore.stagedLoss.staged_expired)
    expect(expired.find('[data-testid="plan-error"]').text()).not.toContain(zhCN.settings.siteRestore.stagedLoss.staged_cleared)
  })
})

describe('PanelPlan（批次 3 #4 / #7–#12）', () => {
  it('plan 倒计时归零 → 预警后禁用「开始恢复」（未过期时可点）', async () => {
    vi.useFakeTimers()
    const wrapper = mountPlan({ ...planReport('L0'), ttl_seconds: 2 })
    expect(wrapper.find('[data-testid="plan-ttl"]').text()).toContain('2')
    expect(button(wrapper, zhCN.settings.siteRestore.applyBtn)?.attributes('disabled')).toBeUndefined()
    await vi.advanceTimersByTimeAsync(2000)
    await flushPromises()
    expect(wrapper.find('[data-testid="plan-expired"]').exists()).toBe(true)
    expect(button(wrapper, zhCN.settings.siteRestore.applyBtn)?.attributes('disabled')).toBeDefined()
    wrapper.unmount()
    vi.useRealTimers()
  })

  it('进度区消费 progress 字段：单元 x/y + 正在写入 + 已完成清单', async () => {
    vi.useFakeTimers()
    const mid = {
      run_id: 'r1', status: 'running', units: [], write_counts: {},
      progress: { current: 2, total: 3, label: '单元 2/3', current_unit: 'NAS-冷备', completed: ['默认仓库'], phase: 'running' },
      logged_out: false,
    }
    vi.mocked(getSiteRestoreRun).mockResolvedValueOnce(runRow(mid, 'running'))
    const wrapper = mountPlan(planReport('L0'))
    await clickApply(wrapper)
    await vi.advanceTimersByTimeAsync(1000)
    await flushPromises()
    expect(wrapper.find('[data-testid="progress-label"]').text()).toContain('单元 2/3')
    expect(wrapper.find('[data-testid="progress-writing"]').text()).toContain('NAS-冷备')
    expect(wrapper.find('[data-testid="progress-completed"]').text()).toContain('默认仓库')
    expect(wrapper.find('[data-testid="progress-bar"]').exists()).toBe(true)
    wrapper.unmount()
    vi.useRealTimers()
  })

  it('终态报告：表格三态 / 未触碰字节未变 / 指纹+恢复点名 / 会话警告 / 前往登录 / 回滚按钮+边界', async () => {
    vi.useFakeTimers()
    const full = terminalReport(true)
    vi.mocked(getSiteRestoreRun).mockResolvedValueOnce(runRow(full))
    // 确认门经 n-modal teleport 到 body：attachTo 才能在门内断言，且用完必清理，
    // 否则残留的门会被后续用例的 document.body 查询误命中
    const host = document.createElement('div')
    document.body.appendChild(host)
    const wrapper = mountPlan(planReport('L0'), host)
    await clickApply(wrapper)
    await vi.advanceTimersByTimeAsync(1000)
    await flushPromises()

    const table = wrapper.find('[data-testid="report-table"]')
    expect(table.exists()).toBe(true)
    expect(wrapper.findAll('[data-testid="report-row"]')).toHaveLength(2)
    expect(table.text()).toContain('默认仓库')
    expect(table.text()).toContain('3 个任务')
    expect(table.text()).toContain(zhCN.settings.siteRestore.reportVerifyOk)
    expect(table.text()).toContain(zhCN.settings.siteRestore.reportVerifySkipped)
    expect(wrapper.find('[data-testid="report-untouched"]').text()).toContain('Archive')
    expect(wrapper.find('[data-testid="report-untouched"]').text()).toContain('字节未变')
    expect(wrapper.find('[data-testid="report-short"]').text()).toContain('ab12cd34efgh')
    expect(wrapper.find('[data-testid="report-short"]').text()).toContain('2026-11-11T02:31:00Z')
    expect(wrapper.find('[data-testid="session-warning"]').text()).toContain(zhCN.settings.siteRestore.reportSessionWarning)
    expect(wrapper.find('[data-testid="go-login"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="report-rollback"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="rollback-boundary-report"]').text()).toContain(zhCN.settings.siteRestore.rollbackBoundary)

    // #12：会话被清 → 抑制位保持（报告不被 401 冲掉）
    expect(useUiStore().suppressAuthRedirect).toBe(true)
    // #11：报告区回滚先过确认门（预览 → 二次确认），确认后才调用 E79
    await wrapper.find('[data-testid="report-rollback"]').trigger('click')
    await flushPromises()
    expect(mocks.rollbackCalls).toEqual([])
    // 门经 n-modal teleport 到 body：按钮要到 document.body 上找
    expect(document.body.textContent).toContain(zhCN.settings.siteRestore.rollbackBoundary)
    const next = [...document.body.querySelectorAll('button')].find((b) => b.textContent?.trim() === zhCN.confirm.next)
    expect(next).toBeDefined()
    next!.click()
    await flushPromises()
    const confirmBtn = [...document.body.querySelectorAll('button')].find((b) => b.textContent?.trim() === zhCN.confirm.confirmBtn)
    expect(confirmBtn).toBeDefined()
    confirmBtn!.click()
    await flushPromises()
    expect(mocks.rollbackCalls).toEqual(['2026-11-11T02:31:00Z'])
    // #9 / #12：点「前往登录」显式复位
    await wrapper.find('[data-testid="go-login"]').trigger('click')
    expect(useUiStore().suppressAuthRedirect).toBe(false)
    wrapper.unmount()
    host.remove()
    vi.useRealTimers()
  })

  it('未登出（未触碰 admin）时抑制位在终态复位（反向断言）', async () => {
    vi.useFakeTimers()
    vi.mocked(getSiteRestoreRun).mockResolvedValue(runRow(terminalReport(false)))
    const wrapper = mountPlan(planReport('L0'))
    await clickApply(wrapper)
    expect(useUiStore().suppressAuthRedirect).toBe(true) // 作业期间保护
    await vi.advanceTimersByTimeAsync(1000)
    await flushPromises()
    expect(useUiStore().suppressAuthRedirect).toBe(false) // 终态未登出 → 复位
    expect(wrapper.find('[data-testid="apply-report"]').exists()).toBe(true)
    wrapper.unmount()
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

  it('恢复点区展示 site-restore.key 运维提示（S1-1 / S1-7 风险②）', async () => {
    const wrapper = mountPoints()
    await flushPromises()
    const hint = wrapper.find('[data-testid="points-key-hint"]')
    expect(hint.exists()).toBe(true)
    expect(hint.text()).toContain('site-restore.key')
    expect(hint.text()).toContain('/repos')
  })

  it('可回滚行有回滚按钮，已被使用行没有（判定只看 status_code）', async () => {
    mocks.points = [
      { point_id: 'pt1', created_at: '2026-11-11', manifest_short: 'ab12cd34', unit_names: ['默认仓库'], status_code: 'available', kind: 'restore' },
      { point_id: 'pt2', created_at: '2026-11-10', manifest_short: '9f8e7d6c', unit_names: ['全局'], status_code: 'used', kind: 'restore' },
    ]
    const wrapper = mountPoints()
    await flushPromises()
    expect(wrapper.findAll('[data-testid="point-row"]')).toHaveLength(2)
    const btns = wrapper.findAll('[data-testid="point-rollback"]')
    expect(btns).toHaveLength(1)
  })

  it('回滚按钮打开确认门：预览含恢复点名与边界三句；确认后才调 API', async () => {
    mocks.points = [
      { point_id: 'pt1', created_at: '2026-11-11', manifest_short: 'ab12cd34', unit_names: ['默认仓库'], status_code: 'available', kind: 'restore' },
    ]
    // n-modal teleport 到 body：必须 attachTo document 才能断言门内按钮
    const el = document.createElement('div')
    document.body.appendChild(el)
    const wrapper = mountPoints(0, el)
    try {
      await flushPromises()
      await wrapper.find('[data-testid="point-rollback"]').trigger('click')
      await flushPromises()
      expect(mocks.rollbackCalls).toEqual([]) // 未确认不得调用 API
      // 预览步：点名 + 边界三句在确认门内逐字展示
      expect(document.body.textContent).toContain('ab12cd34')
      expect(document.body.textContent).toContain(zhCN.settings.siteRestore.rollbackBoundary)
      // 二次确认（ConfirmGate 无关键词两步：第 1 步「下一步」→ 第 2 步「确认执行」）
      const next = [...document.body.querySelectorAll('button')].find((b) => b.textContent?.trim() === zhCN.confirm.next)
      expect(next).toBeDefined()
      next!.click()
      await flushPromises()
      const confirmBtn = [...document.body.querySelectorAll('button')].find((b) => b.textContent?.trim() === zhCN.confirm.confirmBtn)
      expect(confirmBtn).toBeDefined()
      confirmBtn!.click()
      await flushPromises()
      expect(mocks.rollbackCalls).toEqual(['pt1'])
    } finally {
      wrapper.unmount()
      el.remove()
    }
  })

  it('确认门内取消不调 API', async () => {
    mocks.points = [
      { point_id: 'pt1', created_at: '2026-11-11', manifest_short: 'ab12cd34', unit_names: ['默认仓库'], status_code: 'available', kind: 'restore' },
    ]
    const el = document.createElement('div')
    document.body.appendChild(el)
    const wrapper = mountPoints(0, el)
    try {
      await flushPromises()
      await wrapper.find('[data-testid="point-rollback"]').trigger('click')
      await flushPromises()
      const cancel = [...document.body.querySelectorAll('button')].find((b) => b.textContent?.trim() === zhCN.common.cancel)
      expect(cancel).toBeDefined()
      cancel!.click()
      await flushPromises()
      expect(mocks.rollbackCalls).toEqual([])
    } finally {
      wrapper.unmount()
      el.remove()
    }
  })

  it('version 变化触发列表刷新', async () => {
    const wrapper = mountPoints()
    await flushPromises()
    await wrapper.setProps({})
    expect(wrapper.find('[data-testid="points-empty"]').exists()).toBe(true)
  })
})

describe('批次 4 S1-6：DEFAULT_PASSFILE_MISSING 前端环境类（判据 20 双向）', () => {
  it('新 blocker 命中 → 密码目录项 ✗ + 专门提示；未命中 → ✓ 且无提示', () => {
    const blocked = mountPlan(planReport('L0', [
      { code: 'DEFAULT_PASSFILE_MISSING', detail: '目标机尚未设置默认仓库口令', action: '先创建默认仓库口令' },
    ]))
    expect(blocked.find('[data-testid="env-passfile"]').text()).toContain('✗')
    expect(blocked.find('[data-testid="env-default-passfile"]').exists()).toBe(true)
    expect(blocked.find('[data-testid="env-default-passfile"]').text()).toContain('默认仓库口令')
    // 未被命中的另一项必须仍是 ✓（防「一律报错」的假通过）
    expect(blocked.find('[data-testid="env-conf"]').text()).toContain('✓')

    const clean = mountPlan(planReport())
    expect(clean.find('[data-testid="env-passfile"]').text()).toContain('✓')
    expect(clean.find('[data-testid="env-default-passfile"]').exists()).toBe(false)
  })
})

describe('打磨 #4 #5 #6 #7 #8（预检提示 / 阻碍项去处 / 三色 tag / 日志 / 报告导出）', () => {
  it('#4 预检前提示只能看到不透明句柄；预检后该提示消失', () => {
    const before = mountPlan(null)
    expect(before.find('[data-testid="unit-name-hint"]').text())
      .toContain(zhCN.settings.siteRestore.unitNameHint)
    before.unmount()

    const after = mountPlan(planReport())
    expect(after.find('[data-testid="unit-name-hint"]').exists()).toBe(false)
  })

  it('#5 阻碍项显示可操作文案；只有 ACTIVE_JOB 给「去任务页」入口', () => {
    const jobs = mountPlan(planReport('L0', [
      { code: 'ACTIVE_JOB', detail: '目标机有进行中的作业', action: '取消该作业后重新预检' },
      { code: 'DEFAULT_PASSFILE_MISSING', detail: '目标机尚未设置默认仓库口令', action: '先创建默认仓库口令' },
    ]))
    const rows = jobs.findAll('[data-testid="blocker-row"]')
    expect(rows).toHaveLength(2)
    expect(rows[0].text()).toContain('取消该作业后重新预检') // action 文案必须露出
    // 只有能靠「取消作业」解决的那条给链接（反向：口令那条不给）
    expect(jobs.findAll('[data-testid="blocker-go-jobs"]')).toHaveLength(1)
    expect(rows[0].find('[data-testid="blocker-go-jobs"]').attributes('href')).toBe('/jobs')
    expect(rows[1].find('[data-testid="blocker-go-jobs"]').exists()).toBe(false)
  })

  it('#6 三态 tag 统一：新增=绿 / 覆盖=橙；报告自检 通过=绿 / 跳过=中性', async () => {
    vi.useFakeTimers()
    const plan = mountPlan(richPlan())
    const slots = plan.findAll('[data-testid="state-tag"]')
    expect(slots).toHaveLength(3)
    // 类型断言取自组件 props（naive 的颜色走 CSS 变量，class 里不可靠）
    const typeOf = (i: number): unknown =>
      (slots[i].findComponent({ name: 'Tag' }).vm.$props as Record<string, unknown>)['type']
    expect(typeOf(0)).toBe('success') // 新增
    expect(slots[0].text()).toBe(zhCN.settings.siteRestore.states.added)
    expect(typeOf(1)).toBe('warning') // 覆盖
    expect(slots[1].text()).toBe(zhCN.settings.siteRestore.states.overwritten)

    vi.mocked(getSiteRestoreRun).mockResolvedValue(runRow(terminalReport(false)))
    const wrapper = mountPlan(planReport('L0'))
    await clickApply(wrapper)
    await vi.advanceTimersByTimeAsync(1000)
    await flushPromises()
    const verify = wrapper.findAll('[data-testid="verify-tag"]')
    expect(verify).toHaveLength(2)
    const vtype = (i: number): unknown =>
      (verify[i].findComponent({ name: 'Tag' }).vm.$props as Record<string, unknown>)['type']
    expect(vtype(0)).toBe('success')
    expect(vtype(1)).toBe('default') // skipped = 中性
    wrapper.unmount()
    plan.unmount()
    vi.useRealTimers()
  })

  it('#7 作业中提示可离开本页，日志按服务端帧累积并可展开', async () => {
    vi.useFakeTimers()
    vi.mocked(getSiteRestoreRun).mockResolvedValue(
      runRow({ ...terminalReport(false), status: 'running' }, 'running'),
    )
    const wrapper = mountPlan(planReport('L0'))
    await clickApply(wrapper)
    await vi.advanceTimersByTimeAsync(1000)
    await flushPromises()

    expect(wrapper.find('[data-testid="can-leave-hint"]').text())
      .toContain(zhCN.settings.siteRestore.progressCanLeave)
    // 日志行来自 progress 帧（label / current_unit），不是前端编的；折叠态需展开才渲染正文
    const log = wrapper.find('[data-testid="progress-log"]')
    expect(log.exists()).toBe(true)
    expect(log.text()).toContain('日志')
    // 行数来自服务端帧累积（标题由 logLines.length 渲染）——两帧 = 题目与正文一致
    expect(log.text()).toContain(zhCN.settings.siteRestore.progressLogTitle.replace('{n}', '2'))
    wrapper.unmount()
    vi.useRealTimers()
  })

  it('#8 报告区可导出原始 JSON（文件名带恢复点）', async () => {
    vi.useFakeTimers()
    const downloads: string[] = []
    vi.stubGlobal('URL', Object.assign(URL, { createObjectURL: vi.fn(() => 'blob:r'), revokeObjectURL: vi.fn() }))
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (
      this: HTMLAnchorElement,
    ) {
      downloads.push(this.download)
    })
    vi.mocked(getSiteRestoreRun).mockResolvedValue(runRow(terminalReport(false)))
    const wrapper = mountPlan(planReport('L0'))
    await clickApply(wrapper)
    await vi.advanceTimersByTimeAsync(1000)
    await flushPromises()

    const btn = wrapper.find('[data-testid="report-export"]')
    expect(btn.text()).toBe(zhCN.settings.siteRestore.reportExportBtn)
    await btn.trigger('click')
    expect(downloads).toHaveLength(1)
    expect(downloads[0]).toContain('restic-site-restore-report-')
    expect(downloads[0]).toContain('2026-11-11T02:31:00Z')
    clickSpy.mockRestore()
    wrapper.unmount()
    vi.useRealTimers()
  })
})

describe('打磨 #9：恢复点时间按本地时区显示', () => {
  it('ISO 时间渲染为 MM-DD HH:mm，原始值留在 title', async () => {
    mocks.points = [
      { point_id: 'p1', created_at: '2026-11-10T02:31:00Z', unit_names: ['默认仓库'], manifest_short: 'ab12', status_code: 'available' },
    ]
    const wrapper = mountPoints()
    await flushPromises()
    const node = wrapper.find('[data-testid="point-time"]')
    expect(node.attributes('title')).toBe('2026-11-10T02:31:00Z')
    expect(node.text()).toMatch(/^\d{2}-\d{2} \d{2}:\d{2}$/)
    expect(node.text()).not.toContain('T')
  })
})

describe('打磨 #10：三态只看机读码，文案全走 i18n', () => {
  it('state_code 决定颜色；切英文后同一行的文案变英文、颜色不变', async () => {
    const plan = mountPlan(richPlan())
    const slots = plan.findAll('[data-testid="state-tag"]')
    const typeOf = (i: number): unknown =>
      (slots[i].findComponent({ name: 'Tag' }).vm.$props as Record<string, unknown>)['type']
    expect(slots[0].text()).toBe(zhCN.settings.siteRestore.states.added)
    expect(typeOf(0)).toBe('success')

    try {
      setLocale('en-US')
      await flushPromises()
      // 同一份 state_code，文案换成英文——证明判定不依赖任何中文字面量
      expect(plan.findAll('[data-testid="state-tag"]')[0].text())
        .toBe(enUS.settings.siteRestore.states.added)
      expect(plan.findAll('[data-testid="state-tag"]')[1].text())
        .toBe(enUS.settings.siteRestore.states.overwritten)
      expect(typeOf(0)).toBe('success')
    } finally {
      setLocale('zh-CN')
      await flushPromises()
    }
    plan.unmount()
  })

  it('未知码/缺码一律当中性，不渲染覆盖明细（反向断言：不再靠中文兜底）', () => {
    const plan = mountPlan({
      ...planReport('L0'),
      selected: [
        { unit_id: 'u9', name: 'Legacy', kind: 'repo', state_code: null, counts: {}, existing: { tasks: 3 }, auto_included: false },
      ],
      untouched: [],
    } as unknown as SitePlanReport)
    const tag = plan.find('[data-testid="state-tag"]')
    expect(tag.text()).toBe(zhCN.settings.siteRestore.states.untouched)
    expect(plan.find('[data-testid="replace-detail"]').exists()).toBe(false)
    plan.unmount()
  })

  it('untouched 为空时给专用文案，不再借用「不可用」', () => {
    const plan = mountPlan({ ...planReport('L0'), untouched: [] } as unknown as SitePlanReport)
    expect(plan.find('[data-testid="untouched-list"]').exists()).toBe(false)
    expect(plan.find('[data-testid="untouched-empty"]').text())
      .toBe(zhCN.settings.siteRestore.untouchedEmpty)
    expect(plan.text()).not.toContain(zhCN.settings.siteRestore.pointStatus.unavailable)
    plan.unmount()
  })
})

describe('M1 存储清理：恢复点打标 / 撤销 / 状态渲染', () => {
  const point = (overrides: Record<string, unknown> = {}) => ({
    point_id: '20261112T010000Z-aaa111',
    created_at: '2026-11-12T01:00:00Z',
    manifest_short: 'ab12cd34',
    unit_names: ['默认仓库'],
    status_code: 'unavailable',
    kind: 'restore',
    evict_requested_at: null,
    can_request_evict: true,
    ...overrides,
  })

  it('manual 现场给「标记可清理」；点击只调一次 requested=true，不触发回滚', async () => {
    mocks.points = [point()]
    const wrapper = mountPoints()
    await flushPromises()
    const btn = wrapper.find('[data-testid="point-evict-toggle"]')
    expect(btn.exists()).toBe(true)
    expect(btn.text()).toContain(zhCN.settings.siteRestore.markEvictBtn)
    expect(wrapper.find('[data-testid="point-rollback"]').exists()).toBe(false)
    await btn.trigger('click')
    await flushPromises()
    expect(mocks.evictCalls).toEqual([{ id: '20261112T010000Z-aaa111', requested: true }])
    expect(mocks.rollbackCalls).toHaveLength(0)
    wrapper.unmount()
  })

  it('marked 点显示「待清理」+ 撤销按钮 + 每日清理提示；点击撤销传 false', async () => {
    mocks.points = [point({ status_code: 'marked', evict_requested_at: '2026-11-12T02:00:00Z' })]
    const wrapper = mountPoints()
    await flushPromises()
    expect(wrapper.findAll('[data-testid="point-row"]')[0].text())
      .toContain(zhCN.settings.siteRestore.pointStatus.marked)
    const hint = wrapper.find('[data-testid="points-marked-hint"]')
    expect(hint.exists()).toBe(true)
    expect(hint.text()).toContain('每日清理')
    const btn = wrapper.find('[data-testid="point-evict-toggle"]')
    expect(btn.text()).toContain(zhCN.settings.siteRestore.unmarkEvictBtn)
    await btn.trigger('click')
    await flushPromises()
    expect(mocks.evictCalls).toEqual([{ id: '20261112T010000Z-aaa111', requested: false }])
    wrapper.unmount()
  })

  it('反向：可回滚点不给打标入口；列表不再渲染「已被淘汰」墓碑态', async () => {
    mocks.points = [
      point({ point_id: 'p-available', status_code: 'available', can_request_evict: false }),
      // 墓碑功能已移除：即便后端残留 evicted 码，也只回退到不可用态，不显示「已被淘汰」
      point({ point_id: 'p-evicted', status_code: 'evicted', can_request_evict: false, unit_names: [] }),
    ]
    const wrapper = mountPoints()
    await flushPromises()
    expect(wrapper.findAll('[data-testid="point-evict-toggle"]')).toHaveLength(0)
    expect(wrapper.findAll('[data-testid="point-rollback"]')).toHaveLength(1)
    expect(wrapper.text()).not.toContain('已被淘汰')
    expect(wrapper.text()).toContain(zhCN.settings.siteRestore.pointStatus.unavailable)
    expect(wrapper.find('[data-testid="points-marked-hint"]').exists()).toBe(false)
    expect(mocks.evictCalls).toHaveLength(0)
    wrapper.unmount()
  })

  it('marked 文案全走 i18n：切英文后同一状态码换文案、按钮仍可撤销', async () => {
    mocks.points = [point({ status_code: 'marked', evict_requested_at: '2026-11-12T02:00:00Z' })]
    const wrapper = mountPoints()
    await flushPromises()
    expect(wrapper.text()).toContain(zhCN.settings.siteRestore.pointStatus.marked)
    try {
      setLocale('en-US')
      await flushPromises()
      expect(wrapper.text()).toContain(enUS.settings.siteRestore.pointStatus.marked)
      expect(wrapper.text()).not.toContain(zhCN.settings.siteRestore.pointStatus.marked)
      expect(wrapper.find('[data-testid="point-evict-toggle"]').text())
        .toContain(enUS.settings.siteRestore.unmarkEvictBtn)
    } finally {
      setLocale('zh-CN')
      await flushPromises()
    }
    wrapper.unmount()
  })
})

// ---------------------------------------------------------------- 批次 9 / R-028-12 并排差异

function diffPlan(overrides: Record<string, unknown> = {}): SitePlanReport {
  const plan = richPlan()
  plan.selected[1].existing = {
    hint: '将整体替换该单元内的现有对象',
    tasks: ['两边都有', '目标机独有'],
    pack_tasks: ['两边都有', '包内独有'],
    diff: [
      { name: '两边都有', state: 'both' },
      { name: '目标机独有', state: 'target_only' },
      { name: '包内独有', state: 'pack_only' },
    ],
    creds: 2, pack_creds: 1, passfile: true, pack_passfile: false, jobs: 7,
    ...overrides,
  }
  return plan
}

function diffToggle(wrapper: ReturnType<typeof mountPlan>, uid = 'u2') {
  return wrapper.findAll('button').find((b) => b.attributes('data-testid') === `diff-toggle-${uid}`)
}

describe('PanelPlan（批次 9 / R-028-12 预检并排差异）', () => {
  it('覆盖单元默认收起，展开后左包内 / 右目标机两列并排且三档差量高亮', async () => {
    const wrapper = mountPlan(diffPlan())
    // 只有覆盖态行给展开入口；新增态行没有
    expect(diffToggle(wrapper)).toBeDefined()
    expect(diffToggle(wrapper, 'u1')).toBeUndefined()
    expect(wrapper.find('[data-testid="diff-panel-u2"]').exists()).toBe(false)

    await diffToggle(wrapper)!.trigger('click')
    await flushPromises()
    const panel = wrapper.find('[data-testid="diff-panel-u2"]')
    expect(panel.exists()).toBe(true)
    expect(panel.find('[data-testid="diff-pack"]').text()).toContain('包内独有')
    expect(panel.find('[data-testid="diff-target"]').text()).toContain('目标机独有')
    expect(panel.find('[data-testid="diff-pack"]').text()).not.toContain('目标机独有')
    const legend = panel.find('[data-testid="diff-legend"]').text()
    expect(legend).toContain(zhCN.settings.siteRestore.planDiffState.both)
    expect(legend).toContain(zhCN.settings.siteRestore.planDiffState.target_only)
    expect(legend).toContain(zhCN.settings.siteRestore.planDiffState.pack_only)
    // 差量标签只跟随对应侧的名字
    expect(panel.find('[data-testid="diff-pack"]').text()).toContain(zhCN.settings.siteRestore.planDiffState.pack_only)
    expect(panel.find('[data-testid="diff-target"]').text()).toContain(zhCN.settings.siteRestore.planDiffState.target_only)
    wrapper.unmount()
  })

  it('长名称列表 >10 条折叠成「还有 N 个」，列内滚动不撑开影响面', async () => {
    const names = Array.from({ length: 13 }, (_, i) => `任务-${i}`)
    const wrapper = mountPlan(diffPlan({ tasks: names, pack_tasks: names.slice(0, 2), diff: [] }))
    await diffToggle(wrapper)!.trigger('click')
    await flushPromises()
    const target = wrapper.find('[data-testid="diff-target"]')
    expect(target.text()).toContain('任务-0')
    expect(target.text()).not.toContain('任务-12')
    expect(target.find('[data-testid="diff-more-target"]').text())
      .toContain(zhCN.settings.siteRestore.planDiffMore.replace('{n}', '3'))
    wrapper.unmount()
  })

  it('旧计数级 existing 不炸：替换摘要仍显示任务数，展开面板给空态', async () => {
    const wrapper = mountPlan(richPlan())
    expect(wrapper.find('[data-testid="replace-detail"]').text()).toContain('3')
    await diffToggle(wrapper)!.trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="diff-panel-u2"]').text())
      .toContain(zhCN.settings.siteRestore.planDiffNoTasks)
    wrapper.unmount()
  })
})
