/**
 * 审计日志分页回归（diagnosing-bugs 反馈环）——
 * 用户症状：「审计页有分页功能，但是所有审计记录只能显示 1 页」。
 *
 * 服务端分页（?limit=50&offset=N）由 queryAudit 承担，分页条用独立 <n-pagination>
 * （方案 B：n-data-table 不托管分页，itemCount 不会被覆写）。本用例锁死两端：
 *  ① 总数 > 一页时分页控件必须可见且给出真实总条目数（不是本页 50）；
 *  ② 翻到第 2 页必须带 offset=50 重拉，且表格渲染第 2 页记录。
 * 旧实现把分页交给 DataTable 托管却漏了 remote，会导致 itemCount=50 / 只剩 1 页。
 */
import { flushPromises, mount } from '@vue/test-utils'
import { VueQueryPlugin, QueryClient } from '@tanstack/vue-query'
import { NConfigProvider, NDataTable, NMessageProvider, NPagination } from 'naive-ui'
import { createPinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'
import { h, type Component } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import AuditPage from '@/pages/audit/index.vue'
import { i18n } from '@/i18n'
import { lightThemeOverrides } from '@/theme/tokens'

const state = vi.hoisted(() => {
  const TOTAL = 123
  const PAGE_SIZE = 50
  const calls: Array<Record<string, unknown>> = []
  function makeRows(start: number, count: number) {
    return Array.from({ length: count }, (_, i) => ({
      id: start + i,
      ts: '2026-10-19T10:00:00Z',
      action: 'repo.test',
      result: 'ok',
      target: `t-${start + i}`,
      detail: null,
      created_at: '2026-10-19T10:00:00Z',
    }))
  }
  return { TOTAL, PAGE_SIZE, calls, makeRows }
})

vi.mock('@/api/audit', () => ({
  queryAudit: vi.fn(async (params: Record<string, unknown>) => {
    state.calls.push({ ...params })
    const offset = Number(params.offset ?? 0)
    const count = Math.min(state.PAGE_SIZE, Math.max(0, state.TOTAL - offset))
    return {
      items: state.makeRows(offset, count),
      total: state.TOTAL,
      limit: state.PAGE_SIZE,
      offset,
      actions: ['repo.test'],
    }
  }),
  exportAuditNdjson: vi.fn(async () => ''),
  listAuditArchives: vi.fn(async () => []),
}))

function mountPage(component: Component) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:pathMatch(.*)*', component }],
  })
  return mount(NConfigProvider, {
    props: { themeOverrides: lightThemeOverrides },
    slots: { default: () => h(NMessageProvider, null, { default: () => h(component) }) },
    global: {
      plugins: [i18n, createPinia(), [VueQueryPlugin, { queryClient }], router],
    },
  })
}

beforeEach(() => {
  i18n.global.locale.value = 'zh-CN'
  state.calls.length = 0
})

describe('审计日志服务端分页（用户症状：只能显示 1 页）', () => {
  it('总数 123 条：分页控件可见，itemCount 是 123 而不是本页 50', async () => {
    const w = mountPage(AuditPage)
    await flushPromises()

    const pager = w.findComponent(NPagination)
    expect(pager.exists(), '分页控件应渲染（总数超过一页）').toBe(true)
    expect(pager.props('itemCount'), '分页总数应为服务端 total').toBe(state.TOTAL)
    expect(pager.props('disabled'), '加载中应禁用翻页').toBe(false)
    // 总数前缀（方案 B 显式补的 prefix，DataTable 托管时是内建白送的）
    expect(w.find('.n-pagination-prefix').text(), '分页条应显示总数前缀').toContain('123')
    // 用户症状「只能显示 1 页」：分页控件必须渲染出「2」「3」页码按钮。
    // itemCount 被覆写成 50 时只会有 1 页，这两个按钮都不存在。
    const pageButtons = w.findAll('.n-pagination-item--clickable').map((b) => b.text())
    expect(pageButtons, '应可见第 2 页按钮').toContain('2')
    expect(pageButtons, '应可见第 3 页按钮').toContain('3')
    // 数据表不得托管分页（否则又回到覆写 itemCount 的旧形态）
    expect(w.findComponent(NDataTable).props('pagination'), '表格不应接 :pagination').toBe(false)
    w.unmount()
  })

  it('翻到第 2 页：带 offset=50 重拉，且表格渲染第 2 页记录', async () => {
    const w = mountPage(AuditPage)
    await flushPromises()

    const pager = w.findComponent(NPagination)
    expect(pager.exists()).toBe(true)
    // 经真实分页组件的 update:page 派发（页面 @update:page 写回 page ref → queryKey 变化重拉）
    pager.vm.$emit('update:page', 2)
    await flushPromises()
    await flushPromises()

    expect(
      state.calls.some((c) => c.offset === state.PAGE_SIZE),
      '第 2 页必须带 offset=50 请求服务端',
    ).toBe(true)

    const table = w.findComponent(NDataTable)
    expect(table.props('data'), '第 2 页应展示服务端返回的第 2 页 50 行').toHaveLength(state.PAGE_SIZE)
    // 关键：断言「表格真正渲染出来的行」，而非仅 raw data prop。
    // 数据表不托管分页 → 服务端切好的 50 行应原样渲染，不做二次切片。
    const renderedRows = w.findAll('.n-data-table-tr')
    expect(renderedRows.length, '翻到第 2 页后表格不能空白').toBeGreaterThan(0)
    expect(w.text(), '表格应出现第 2 页首行目标 t-50').toContain('t-50')
    w.unmount()
  })
})
