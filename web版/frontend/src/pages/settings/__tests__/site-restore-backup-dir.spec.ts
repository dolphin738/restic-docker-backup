/**
 * 备份保存路径回显回归（真机 Bug：保存路径保存成功后，重新登录输入框仍是灰色占位）。
 *
 * 根因链路：设置页分区是 v-if 挂载，且 configQuery 与其余分区共享
 * `['config', 'settings-page']`。切到「全站备份/恢复」分区（或重新登录后直达深链）时，
 * 配置数据往往已由别的分区预热进 vue-query 缓存；PanelExport 的回填 watch 缺
 * `immediate`，挂载那一刻数据已就位、之后再无变化 → 回填永远不执行。
 *
 * 本 spec 锁死三条链路：缓存数据挂载即回显 / 保存 → refetch → 回显且 dirty 复位 /
 * env 覆盖只读置灰不破。useConfigPatch 用真实实现，只有 transport 与 query 被替身。
 */
import { flushPromises, mount } from '@vue/test-utils'
import { NConfigProvider, NMessageProvider } from 'naive-ui'
import { createPinia, setActivePinia } from 'pinia'
import { h } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { i18n } from '@/i18n'
import type { ConfigItem, ConfigResponse, SitePackUploadReport } from '@/api/types'
import { lightThemeOverrides } from '@/theme/tokens'

const KEY = 'site.backup_output_dir'

/** 跨 vi.mock 工厂与用例共享的 query 数据/refetch 句柄。 */
const harness = vi.hoisted(() => ({
  data: null as unknown as { value: ConfigResponse },
  refetch: vi.fn(async () => undefined),
}))

vi.mock('@tanstack/vue-query', async () => {
  const { ref } = await import('vue')
  harness.data = ref<ConfigResponse>({ items: [], passfile_status: 'configured' })
  return {
    useQuery: vi.fn(() => ({ data: harness.data, refetch: harness.refetch })),
  }
})
vi.mock('@/api/config', () => ({ getConfig: vi.fn(async () => ({ items: [] })) }))
vi.mock('@/api/settings', () => ({
  saveConfigPatch: vi.fn(async () => ({})),
}))
vi.mock('@/utils/clipboard', () => ({ copyWithNotify: vi.fn(async () => {}) }))
vi.mock('@/api/siteRestore', () => ({
  backupSitePack: vi.fn(),
  clearSitePack: vi.fn(),
  downloadSiteBackupUrl: vi.fn(() => ''),
  getLastBackup: vi.fn(async () => null),
  uploadSitePack: vi.fn(),
  SITE_V3_PACK_FORMAT: 'restic-web-site-backup',
  SITE_V3_PACK_VERSION: 3,
}))
vi.mock('@/api/siteUnits', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/siteUnits')>()
  return {
    ...actual,
    loadExportUnits: vi.fn(async () => []),
    loadUnitGraph: vi.fn(async () => ({ units: [], edges: [], advisories: [] })),
  }
})

import PanelExport from '@/pages/settings/sections/siteRestore/PanelExport.vue'
import { saveConfigPatch } from '@/api/settings'

/** E06 对未配置键会回 source='default'（types.ts 只声明 ui/env，此处按真机形态构造）。 */
function item(value: string, source: ConfigItem['source'] | 'default' = 'ui'): ConfigItem {
  return {
    key: KEY,
    value,
    has_value: value !== '',
    source: source as ConfigItem['source'],
    sensitive: false,
    degraded: false,
    degraded_reason: null,
  }
}

function setConfig(items: ConfigItem[]): void {
  harness.data.value = { items, passfile_status: 'configured' }
}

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

function inputValue(wrapper: ReturnType<typeof mountPanel>): string {
  return (wrapper.find('[data-testid="backup-dir-input"] input').element as HTMLInputElement).value
}

beforeEach(() => {
  i18n.global.locale.value = 'zh-CN'
  setConfig([])
  // clearMocks 只清调用记录；这里把上一用例的 once 实现也清掉，恢复默认空实现。
  harness.refetch.mockReset()
  harness.refetch.mockImplementation(async () => undefined)
})

describe('PanelExport 备份保存路径回显（真机 Bug 回归）', () => {
  it('挂载时 query 已有缓存值（切分区 / 重新登录）→ 输入框立即回显已保存路径', async () => {
    // 模拟设置页默认分区已预热同一个 ['config','settings-page'] 查询：
    // 组件挂载时数据已在，之后没有任何 data 变化 —— 这正是旧实现漏掉的场景。
    setConfig([item('/data/backups')])

    const wrapper = mountPanel()
    await flushPromises()

    expect(inputValue(wrapper)).toBe('/data/backups')
    expect(wrapper.find('[data-testid="backup-dir-save"]').attributes('disabled')).toBeDefined()
  })

  it('保存 → 重新加载配置 → 回显新值且 dirty 复位（完整链路）', async () => {
    setConfig([item('', 'default')])
    const wrapper = mountPanel()
    await flushPromises()
    expect(inputValue(wrapper)).toBe('')

    await wrapper.find('[data-testid="backup-dir-input"] input').setValue('/sources/backups')
    const saveBtn = wrapper.find('[data-testid="backup-dir-save"]')
    expect(saveBtn.attributes('disabled')).toBeUndefined()

    harness.refetch.mockImplementationOnce(async () => {
      // refetch 拿到服务端最新 DB 值（真实链路里由 E06 GET /api/config 返回）
      setConfig([item('/sources/backups')])
      return undefined
    })
    await saveBtn.trigger('click')
    await flushPromises()

    expect(saveConfigPatch).toHaveBeenCalledWith({ [KEY]: '/sources/backups' })
    expect(harness.refetch).toHaveBeenCalledTimes(1)
    expect(inputValue(wrapper)).toBe('/sources/backups')
    expect(wrapper.find('[data-testid="backup-dir-save"]').attributes('disabled')).toBeDefined()
  })

  it('env 覆盖的键只读置灰，值仍来自 env 且保存按钮禁用', async () => {
    setConfig([item('/data/from-env', 'env')])

    const wrapper = mountPanel()
    await flushPromises()

    const input = wrapper.find('[data-testid="backup-dir-input"] input')
    expect((input.element as HTMLInputElement).value).toBe('/data/from-env')
    expect(input.attributes('disabled')).toBeDefined()
    expect(wrapper.find('[data-testid="backup-dir-save"]').attributes('disabled')).toBeDefined()
    expect(saveConfigPatch).not.toHaveBeenCalled()
  })
})
