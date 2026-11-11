/**
 * W10 + 批次 3：导出 / 上传 panel。
 *
 * 覆盖 §12.6 前端验收清单 #1（单元列表/置灰/全选/依赖提示/导出 units）、
 * #6（包摘要 7 项）、暂存倒计时与清除后状态位、P0-7 两种过期文案分流。
 * 倒计时只按服务端 ttl_seconds 递减（不读客户端绝对时间，R-028-11）。
 */
import { flushPromises, mount } from '@vue/test-utils'
import { NCheckbox, NConfigProvider, NMessageProvider } from 'naive-ui'
import { createPinia, setActivePinia } from 'pinia'
import { h } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { i18n } from '@/i18n'
import zhCN from '@/i18n/locales/zh-CN'
import type { SitePackUploadReport } from '@/api/types'
import { copyWithNotify } from '@/utils/clipboard'
import { lightThemeOverrides } from '@/theme/tokens'

vi.mock('@/utils/clipboard', () => ({ copyWithNotify: vi.fn(async () => {}) }))

const mocks = vi.hoisted(() => ({
  exportCalls: [] as Array<Record<string, unknown>>,
  uploadCalls: [] as Array<Record<string, unknown>>,
  clearCalls: [] as string[],
  graph: { units: [], edges: [], advisories: [] } as {
    units: unknown[]
    edges: Array<{ from: string; to: string; reason_code: string; reason_text: string }>
    advisories: Array<{ owner: string; code: string; detail: string; hint: string }>
  },
  units: [
    { id: 'r1', name: '默认仓库', kind: 'repo', tasks: 3, creds: 2, configRows: 0, passfileConfigured: true, disabled: false },
    { id: 'r2', name: 'NAS-冷备', kind: 'repo', tasks: 1, creds: 0, configRows: 0, passfileConfigured: true, disabled: false },
    { id: 'global', name: '', kind: 'global', tasks: 0, creds: 0, configRows: 12, passfileConfigured: true, disabled: false },
    { id: 'admin', name: '', kind: 'admin', tasks: 0, creds: 0, configRows: 0, passfileConfigured: true, disabled: false },
  ],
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

// 只替掉「取数」，保留真实 selectedUnitsToPayload，确保导出 payload 口径被测到。
vi.mock('@/api/siteUnits', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/siteUnits')>()
  return {
    ...actual,
    loadExportUnits: vi.fn(async () => mocks.units),
    loadUnitGraph: vi.fn(async () => mocks.graph),
  }
})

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

function stagedPack(ttl = 1800): SitePackUploadReport {
  return {
    pack_id: 'p1', sha256: 'abcdef1234567890', size_bytes: 100, ttl_seconds: ttl,
    expires_at: '2026-11-11T00:30:00Z', created_at: '2026-11-11T00:00:00Z',
  }
}

function button(wrapper: ReturnType<typeof mountPanel>, label: string) {
  return wrapper.findAll('button').find((b) => b.text() === label)
}

/** 单元行内的勾选框（排除两个组头三态框，S1-3 新增）。 */
function unitBoxes(wrapper: ReturnType<typeof mountPanel>) {
  return wrapper.findAllComponents(NCheckbox).filter(
    (box) => !String(box.attributes('data-testid') ?? '').startsWith('group-toggle'),
  )
}

beforeEach(() => {
  i18n.global.locale.value = 'zh-CN'
  vi.clearAllMocks()
  mocks.exportCalls.length = 0
  mocks.uploadCalls.length = 0
  mocks.clearCalls.length = 0
  mocks.units[1].disabled = false
  mocks.units[1].passfileConfigured = true
  mocks.graph = { units: [], edges: [], advisories: [] }
  localStorage.clear()
})

describe('PanelExport（W10 基线）', () => {
  it('口令 <10 位时导出按钮禁用（前端先拦一道）', () => {
    const wrapper = mountPanel()
    expect(button(wrapper, zhCN.settings.siteRestore.exportBtn)?.attributes('disabled')).toBeDefined()
  })

  it('选到旧版本包 → 三段式文案，不发上传请求（R-028-08）', async () => {
    const wrapper = mountPanel()
    await pickFile(wrapper, JSON.stringify({ format: 'restic-web-site-backup', version: 2 }))
    const err = wrapper.find('[data-testid="export-error"]')
    expect(err.exists()).toBe(true)
    expect(err.text()).toContain(zhCN.settings.siteRestore.legacyTitle)
    expect(mocks.uploadCalls).toHaveLength(0)
  })

  it('合法 v3 包 → 上传按钮可用，上传后发 staged 事件', async () => {
    const wrapper = mountPanel()
    await pickFile(wrapper, JSON.stringify({ format: 'restic-web-site-backup', version: 3, manifest: {}, envelope: {}, blocks: [] }))
    expect(button(wrapper, zhCN.settings.siteRestore.uploadBtn)?.attributes('disabled')).toBeUndefined()
    await button(wrapper, zhCN.settings.siteRestore.uploadBtn)!.trigger('click')
    await flushPromises()
    expect(mocks.uploadCalls).toHaveLength(1)
    expect(wrapper.find('[data-testid="pack-summary"]').exists()).toBe(false) // staged 由容器回填
  })

  it('已暂存时显示 ttl 秒数与清除按钮；倒计时按 ttl_seconds 递减', async () => {
    vi.useFakeTimers()
    const wrapper = mountPanel(stagedPack(3))
    expect(wrapper.find('[data-testid="pack-summary"]').text()).toContain('3')
    await vi.advanceTimersByTimeAsync(1000)
    expect(wrapper.find('[data-testid="pack-summary"]').text()).toContain('2')
    await vi.advanceTimersByTimeAsync(2000)
    expect(wrapper.find('[data-testid="pack-summary"]').text()).toContain('0')
    vi.useRealTimers()
  })
})

describe('PanelExport（批次 3 #1 / #6）', () => {
  it('单元列表：名称 + N任务·N凭据 + 全选按钮 + 依赖提示，默认全选', async () => {
    const wrapper = mountPanel()
    await flushPromises()
    expect(wrapper.findAll('[data-testid="export-unit"]')).toHaveLength(4)
    expect(wrapper.text()).toContain('默认仓库')
    expect(wrapper.text()).toContain('3 个任务')
    expect(wrapper.text()).toContain('2 组凭据')
    expect(wrapper.text()).toContain(zhCN.settings.siteRestore.unitsGlobal)
    expect(wrapper.text()).toContain(zhCN.settings.siteRestore.allUnits)
    expect(wrapper.find('[data-testid="dependency-hint"]').text()).toContain(zhCN.settings.siteRestore.unitsDependencyHint)
    expect(wrapper.find('[data-testid="units-selected"]').text()).toContain('4/4')
  })

  it('未配口令的仓库置灰给原因；可选仓库不置灰（反向断言）', async () => {
    mocks.units[1].disabled = true
    mocks.units[1].passfileConfigured = false
    const wrapper = mountPanel()
    await flushPromises()
    expect(wrapper.findAll('[data-testid="unit-disabled"]')).toHaveLength(1)
    expect(wrapper.find('[data-testid="unit-disabled"]').text()).toContain(zhCN.settings.siteRestore.unitsPassfileMissing)
    const boxes = unitBoxes(wrapper)
    expect(boxes).toHaveLength(4)
    expect(boxes.find((b) => b.text().includes('NAS-冷备'))?.props('disabled')).toBe(true)
    expect(boxes.find((b) => b.text().includes('默认仓库'))?.props('disabled')).toBe(false)
  })

  it('默认全选 → units=null；取消一项 → 显式数组（P0-4 导出选择真的生效）', async () => {
    const wrapper = mountPanel()
    await flushPromises()
    await wrapper.find('input[type="password"]').setValue('long-password-x')
    await button(wrapper, zhCN.settings.siteRestore.exportBtn)!.trigger('click')
    await flushPromises()
    expect(mocks.exportCalls[0].units).toBeNull()

    await unitBoxes(wrapper).find((b) => b.text().includes('默认仓库'))!.vm.$emit('update:checked', false)
    await flushPromises()
    await button(wrapper, zhCN.settings.siteRestore.exportBtn)!.trigger('click')
    await flushPromises()
    expect(mocks.exportCalls[1].units).toEqual(['r2', 'global', 'admin'])
    expect(mocks.exportCalls[1].units).not.toContain('r1')
  })

  it('有置灰仓库时全选也不退化成 null，且置灰项不入包（反向断言）', async () => {
    mocks.units[1].disabled = true
    const wrapper = mountPanel()
    await flushPromises()
    await wrapper.find('input[type="password"]').setValue('long-password-x')
    await button(wrapper, zhCN.settings.siteRestore.exportBtn)!.trigger('click')
    await flushPromises()
    expect(mocks.exportCalls[0].units).toEqual(['r1', 'global', 'admin'])
    expect(mocks.exportCalls[0].units).not.toBeNull()
  })

  it('包摘要 7 项来自明文清单，签名态可判定', async () => {
    const wrapper = mountPanel()
    await pickFile(wrapper, JSON.stringify({
      format: 'restic-web-site-backup', version: 3,
      manifest: { created_at: '2026-11-11T02:11:00Z', app_version: '1.0.0', totals: { units: 6 }, units: [{}, {}, {}, {}, {}, {}] },
      envelope: {}, blocks: Array.from({ length: 18 }, () => ({})),
    }))
    const details = wrapper.find('[data-testid="pack-details"]')
    expect(details.exists()).toBe(true)
    // 批次 3 的 7 项 + S1-5 的「自动加入项」= 8 行
    expect(wrapper.findAll('[data-testid="pack-details"] > div')).toHaveLength(8)
    expect(wrapper.find('[data-testid="pack-auto-included"]').exists()).toBe(true)
    expect(details.text()).toContain('v3')
    expect(details.text()).toContain('2026-11-11T02:11:00Z')
    expect(details.text()).toContain('1.0.0')
    expect(details.text()).toContain('6')
    expect(details.text()).toContain('18')
    expect(details.text()).toContain(zhCN.settings.siteRestore.summarySignedNo)
  })

  it('清除暂存后给「请重新上传包」状态位', async () => {
    const wrapper = mountPanel(stagedPack())
    await button(wrapper, zhCN.settings.siteRestore.clearBtn)!.trigger('click')
    await flushPromises()
    expect(mocks.clearCalls).toEqual(['p1'])
    expect(wrapper.find('[data-testid="reupload-hint"]').text()).toContain(zhCN.settings.siteRestore.reuploadHint)
  })

  it('暂存到期文案 ≠ 预检过期文案（P0-7 前端两码分流）', () => {
    const wrapper = mountPanel(stagedPack(0))
    expect(wrapper.text()).toContain(zhCN.settings.siteRestore.stagedExpired)
    expect(wrapper.text()).not.toContain(zhCN.settings.siteRestore.expired)
  })
})

describe('PanelExport（批次 4 S1-2/S1-3/S1-5 判据 8–12、15–17）', () => {
  it('S1-2 生成的口令 32 位且不含易混淆字符；复制恰好调用一次', async () => {
    const wrapper = mountPanel()
    await flushPromises()
    const generate = button(wrapper, zhCN.common.generatePassword)
    expect(generate).toBeDefined()
    await generate!.trigger('click')
    await flushPromises()

    const value = (wrapper.find('input[type="password"]').element as HTMLInputElement).value
    expect(value).toHaveLength(32)
    expect(value).not.toMatch(/[0O1lI]/)
    expect(wrapper.find('[data-testid="password-save-hint"]').text()).toContain('遗忘')
    // 不加二次确认口令（owner 明确）
    expect(wrapper.findAll('input[type="password"]')).toHaveLength(1)

    await button(wrapper, zhCN.common.copy)!.trigger('click')
    await flushPromises()
    expect(vi.mocked(copyWithNotify)).toHaveBeenCalledTimes(1)
    expect(vi.mocked(copyWithNotify).mock.calls[0][0]).toBe(value)
  })

  it('S1-3 判据 9/10：偏好夹紧后写入、可复原；非法值回落默认不抛错', async () => {
    const first = mountPanel()
    await flushPromises()
    await first.find('[data-testid="pref-col-min"]').setValue('250')
    await first.find('[data-testid="pref-col-min"]').trigger('change')
    await first.find('[data-testid="pref-max-height"]').setValue('400')
    await first.find('[data-testid="pref-max-height"]').trigger('change')
    const stored = JSON.parse(localStorage.getItem('restic-web.site-restore.unit-list') ?? '{}')
    expect(stored).toEqual({ colMin: 250, maxHeight: 400 })
    first.unmount()

    const second = mountPanel()
    await flushPromises()
    expect((second.find('[data-testid="pref-col-min"]').element as HTMLInputElement).value).toBe('250')
    expect((second.find('[data-testid="pref-max-height"]').element as HTMLInputElement).value).toBe('400')
    second.unmount()

    localStorage.setItem(
      'restic-web.site-restore.unit-list',
      JSON.stringify({ colMin: 'abc', maxHeight: -1 }),
    )
    const bad = mountPanel()
    await flushPromises()
    expect((bad.find('[data-testid="pref-col-min"]').element as HTMLInputElement).value).toBe('190')
    expect((bad.find('[data-testid="pref-max-height"]').element as HTMLInputElement).value).toBe('300')
    expect(bad.findAll('[data-testid="export-unit"]')).toHaveLength(4)
    bad.unmount()

    localStorage.setItem(
      'restic-web.site-restore.unit-list',
      JSON.stringify({ colMin: 9999, maxHeight: 9999 }),
    )
    const high = mountPanel()
    await flushPromises()
    expect((high.find('[data-testid="pref-col-min"]').element as HTMLInputElement).value).toBe('320')
    expect((high.find('[data-testid="pref-max-height"]').element as HTMLInputElement).value).toBe('520')
  })

  it('S1-3 判据 11：折叠只影响渲染，不改变 payload.units', async () => {
    const wrapper = mountPanel()
    await flushPromises()
    await wrapper.find('input[type="password"]').setValue('long-password-x')
    // 取消 admin，让 payload 是显式数组（比 null 更具断言力）
    await unitBoxes(wrapper).find((b) => b.text().includes(zhCN.settings.siteRestore.unitsAdmin))!
      .vm.$emit('update:checked', false)
    await button(wrapper, zhCN.settings.siteRestore.exportBtn)!.trigger('click')
    await flushPromises()
    const before = mocks.exportCalls[0].units

    await wrapper.find('[data-testid="group-repos"] button').trigger('click')
    await flushPromises()
    expect(wrapper.findAll('[data-testid="export-unit"]')).toHaveLength(2) // 仓库组已折叠
    await button(wrapper, zhCN.settings.siteRestore.exportBtn)!.trigger('click')
    await flushPromises()
    expect(mocks.exportCalls[1].units).toEqual(before)
  })

  it('S1-5 判据 15/16/17：依赖自动加入只用于显示，不进 payload；单向边不被臆造', async () => {
    mocks.graph.edges = [
      { from: 'r1', to: 'r2', reason_code: 'G3:mirror', reason_text: '因镜像自动加入' },
      { from: 'r1', to: 'global', reason_code: 'G5:default_global', reason_text: '因全局自动加入' },
    ]
    const wrapper = mountPanel()
    await flushPromises()
    // 清空后只勾 r1 → r2 / global 应显示为自动加入且不可取消
    await button(wrapper, zhCN.settings.siteRestore.unitsClear)!.trigger('click')
    await unitBoxes(wrapper).find((b) => b.text().includes('默认仓库'))!
      .vm.$emit('update:checked', true)
    await flushPromises()

    expect(wrapper.findAll('[data-testid="unit-auto-included"]')).toHaveLength(2)
    expect(wrapper.find('[data-testid="units-auto-count"]').text()).toContain('2')
    const boxes = unitBoxes(wrapper)
    expect(boxes.find((b) => b.text().includes('NAS-冷备'))?.props('disabled')).toBe(true)
    expect(boxes.find((b) => b.text().includes(zhCN.settings.siteRestore.unitsGlobal))?.props('disabled')).toBe(true)
    // 反向：未勾 r1 时 r2 必须可自由取消（不勾 r1 → 无自动加入）
    mocks.graph.edges = []
    wrapper.unmount()
    const clean = mountPanel()
    await flushPromises()
    expect(clean.findAll('[data-testid="unit-auto-included"]')).toHaveLength(0)
    expect(unitBoxes(clean).find((b) => b.text().includes('NAS-冷备'))?.props('disabled')).toBe(false)
    clean.unmount()

    // 判据 17：payload 只含显式勾选（r1），自动加入项不得写入
    mocks.graph.edges = [
      { from: 'r1', to: 'r2', reason_code: 'G3:mirror', reason_text: '因镜像自动加入' },
      { from: 'r1', to: 'global', reason_code: 'G5:default_global', reason_text: '因全局自动加入' },
    ]
    const forPayload = mountPanel()
    await flushPromises()
    await forPayload.find('input[type="password"]').setValue('long-password-x')
    await button(forPayload, zhCN.settings.siteRestore.unitsClear)!.trigger('click')
    await unitBoxes(forPayload).find((b) => b.text().includes('默认仓库'))!
      .vm.$emit('update:checked', true)
    await button(forPayload, zhCN.settings.siteRestore.exportBtn)!.trigger('click')
    await flushPromises()
    expect(mocks.exportCalls.at(-1)?.units).toEqual(['r1'])
  })
})
