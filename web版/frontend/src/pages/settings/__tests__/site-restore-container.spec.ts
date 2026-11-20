/**
 * W10 卡片容器接线：三个 panel 同卡 + 安全文案常驻 + 状态共享（不各持第二份真源）。
 */
import { flushPromises, mount } from '@vue/test-utils'
import { NConfigProvider, NMessageProvider } from 'naive-ui'
import { createPinia, setActivePinia } from 'pinia'
import { h } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { i18n } from '@/i18n'
import zhCN from '@/i18n/locales/zh-CN'

beforeEach(() => { i18n.global.locale.value = 'zh-CN' })
import { lightThemeOverrides } from '@/theme/tokens'

vi.mock('@/api/siteRestore', () => ({
  backupSitePack: vi.fn(),
  downloadSiteBackupUrl: vi.fn((name: string) => `/api/site-backup/exports/${name}/download`),
  getLastBackup: vi.fn(async () => null),
  uploadSitePack: vi.fn(),
  clearSitePack: vi.fn(),
  planSiteRestore: vi.fn(),
  applySiteRestore: vi.fn(),
  getSiteRestoreRun: vi.fn(),
  listSiteRestorePoints: vi.fn(async () => []),
  rollbackSiteRestore: vi.fn(),
  SITE_V3_PACK_FORMAT: 'restic-web-site-backup',
  SITE_V3_PACK_VERSION: 3,
}))

vi.mock('@/api/config', () => ({ getConfig: vi.fn(async () => ({ items: [] })) }))
vi.mock('@/api/settings', () => ({ saveConfigPatch: vi.fn(async () => ({})) }))
vi.mock('@/composables/useConfigPatch', () => ({
  useConfigPatch: vi.fn(() => ({ saving: { value: false }, save: vi.fn(async () => true) })),
}))
vi.mock('@tanstack/vue-query', async () => {
  const { ref } = await import('vue')
  return { useQuery: vi.fn(() => ({ data: ref({ items: [] }), refetch: vi.fn() })) }
})

// 容器会挂载 PanelExport；隔离单元清单取数，避免测试发真实请求。
vi.mock('@/api/siteUnits', () => ({
  loadExportUnits: vi.fn(async () => []),
  selectedUnitsToPayload: vi.fn(() => null),
  SITE_GLOBAL_UNIT_ID: 'global',
  SITE_ADMIN_UNIT_ID: 'admin',
}))

import SectionSiteRestore from '@/pages/settings/sections/SectionSiteRestore.vue'

function mountCard() {
  const pinia = createPinia()
  setActivePinia(pinia)
  return mount(NConfigProvider, {
    props: { themeOverrides: lightThemeOverrides },
    slots: { default: () => h(NMessageProvider, null, { default: () => h(SectionSiteRestore) }) },
    global: { plugins: [i18n, pinia] },
  })
}

describe('SectionSiteRestore 容器（W10）', () => {
  it('三个 panel 同卡渲染，深链 id 仍是 #sec-siteBackup', async () => {
    const wrapper = mountCard()
    await flushPromises()
    expect(wrapper.find('[data-testid="panel-export"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="panel-plan"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="panel-points"]').exists()).toBe(true)
    expect(wrapper.find('#sec-siteBackup').exists()).toBe(true)
  })

  it('R-028-11 信封两句 + 暂存 + DEK 窗口 + 追溯上限常驻（非折叠）', async () => {
    const wrapper = mountCard()
    await flushPromises()
    const html = wrapper.html()
    expect(html).toContain(zhCN.settings.siteRestore.envelopeOnlyPack)
    expect(html).toContain(zhCN.settings.siteRestore.envelopeBoth)
    expect(html).toContain(zhCN.settings.siteRestore.stagingNotice)
    expect(html).toContain(zhCN.settings.siteRestore.dekWindow)
    expect(html).toContain(zhCN.settings.siteRestore.traceLimit)
  })

  it('常驻面板样式走共用 settings__panel，不重复定义', () => {
    const wrapper = mountCard()
    expect(wrapper.find('.settings__panel').exists()).toBe(true)
  })
})
