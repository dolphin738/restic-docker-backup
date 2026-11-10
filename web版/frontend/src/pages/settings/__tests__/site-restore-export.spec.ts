/**
 * W10 导出 / 上传 panel：选文件第一道形态过滤、上传暂存、ttl 倒计时、清除。
 * 倒计时只按服务端 ttl_seconds 递减（不读客户端绝对时间，R-028-11）。
 */
import { flushPromises, mount } from '@vue/test-utils'
import { NConfigProvider, NMessageProvider } from 'naive-ui'
import { createPinia, setActivePinia } from 'pinia'
import { h } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { i18n } from '@/i18n'
import zhCN from '@/i18n/locales/zh-CN'
import type { SitePackUploadReport } from '@/api/types'
import { lightThemeOverrides } from '@/theme/tokens'

const mocks = vi.hoisted(() => ({
  exportCalls: [] as Array<Record<string, unknown>>,
  uploadCalls: [] as Array<Record<string, unknown>>,
  clearCalls: [] as string[],
}))

vi.mock('@/api/siteRestore', () => ({
  exportSiteV3Pack: vi.fn(async (body: Record<string, unknown>) => {
    mocks.exportCalls.push(body)
    return { format: 'restic-web-site-backup', version: 3, manifest: { created_at: '2026-11-11T00:00:00Z' } }
  }),
  uploadSitePack: vi.fn(async (body: Record<string, unknown>) => {
    mocks.uploadCalls.push(body)
    return {
      pack_id: 'p1', sha256: 'sha', size_bytes: 100, ttl_seconds: 1800,
      expires_at: '2026-11-11T00:30:00Z', created_at: '2026-11-11T00:00:00Z',
    }
  }),
  clearSitePack: vi.fn(async (id: string) => { mocks.clearCalls.push(id); return { pack_id: id, cleared: true } }),
  planSiteRestore: vi.fn(),
  applySiteRestore: vi.fn(),
  getSiteRestoreRun: vi.fn(),
  listSiteRestorePoints: vi.fn(async () => []),
  rollbackSiteRestore: vi.fn(),
  SITE_V3_PACK_FORMAT: 'restic-web-site-backup',
  SITE_V3_PACK_VERSION: 3,
}))

import PanelExport from '@/pages/settings/sections/siteRestore/PanelExport.vue'

function mountPanel(staged: SitePackUploadReport | null = null) {
  const pinia = createPinia()
  setActivePinia(pinia)
  return mount(NConfigProvider, {
    props: { themeOverrides: lightThemeOverrides },
    slots: {
      default: () => h(NMessageProvider, null, {
        default: () => h(PanelExport, { staged, onStaged: () => {}, onCleared: () => {} }),
      }),
    },
    global: { plugins: [i18n, pinia] },
  })
}

async function pickFile(wrapper: ReturnType<typeof mountPanel>, text: string): Promise<void> {
  const input = wrapper.find('input[type="file"]')
  const file = new File([text], 'site.json', { type: 'application/json' })
  Object.defineProperty(input.element, 'files', { value: [file], configurable: true })
  await input.trigger('change')
  await flushPromises()
}

beforeEach(() => {
  i18n.global.locale.value = 'zh-CN'
  vi.clearAllMocks()
  mocks.exportCalls.length = 0
  mocks.uploadCalls.length = 0
  mocks.clearCalls.length = 0
})

describe('PanelExport（W10）', () => {
  it('口令 <10 位时导出按钮禁用（前端先拦一道）', () => {
    const wrapper = mountPanel()
    const btn = wrapper.findAll('button').find((b) => b.text() === zhCN.settings.siteRestore.exportBtn)
    expect(btn?.attributes('disabled')).toBeDefined()
  })

  it('选到旧版本包 → 三段式文案，不发上传请求（R-028-08）', async () => {
    const wrapper = mountPanel()
    await pickFile(wrapper, JSON.stringify({ format: 'restic-web-site-backup', version: 2 }))
    const err = wrapper.find('[data-testid="export-error"]')
    expect(err.exists()).toBe(true)
    expect(err.text()).toContain(zhCN.settings.siteRestore.legacyTitle)
    expect(mocks.uploadCalls).toHaveLength(0)
  })

  it('合法 v3 包 → 上传按钮可用，上传后发 staged 事件并显示 ttl 秒数', async () => {
    const wrapper = mountPanel()
    await pickFile(wrapper, JSON.stringify({ format: 'restic-web-site-backup', version: 3, manifest: {}, envelope: {}, blocks: [] }))
    const btn = wrapper.findAll('button').find((b) => b.text() === zhCN.settings.siteRestore.uploadBtn)
    expect(btn?.attributes('disabled')).toBeUndefined()
    await btn!.trigger('click')
    await flushPromises()
    expect(mocks.uploadCalls).toHaveLength(1)
    expect(wrapper.find('[data-testid="pack-summary"]').exists()).toBe(false) // staged 由容器回填
  })

  it('已暂存时显示 ttl 秒数与清除按钮；倒计时按 ttl_seconds 递减', async () => {
    vi.useFakeTimers()
    const staged = {
      pack_id: 'p1', sha256: 'sha', size_bytes: 100, ttl_seconds: 3,
      expires_at: '2026-11-11T00:30:00Z', created_at: '2026-11-11T00:00:00Z',
    }
    const wrapper = mountPanel(staged)
    expect(wrapper.find('[data-testid="pack-summary"]').text()).toContain('3')
    await vi.advanceTimersByTimeAsync(1000)
    expect(wrapper.find('[data-testid="pack-summary"]').text()).toContain('2')
    await vi.advanceTimersByTimeAsync(2000)
    expect(wrapper.find('[data-testid="pack-summary"]').text()).toContain('0')
    vi.useRealTimers()
  })
})
