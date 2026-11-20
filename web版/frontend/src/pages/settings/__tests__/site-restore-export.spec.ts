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
vi.mock('@/api/config', () => ({
  getConfig: vi.fn(async () => ({ items: [{ key: 'site.backup_output_dir', value: '', source: 'default' }] })),
}))
vi.mock('@/api/settings', () => ({ saveConfigPatch: vi.fn(async () => ({})) }))
vi.mock('@/composables/useConfigPatch', () => ({
  useConfigPatch: vi.fn(() => ({ saving: { value: false }, save: vi.fn(async () => true) })),
}))
vi.mock('@tanstack/vue-query', async () => {
  const { ref } = await import('vue')
  return { useQuery: vi.fn(() => ({ data: ref({ items: [] }), refetch: vi.fn() })) }
})

const mocks = vi.hoisted(() => ({
  lastBackup: null as { backup_filename: string; manifest_short: string; units: number; blocks: number } | null,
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
  backupSitePack: vi.fn(async (body: Record<string, unknown>) => {
    mocks.exportCalls.push(body)
    return {
      backup_filename: 'restic-web-site-v3-abcdef123456.json',
      manifest_short: 'abcdef123456', units: 4, blocks: 8,
    }
  }),
  downloadSiteBackupUrl: vi.fn((name: string) => `/api/site-backup/exports/${name}/download`),
  getLastBackup: vi.fn(async () => mocks.lastBackup),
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
import { loadExportUnits } from '@/api/siteUnits'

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

/** 打磨 #1 之后导出要二次确认：统一按「两次一致」填（强口令 15 位四类字符）。 */
async function fillPassword(
  wrapper: ReturnType<typeof mountPanel>,
  value = 'LongEnough-Pass-1',
): Promise<void> {
  const inputs = wrapper.findAll('input[type="password"]')
  await inputs[0].setValue(value)
  await inputs[1].setValue(value)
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
  mocks.lastBackup = null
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
    await fillPassword(wrapper)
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
    await fillPassword(wrapper)
    await button(wrapper, zhCN.settings.siteRestore.exportBtn)!.trigger('click')
    await flushPromises()
    expect(mocks.exportCalls[0].units).toEqual(['r1', 'global', 'admin'])
    expect(mocks.exportCalls[0].units).not.toBeNull()
  })

  it('包摘要 6 项来自明文清单，且不再出现「是否签名」行（批次 10 / R-028-16 已取消）', async () => {
    const wrapper = mountPanel()
    await pickFile(wrapper, JSON.stringify({
      format: 'restic-web-site-backup', version: 3,
      manifest: { created_at: '2026-11-11T02:11:00Z', app_version: '1.0.0', totals: { units: 6 }, units: [{}, {}, {}, {}, {}, {}] },
      envelope: {}, blocks: Array.from({ length: 18 }, () => ({})),
    }))
    const details = wrapper.find('[data-testid="pack-details"]')
    expect(details.exists()).toBe(true)
    // 批次 10：移除「是否签名」行 → 6 项 + S1-5 的「自动加入项」= 7 行
    expect(wrapper.findAll('[data-testid="pack-details"] > div')).toHaveLength(7)
    expect(wrapper.find('[data-testid="pack-auto-included"]').exists()).toBe(true)
    expect(details.text()).toContain('v3')
    expect(details.text()).toContain('2026-11-11T02:11:00Z')
    expect(details.text()).toContain('1.0.0')
    expect(details.text()).toContain('6')
    expect(details.text()).toContain('18')
    expect(details.text()).not.toContain('签名')
    expect(details.text()).not.toContain('Signature')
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
    // 打磨 #1（owner 2026-11-12 定「确认口令要」）：口令 + 确认，共两个输入框
    expect(wrapper.findAll('input[type="password"]')).toHaveLength(2)

    await button(wrapper, zhCN.common.copy)!.trigger('click')
    await flushPromises()
    expect(vi.mocked(copyWithNotify)).toHaveBeenCalledTimes(1)
    expect(vi.mocked(copyWithNotify).mock.calls[0][0]).toBe(value)
  })

  it('S1-3 判据 9/10：列宽与高度是定版样式，不给用户调节也不落 localStorage（反向断言）', async () => {
    const wrapper = mountPanel()
    await flushPromises()

    expect(wrapper.find('[data-testid="units-card"]').exists()).toBe(true)
    // 定版：没有滑杆，也没有偏好存储键（owner 2026-11-12 明确去掉）
    expect(wrapper.findAll('input[type="range"]')).toHaveLength(0)
    expect(wrapper.find('[data-testid="pref-col-min"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="pref-max-height"]').exists()).toBe(false)
    expect(localStorage.getItem('restic-web.site-restore.unit-list')).toBeNull()

    // 网格仍自适应（列宽定值 190）、列表仍有高度上限（CSS 固定，非内联可调）
    const grid = wrapper.find('.site-restore__grid')
    expect(grid.attributes('style')).toContain('minmax(190px, 1fr)')
    expect(wrapper.find('[data-testid="unit-list"]').attributes('style')).toBeUndefined()
    wrapper.unmount()
  })

  it('S1-3 判据 11：折叠只影响渲染，不改变 payload.units', async () => {
    const wrapper = mountPanel()
    await flushPromises()
    await fillPassword(wrapper)
    // 取消 admin，让 payload 是显式数组（比 null 更具断言力）
    await unitBoxes(wrapper).find((b) => b.text().includes(zhCN.settings.siteRestore.unitsAdmin))!
      .vm.$emit('update:checked', false)
    await button(wrapper, zhCN.settings.siteRestore.exportBtn)!.trigger('click')
    await flushPromises()
    const before = mocks.exportCalls[0].units

    // 组头整行可点折叠（定版交互：不再有独立折叠按钮）
    await wrapper.find('[data-testid="group-repos"]').trigger('click')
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
    await fillPassword(forPayload)
    await button(forPayload, zhCN.settings.siteRestore.unitsClear)!.trigger('click')
    await unitBoxes(forPayload).find((b) => b.text().includes('默认仓库'))!
      .vm.$emit('update:checked', true)
    await button(forPayload, zhCN.settings.siteRestore.exportBtn)!.trigger('click')
    await flushPromises()
    expect(mocks.exportCalls.at(-1)?.units).toEqual(['r1'])
  })

  it('R-028-14 残留：取消必需依赖单元 → 给「请一并取消 X」引导，勾选态不被改动', async () => {
    mocks.graph.edges = [
      { from: 'r1', to: 'r2', reason_code: 'G3:mirror', reason_text: '因镜像自动加入' },
    ]
    const wrapper = mountPanel()
    await flushPromises()
    await button(wrapper, zhCN.settings.siteRestore.unitsClear)!.trigger('click')
    await unitBoxes(wrapper).find((b) => b.text().includes('默认仓库'))!
      .vm.$emit('update:checked', true)
    await flushPromises()

    // 常态：脚注仍是「依赖说明」，没有引导
    expect(wrapper.find('[data-testid="dependency-guidance"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="dependency-hint"]').text())
      .toContain(zhCN.settings.siteRestore.unitsDependencyHint)

    // 点「自动加入」的 NAS-冷备（不可取消）：出现引导并点名「请一并取消 默认仓库」
    await unitBoxes(wrapper).find((b) => b.text().includes('NAS-冷备'))!
      .vm.$emit('update:checked', false)
    await flushPromises()
    const guidance = wrapper.find('[data-testid="dependency-guidance"]')
    expect(guidance.exists()).toBe(true)
    expect(guidance.text()).toContain('NAS-冷备')
    expect(guidance.text()).toContain('默认仓库')
    expect(guidance.text()).toContain(
      zhCN.settings.siteRestore.unitsDependencyGuidance
        .replaceAll('{name}', 'NAS-冷备')
        .replaceAll('{from}', '默认仓库'),
    )
    // 引导不新增节点：脚注只有一个（同节点换内容，下方内容不被顶走）
    expect(wrapper.findAll('[data-testid="dependency-hint"]')).toHaveLength(1)
    // 反向断言：被点的那一项仍是勾选态（没被真的取消）
    expect(unitBoxes(wrapper).find((b) => b.text().includes('NAS-冷备'))?.props('checked')).toBe(true)

    // 一并取消「默认仓库」→ 依赖消失，引导随之回到常态脚注
    await unitBoxes(wrapper).find((b) => b.text().includes('默认仓库'))!
      .vm.$emit('update:checked', false)
    await flushPromises()
    expect(wrapper.find('[data-testid="dependency-guidance"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="dependency-hint"]').text())
      .toContain(zhCN.settings.siteRestore.unitsDependencyHint)
  })

  it('真机路径：取消被闭包带回的单元 → 当次点击即给引导（不靠 hover）', async () => {
    // 自动加入项的勾选框是 disabled，用户点不到第二次；真机触发点只有「取消父项」这一下。
    // 这里反方向造边：冷备仓库 → 默认仓库，于是取消默认仓库会被闭包立刻带回。
    mocks.graph.edges = [
      { from: 'r2', to: 'r1', reason_code: 'G3:mirror', reason_text: '因镜像自动加入' },
    ]
    const wrapper = mountPanel()
    await flushPromises()
    await button(wrapper, zhCN.settings.siteRestore.unitsClear)!.trigger('click')
    await unitBoxes(wrapper).find((b) => b.text().includes('NAS-冷备'))!
      .vm.$emit('update:checked', true)
    await flushPromises()
    expect(wrapper.find('[data-testid="dependency-guidance"]').exists()).toBe(false)

    await unitBoxes(wrapper).find((b) => b.text().includes('默认仓库'))!
      .vm.$emit('update:checked', false)
    await flushPromises()

    const guidance = wrapper.find('[data-testid="dependency-guidance"]')
    expect(guidance.exists()).toBe(true)
    expect(guidance.text()).toContain('默认仓库')
    expect(guidance.text()).toContain('NAS-冷备')
    expect(guidance.text()).toContain(
      zhCN.settings.siteRestore.unitsDependencyGuidance
        .replaceAll('{name}', '默认仓库')
        .replaceAll('{from}', 'NAS-冷备'),
    )
    // 取消没生效：勾选态被闭包带回来了
    expect(unitBoxes(wrapper).find((b) => b.text().includes('默认仓库'))?.props('checked')).toBe(true)
    // 只取消父项 → 两者都不再需要，引导消失
    await unitBoxes(wrapper).find((b) => b.text().includes('NAS-冷备'))!
      .vm.$emit('update:checked', false)
    await flushPromises()
    expect(wrapper.find('[data-testid="dependency-guidance"]').exists()).toBe(false)
  })
})


describe('PanelExport（S1-6 布局零位移）', () => {
  /** 单元列表所在卡片 body 的直接子节点数：勾选前后必须不变（不许插入/移除块）。 */
  function bodyChildren(wrapper: ReturnType<typeof mountPanel>): number {
    return wrapper.find('[data-testid="unit-list"]').element.parentElement!.children.length
  }

  it('状态位常驻在标题排：勾选/清空只换内容，不增删 body 节点、不改变下方元素位置', async () => {
    const wrapper = mountPanel()
    await flushPromises()
    const status = () => wrapper.findAll('[data-testid="units-status"]')
    expect(status()).toHaveLength(1)
    // 状态位必须紧跟「选择要纳入包内的单元」标题文案（不是固定在最右侧的工具条末端）
    expect(status()[0].element.previousElementSibling)
      .toBe(wrapper.find('[data-testid="units-title"]').element)
    expect(status()[0].element.parentElement)
      .toBe(wrapper.find('[data-testid="units-title"]').element.parentElement)

    const bodyBefore = bodyChildren(wrapper)
    const upload = wrapper.find('input[type="password"]').element.parentElement!
    const uploadTopBefore = upload.getBoundingClientRect().top

    // ① 取消一个单元：状态位仍在、body 子节点数不变、上传区位置不变
    await unitBoxes(wrapper).find((b) => b.text().includes('默认仓库'))!
      .vm.$emit('update:checked', false)
    await flushPromises()
    expect(status()).toHaveLength(1)
    expect(bodyChildren(wrapper)).toBe(bodyBefore)
    expect(upload.getBoundingClientRect().top).toBe(uploadTopBefore)

    // ② 清空全部：状态位切到「未选」文案（内容变、结构不变）
    await button(wrapper, zhCN.settings.siteRestore.unitsClear)!.trigger('click')
    await flushPromises()
    expect(status()).toHaveLength(1)
    expect(status()[0].text()).toContain(zhCN.settings.siteRestore.unitsNoneSelected)
    expect(bodyChildren(wrapper)).toBe(bodyBefore)
    expect(upload.getBoundingClientRect().top).toBe(uploadTopBefore)

    // ③ 全选恢复：同上
    await button(wrapper, zhCN.settings.siteRestore.allUnits)!.trigger('click')
    await flushPromises()
    expect(status()).toHaveLength(1)
    expect(bodyChildren(wrapper)).toBe(bodyBefore)
    expect(upload.getBoundingClientRect().top).toBe(uploadTopBefore)
  })

  it('自动加入 / 取消后单元卡片结构不变（脚注占位槽常驻）', async () => {
    mocks.graph.edges = [
      { from: 'r1', to: 'r2', reason_code: 'G3:mirror', reason_text: '因镜像自动加入' },
      { from: 'r1', to: 'global', reason_code: 'G5:default_global', reason_text: '因全局自动加入' },
    ]
    const wrapper = mountPanel()
    await flushPromises()
    const slots = () => wrapper.findAll('.site-restore__unit-reason-slot')
    const cardsBefore = wrapper.findAll('[data-testid="export-unit"]').length
    expect(slots()).toHaveLength(cardsBefore) // 每个单元都有且只有一个常驻占位槽

    await button(wrapper, zhCN.settings.siteRestore.unitsClear)!.trigger('click')
    await unitBoxes(wrapper).find((b) => b.text().includes('默认仓库'))!
      .vm.$emit('update:checked', true)
    await flushPromises()

    // 自动加入出现：卡片数不变、占位槽数不变（只是槽内多了文案）
    expect(wrapper.findAll('[data-testid="export-unit"]')).toHaveLength(cardsBefore)
    expect(slots()).toHaveLength(cardsBefore)
    expect(wrapper.findAll('[data-testid="unit-auto-included"]')).toHaveLength(2)
    // 「自动加入 N」计数与状态位同排（不是列表上方另插一块）
    expect(
      wrapper.find('[data-testid="units-auto-count"]').element.closest('[data-testid="units-status"]'),
    ).not.toBeNull()
  })

  it('加载失败的错误态落在状态位内，不把下方内容顶走', async () => {
    const ok = mountPanel()
    await flushPromises()
    const okChildren = bodyChildren(ok)
    ok.unmount()

    vi.mocked(loadExportUnits).mockRejectedValueOnce(new Error('load failed'))
    const wrapper = mountPanel()
    await flushPromises()

    const status = wrapper.find('[data-testid="units-status"]')
    expect(status.exists()).toBe(true)
    // 错误文案在状态位内部（不是列表上方另插一块 alert）
    expect(status.find('[data-testid="units-error"]').exists()).toBe(true)
    // body 直接子节点数与成功态一致 → 下方内容不被顶走
    expect(bodyChildren(wrapper)).toBe(okChildren)
  })
})

describe('PanelExport（打磨 #1/#2/#3）', () => {
  it('#1 强度条随口令分级；两次不一致时禁用导出并给文案', async () => {
    const wrapper = mountPanel()
    await flushPromises()
    expect(wrapper.find('[data-testid="password-strength"]').exists()).toBe(false)

    await wrapper.findAll('input[type="password"]')[0].setValue('short')
    await flushPromises()
    expect(wrapper.find('[data-testid="password-strength"]').text())
      .toContain(zhCN.settings.siteRestore.passwordStrength.tooShort)

    await wrapper.findAll('input[type="password"]')[0].setValue('LongEnough-Pass-1')
    await wrapper.findAll('input[type="password"]')[1].setValue('LongEnough-Pass-2')
    await flushPromises()
    expect(wrapper.find('[data-testid="password-mismatch"]').text())
      .toContain(zhCN.settings.siteRestore.exportPasswordMismatch)
    // 不一致 = 不可导出（不是「提示但放行」）
    expect(button(wrapper, zhCN.settings.siteRestore.exportBtn)!.attributes('disabled')).toBeDefined()

    await wrapper.findAll('input[type="password"]')[1].setValue('LongEnough-Pass-1')
    await flushPromises()
    expect(wrapper.find('[data-testid="password-mismatch"]').exists()).toBe(false)
    expect(button(wrapper, zhCN.settings.siteRestore.exportBtn)!.attributes('disabled')).toBeUndefined()
  })

  it('#2 备份后在回执里回显服务端文件名与指纹，并显示下载按钮（不再 Blob 即时下载）', async () => {
    const createObjectURL = vi.fn(() => 'blob:x')
    vi.stubGlobal('URL', Object.assign(URL, { createObjectURL, revokeObjectURL: vi.fn() }))
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})

    const wrapper = mountPanel()
    await flushPromises()
    await fillPassword(wrapper)
    await button(wrapper, zhCN.settings.siteRestore.exportBtn)!.trigger('click')
    await flushPromises()

    // 不再有前端 Blob 下载
    expect(createObjectURL).not.toHaveBeenCalled()
    expect(clickSpy).not.toHaveBeenCalled()
    // 回执来自服务端回执（文件名 + 12 位指纹）
    const short = 'abcdef123456'
    const receipt = wrapper.find('[data-testid="export-receipt"]')
    expect(receipt.exists()).toBe(true)
    expect(receipt.text()).toContain(short)
    expect(receipt.text()).toContain('restic-web-site-v3-abcdef123456.json')
    // 下载按钮出现在回执后，href 指向专用端点
    const dl = wrapper.find('[data-testid="download-btn"]')
    expect(dl.exists()).toBe(true)
    expect(dl.text()).toContain(zhCN.settings.siteRestore.downloadBtn)
    expect(dl.attributes('href')).toContain('/api/site-backup/exports/restic-web-site-v3-abcdef123456.json/download')
    expect(dl.attributes('download')).toBeDefined()
    clickSpy.mockRestore()
  })

  it('#4 刷新后从服务端回执恢复「下载」按钮（Q2-B）', async () => {
    mocks.lastBackup = { backup_filename: 'restic-web-site-v3-123456abcdef.json', manifest_short: '123456abcdef', units: 2, blocks: 4 }
    const wrapper = mountPanel()
    await flushPromises()
    const receipt = wrapper.find('[data-testid="export-receipt"]')
    expect(receipt.exists()).toBe(true)
    expect(receipt.text()).toContain('123456abcdef')
    const dl = wrapper.find('[data-testid="download-btn"]')
    expect(dl.exists()).toBe(true)
    expect(dl.attributes('href')).toContain('/api/site-backup/exports/restic-web-site-v3-123456abcdef.json/download')
  })
  it('布局：保存路径输入框与「复制」按钮同排、紧邻其右侧', () => {
    const wrapper = mountPanel()
    const copyEl = wrapper.find('[data-testid="password-copy"]').element
    const dirEl = wrapper.find('[data-testid="backup-dir-input"]').element
    const copyRow = copyEl.closest('.site-restore__row')
    expect(copyRow).not.toBeNull()
    expect(dirEl.closest('.site-restore__row')).toBe(copyRow)
    // 复制按钮之后紧接着就是路径标签（DOM 顺序：复制 → 路径 label → 输入框 → 保存）
    expect(copyEl.compareDocumentPosition(dirEl) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  })

  it('布局：「下载」按钮与「再输一次包口令」同排、在「备份」按钮下方', async () => {
    mocks.lastBackup = { backup_filename: 'restic-web-site-v3-123456abcdef.json', manifest_short: '123456abcdef', units: 2, blocks: 4 }
    const wrapper = mountPanel()
    await flushPromises()
    const confirmEl = wrapper.find('[data-testid="pack-password-confirm"]').element
    const dlEl = wrapper.find('[data-testid="download-btn"]').element
    const confirmRow = confirmEl.closest('.site-restore__row')
    expect(confirmRow).not.toBeNull()
    expect(dlEl.closest('.site-restore__row')).toBe(confirmRow)
    // 确认口令行在「备份」按钮所在行之后（下方）
    const backupEl = wrapper.find('[data-testid="backup-btn"]').element
    expect(backupEl.closest('.site-restore__row')!.compareDocumentPosition(confirmRow!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  })

  it('#3 上传区显示所选文件名与大小，上传中给不确定进度条', async () => {
    let release: (() => void) | null = null
    const pending = new Promise<void>((resolve) => { release = resolve })
    const { uploadSitePack } = await import('@/api/siteRestore')
    vi.mocked(uploadSitePack).mockImplementationOnce(async () => {
      await pending
      return {
        pack_id: 'p1', sha256: 'sha', size_bytes: 100, ttl_seconds: 1800,
        expires_at: '2026-11-11T00:30:00Z', created_at: '2026-11-11T00:00:00Z',
      }
    })

    const wrapper = mountPanel()
    await flushPromises()
    await pickFile(wrapper, JSON.stringify({
      format: 'restic-web-site-backup', version: 3, manifest: { units: [] }, blocks: [],
    }))
    const picked = wrapper.find('[data-testid="picked-file"]')
    expect(picked.text()).toContain('site.json')
    expect(picked.text()).toContain('B') // formatBytes 输出带单位

    await button(wrapper, zhCN.settings.siteRestore.uploadBtn)!.trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="upload-progress"]').exists()).toBe(true)
    release!()
    await flushPromises()
    expect(wrapper.find('[data-testid="upload-progress"]').exists()).toBe(false)
    // 暂存提示归位：TTL / 清除按钮都在上传区内（staged 由父组件回传，故单独挂载）
    const stagedWrap = mountPanel(stagedPack())
    await flushPromises()
    expect(stagedWrap.find('[data-testid="upload-area"] [data-testid="pack-summary"]').exists())
      .toBe(true)
  })
})
