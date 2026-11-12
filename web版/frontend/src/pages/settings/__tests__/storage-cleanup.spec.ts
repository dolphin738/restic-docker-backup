/**
 * M3 存储与清理分区：清单渲染 / dry-run 预览 / 二次确认真删 / 0 候选禁用真删。
 *
 * 范式照抄 site-restore-plan-points.spec.ts：vi.hoisted 记录调用、mount(NConfigProvider
 * + NMessageProvider + i18n + pinia)。ConfirmGate 经 n-modal teleport 到 body，
 * 相关用例一律 attachTo document.body 下的宿主并在 finally 里 remove()，避免残留门
 * 被后续用例的 document.body 查询误命中。
 */
import { flushPromises, mount } from '@vue/test-utils'
import { NConfigProvider, NMessageProvider } from 'naive-ui'
import { createPinia, setActivePinia } from 'pinia'
import { h } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { i18n } from '@/i18n'
import enUS from '@/i18n/locales/en-US'
import zhCN from '@/i18n/locales/zh-CN'
import { lightThemeOverrides } from '@/theme/tokens'

const ITEM_NAMES = [
  'jobs', 'audit', 'audit_archives', 'archives', 'staged',
  'restore_points', 'site_restore_runs', 'sessions', 'dump',
]

function makeItem(name: string, overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    name,
    scope: 'db',
    config_key: name === 'restore_points' ? null : `${name}_days`,
    retention_days: 30,
    default_days: 30,
    in_daily_run: true,
    usage_rows: 10,
    usage_files: null,
    usage_bytes: 2048,
    usage_truncated: false,
    last_run_at: '2026-11-12T01:00:00Z',
    ...overrides,
  }
}

function allItems(): Array<Record<string, unknown>> {
  return ITEM_NAMES.map((name) => makeItem(name))
}

function dryRunResult(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    dry_run: true, name: 'jobs', scanned: 10, deleted: 0, freed_bytes: 0,
    estimated_deleted: 3, estimated_bytes: 4096, skipped_reason: null, failures: [],
    ...overrides,
  }
}

const mocks = vi.hoisted(() => ({
  listCalls: [] as number[],
  cleanupCalls: [] as Array<{ name: string; dry_run: boolean }>,
  items: [] as Array<Record<string, unknown>>,
  summary: { total: 0, manual: 0, marked: 0, evicted: 0, keep_count: 3, keep_count_max: 20 } as Record<string, number>,
  configPatches: [] as Array<Record<string, string | null>>,
  dryRunResult: null as Record<string, unknown> | null,
  realResult: null as Record<string, unknown> | null,
}))

vi.mock('@/api/maintenance', () => ({
  listMaintenanceItems: vi.fn(async () => {
    mocks.listCalls.push(1)
    return {
      items: mocks.items,
      last_run_at: '2026-11-12T00:00:00Z',
      restore_points_summary: mocks.summary,
      server_time: '2026-11-12T00:00:00Z',
    }
  }),
  runMaintenanceCleanup: vi.fn(async (payload: { name: string; dry_run: boolean }) => {
    mocks.cleanupCalls.push(payload)
    return payload.dry_run ? mocks.dryRunResult : mocks.realResult
  }),
}))

// 保留期保存复用既有 PUT /api/config（putConfig）；本套用例不点保存，仅需模块可解析。
vi.mock('@/api/config', () => ({
  getConfig: vi.fn(async () => ({ items: [], passfile_status: 'ok' })),
  putConfig: vi.fn(async (patch: Record<string, string | null>) => {
    mocks.configPatches.push(patch)
    return { code: 'OK' }
  }),
}))

import SectionStorage from '@/pages/settings/sections/SectionStorage.vue'

function mountStorage(attachTo?: Element) {
  const pinia = createPinia()
  setActivePinia(pinia)
  return mount(NConfigProvider, {
    props: { themeOverrides: lightThemeOverrides },
    slots: {
      default: () => h(NMessageProvider, null, {
        default: () => h(SectionStorage),
      }),
    },
    global: { plugins: [i18n, pinia] },
    attachTo: attachTo as never,
  })
}

/** 覆盖 async handler + Vue 渲染两轮微任务（teleport / step 切换更稳）。 */
async function flush(): Promise<void> {
  await flushPromises()
  await flushPromises()
}

function bodyButton(label: string): HTMLButtonElement | undefined {
  return [...document.body.querySelectorAll('button')]
    .find((b) => b.textContent?.trim() === label) as HTMLButtonElement | undefined
}

beforeEach(() => {
  i18n.global.locale.value = 'zh-CN'
  vi.clearAllMocks()
  mocks.listCalls.length = 0
  mocks.cleanupCalls.length = 0
  mocks.items = allItems()
  mocks.summary = { total: 6, manual: 2, marked: 1, evicted: 3, keep_count: 3, keep_count_max: 20 }
  mocks.configPatches.length = 0
  mocks.dryRunResult = dryRunResult()
  mocks.realResult = {
    dry_run: false, name: 'jobs', scanned: 10, deleted: 3, freed_bytes: 4096,
    estimated_deleted: 0, estimated_bytes: 0, skipped_reason: null, failures: [],
  }
})

describe('SectionStorage（M3 存储与清理）', () => {
  it('① 渲染 9 行且恢复点行显示 manual / marked 计数', async () => {
    const host = document.createElement('div')
    document.body.appendChild(host)
    const wrapper = mountStorage(host)
    try {
      await flush()
      expect(wrapper.findAll('[data-testid="storage-row"]')).toHaveLength(9)
      const summary = wrapper.find('[data-testid="restore-points-summary"]')
      expect(summary.exists()).toBe(true)
      expect(summary.text()).toContain(
        zhCN.settings.storage.restorePoints.manual.replace('{n}', '2'),
      )
      expect(summary.text()).toContain(
        zhCN.settings.storage.restorePoints.marked.replace('{n}', '1'),
      )
      // 9 个 item 名称均由 i18n 映射（切英文后键集合一致由护栏保证，这里抽查一个）
      expect(wrapper.text()).toContain(zhCN.settings.storage.items.jobs)
    } finally {
      wrapper.unmount()
      host.remove()
    }
  })

  it('② 点「立即清理」先只调用 dry_run=true，未确认不调用真删', async () => {
    const host = document.createElement('div')
    document.body.appendChild(host)
    const wrapper = mountStorage(host)
    try {
      await flush()
      await wrapper.findAll('[data-testid="cleanup-btn"]')[0].trigger('click')
      await flush()
      expect(mocks.cleanupCalls).toEqual([{ name: 'jobs', dry_run: true }])
      expect(mocks.cleanupCalls.some((c) => !c.dry_run)).toBe(false)
      // 预览把 estimated_deleted 放进 ConfirmGate.#preview
      expect(document.body.textContent).toContain(
        zhCN.settings.storage.cleanup.previewDeleted.replace('{n}', '3'),
      )
      // 仍停在预览步（无二次确认「确认执行」按钮）
      expect(bodyButton(zhCN.confirm.confirmBtn)).toBeUndefined()
    } finally {
      wrapper.unmount()
      host.remove()
    }
  })

  it('③ 确认后才调用 dry_run=false 且刷新清单', async () => {
    const host = document.createElement('div')
    document.body.appendChild(host)
    const wrapper = mountStorage(host)
    try {
      await flush()
      const beforeList = mocks.listCalls.length
      await wrapper.findAll('[data-testid="cleanup-btn"]')[0].trigger('click')
      await flush()
      // 预览 → 下一步
      const next = bodyButton(zhCN.confirm.next)
      expect(next).toBeDefined()
      next!.click()
      await flush()
      // 二次确认 → 真删
      const confirmBtn = bodyButton(zhCN.confirm.confirmBtn)
      expect(confirmBtn).toBeDefined()
      confirmBtn!.click()
      await flush()
      expect(mocks.cleanupCalls).toEqual([
        { name: 'jobs', dry_run: true },
        { name: 'jobs', dry_run: false },
      ])
      // 真删后刷新清单（listMaintenanceItems 再调一次）
      expect(mocks.listCalls.length).toBe(beforeList + 1)
    } finally {
      wrapper.unmount()
      host.remove()
    }
  })

  it('④ 预览 0 候选时不出现真删按钮 / 不调用真删', async () => {
    mocks.dryRunResult = dryRunResult({ estimated_deleted: 0, estimated_bytes: 0 })
    const host = document.createElement('div')
    document.body.appendChild(host)
    const wrapper = mountStorage(host)
    try {
      await flush()
      await wrapper.findAll('[data-testid="cleanup-btn"]')[0].trigger('click')
      await flush()
      expect(mocks.cleanupCalls).toEqual([{ name: 'jobs', dry_run: true }])
      expect(mocks.cleanupCalls.some((c) => !c.dry_run)).toBe(false)
      // 空态文案出现
      expect(document.body.textContent).toContain(zhCN.settings.storage.cleanup.empty)
      // 结果阶段取代步进：无「确认执行」真删按钮，也无「下一步」
      expect(bodyButton(zhCN.confirm.confirmBtn)).toBeUndefined()
      expect(bodyButton(zhCN.confirm.next)).toBeUndefined()
    } finally {
      wrapper.unmount()
      host.remove()
    }
  })

  it('中英键集合一致：9 个 item 名称在两种语言下都有译文', () => {
    for (const name of ITEM_NAMES) {
      const key = name as keyof typeof zhCN.settings.storage.items
      expect(zhCN.settings.storage.items[key]).toBeTruthy()
      expect(enUS.settings.storage.items[key]).toBeTruthy()
    }
  })

  it('批次 9 / R-028-18：代数控件下发当前值与上限，保存走 PUT /api/config 并刷新', async () => {
    const host = document.createElement('div')
    document.body.appendChild(host)
    const wrapper = mountStorage(host)
    try {
      await flush()
      const control = wrapper.find('[data-testid="keep-count-control"]')
      expect(control.exists()).toBe(true)
      expect(control.text()).toContain(zhCN.settings.storage.retention.keepCount)
      expect(control.text()).toContain('20')
      // 当前生效值由后端下发，不在前端硬编码
      const input = control.find('input')
      expect((input.element as HTMLInputElement).value).toBe('3')

      await wrapper.find('[data-testid="keep-count-save"]').trigger('click')
      await flush()
      expect(mocks.configPatches).toEqual([{ 'retention.site_restore_keep_count': '3' }])
      expect(mocks.listCalls.length).toBeGreaterThan(1) // 保存后刷新清单
    } finally {
      wrapper.unmount()
      host.remove()
    }
  })

  it('批次 9 / R-028-18：改配为 0（不按代数淘汰）也按字符串落键', async () => {
    const host = document.createElement('div')
    document.body.appendChild(host)
    const wrapper = mountStorage(host)
    try {
      await flush()
      const input = wrapper.find('[data-testid="keep-count-control"] input')
      await input.setValue('0')
      await input.trigger('change')
      await wrapper.find('[data-testid="keep-count-save"]').trigger('click')
      await flush()
      expect(mocks.configPatches.at(-1)).toEqual({ 'retention.site_restore_keep_count': '0' })
    } finally {
      wrapper.unmount()
      host.remove()
    }
  })
})
