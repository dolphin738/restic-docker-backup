/**
 * 设置页「全站备份 / 恢复」卡片行为回归（方案 §10.1 W5 验收：危险操作二次确认 + §5.5 提示进 UI）。
 *
 * 存在理由：本卡是 replace（整机替换）/ partial（部分恢复）双语义入口，三条纪律只能靠真挂载守住——
 *   ① 预检有阻碍项时导入入口必须禁用（否则用户点了才发现 422）；
 *   ② 导入必须经 ConfirmGate 关键词门，且 acknowledge 逐字等于包外层 created_at；
 *   ③ 旧「配置迁移」包要被点名拒绝（D6 不做兼容），不能当作坏 JSON 一笔带过。
 *
 * 隔离点：只 mock @/api/siteBackup（数据层），不 mock http——本卡的契约由
 * api/__tests__/siteBackup.spec.ts 单独看守，这里只测页面接线。
 */

import { flushPromises, mount } from '@vue/test-utils'
import { NCheckbox, NConfigProvider, NMessageProvider } from 'naive-ui'
import { createPinia, setActivePinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'
import { h } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import SectionSiteBackup from '@/pages/settings/sections/SectionSiteBackup.vue'
import ConfirmGate from '@/components/ConfirmGate.vue'
import { i18n } from '@/i18n'
import zhCN from '@/i18n/locales/zh-CN'
import enUS from '@/i18n/locales/en-US'
import { useUiStore } from '@/stores/ui'
import { lightThemeOverrides } from '@/theme/tokens'

const mocks = vi.hoisted(() => ({
  inspectReport: null as Record<string, unknown> | null,
  exportCalls: [] as Array<Record<string, unknown>>,
  inspectCalls: [] as Array<Record<string, unknown>>,
  importCalls: [] as Array<Record<string, unknown>>,
  importError: null as unknown,
}))

vi.mock('@/api/siteBackup', async () => {
  const actual = await vi.importActual<typeof import('@/api/siteBackup')>('@/api/siteBackup')
  return {
    ...actual,
    exportSiteBackup: vi.fn(async (body: Record<string, unknown>) => {
      mocks.exportCalls.push(body)
      return {
      format: 'restic-web-site-backup',
      version: 2,
      created_at: '2026-11-04T02:11:07Z',
      partial: false,
      sections: ['repos', 'tasks', 'config', 'passfiles', 'rclone', 'admin'],
      encryption: {},
      payload: '',
      }
    }),
    inspectSiteBackup: vi.fn(async (body: Record<string, unknown>) => {
      mocks.inspectCalls.push(body)
      return mocks.inspectReport
    }),
    importSiteBackup: vi.fn(async (body: Record<string, unknown>) => {
      mocks.importCalls.push(body)
      if (mocks.importError) {
        throw mocks.importError
      }
      return {
        applied: { repos: 2, tasks: 3, config: 10, forms: 1, passfiles: 2, rclone_conf: 1, rclone_pass: 0 },
        normalized_env_keys: [],
        warnings: [],
        rollback_dir: '20261104T021107Z-ab12cd',
        logged_out: true,
      }
    }),
  }
})

function report(blockers: string[] = [], targetOverrides: Record<string, unknown> = {}) {
  return {
    pack: {
      format: 'restic-web-site-backup',
      version: 2,
      partial: false,
      sections: ['repos', 'tasks', 'config', 'passfiles', 'rclone', 'admin'],
      created_at: '2026-11-04T02:11:07Z',
      schema_version: 10,
      app_version: '1.0.0',
      deploy_mode: 'docker',
      repos: 2,
      tasks: 3,
      config_keys: 10,
      passfiles: 2,
      rclone_conf_included: true,
      rclone_conf_encrypted: false,
      rclone_forms: 1,
      rclone_pass_included: false,
      warnings: [],
    },
    target: {
      repos: 1,
      repos_configured: 0,
      tasks: 0,
      config_keys: 2,
      jobs: 7,
      active_jobs: [],
      restic_available: true,
      passfile_writable: true,
      rclone_conf_writable: true,
      rclone_conf_encrypted: false,
      rollback_keep_count: 3,
      ...targetOverrides,
    },
    blockers,
  }
}

/** 选文件用的包原文：带完整明文头（`created_at` 必须非空——它是 `acknowledge` 的比对基准）。 */
function packJson(): string {
  return JSON.stringify({
    format: 'restic-web-site-backup',
    version: 2,
    created_at: '2026-11-04T02:11:07Z',
    partial: false,
    sections: ['repos', 'tasks', 'config', 'passfiles', 'rclone', 'admin'],
    encryption: { algo: 'PBKDF2-HMAC-SHA256', iterations: 600000 },
    payload: 'ZmFrZQ==',
  })
}

/** W3：半包原文（Q7 / Q16 / Q26 的 UI 回归用）。 */
function partialPackJson(): string {
  return JSON.stringify({
    format: 'restic-web-site-backup',
    version: 2,
    created_at: '2026-11-04T02:11:07Z',
    partial: true,
    sections: ['admin'],
    encryption: { algo: 'PBKDF2-HMAC-SHA256', iterations: 600000 },
    payload: 'ZmFrZQ==',
  })
}

function mountCard() {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/login', name: 'login', component: { template: '<div />' } }],
  })
  // pinia 单独持有并设为 active：抑制位断言要读**同一个** store 实例
  const pinia = createPinia()
  setActivePinia(pinia)
  return {
    router,
    ui: useUiStore(),
    wrapper: mount(NConfigProvider, {
      props: { themeOverrides: lightThemeOverrides },
      slots: {
        default: () => h(NMessageProvider, null, { default: () => h(SectionSiteBackup) }),
      },
      global: { plugins: [i18n, pinia, router] },
    }),
  }
}

/** 选文件：happy-dom 下 input.files 不可写，直接经 change 事件注入 File。 */
async function pickFile(wrapper: ReturnType<typeof mountCard>['wrapper'], text: string): Promise<void> {
  const input = wrapper.find('input[type="file"]')
  const file = new File([text], 'site.json', { type: 'application/json' })
  Object.defineProperty(input.element, 'files', { value: [file], configurable: true })
  await input.trigger('change')
  await flushPromises()
  await flushPromises()
}

async function fillPasswordAndInspect(
  wrapper: ReturnType<typeof mountCard>['wrapper'],
  password = 'the-export-password',
): Promise<void> {
  // 卡上有两个口令框（导出 / 导入）：按占位符取**导入**那个，否则填的是导出口令，
  // 预检按钮仍禁用（importPassword.length < 1）→ 后续断言全落空。
  const passwordInput = wrapper
    .findAll('input')
    .find((i) => i.attributes('placeholder') === zhCN.settings.siteBackup.importPassword)
  await passwordInput!.setValue(password)
  const inspectBtn = wrapper.findAll('button').find((b) => b.text() === zhCN.settings.siteBackup.inspectBtn)
  await inspectBtn!.trigger('click')
  await flushPromises()
}

beforeEach(() => {
  i18n.global.locale.value = 'zh-CN'
  localStorage.clear()
  mocks.inspectReport = report()
  mocks.exportCalls = []
  mocks.inspectCalls = []
  mocks.importCalls = []
  mocks.importError = null
})

describe('全站备份 / 恢复卡：§5.5 威胁提示与操作纪律', () => {
  it('挂载无异常，且两类提示（包+口令同时到手 / 分开保管）都在界面上', async () => {
    const { wrapper } = mountCard()
    await flushPromises()

    const html = wrapper.html()
    // §5.5 威胁模型：必须明写「包 + 口令同时到手」的后果
    expect(html).toContain(zhCN.settings.siteBackup.securityNote)
    // 操作纪律：包与口令分开保管
    expect(html).toContain(zhCN.settings.siteBackup.securityDiscipline)
    expect(html).toContain(zhCN.settings.siteBackup.includeRcloneHint)
    // §5.5 v1.5 追加（Q2）：conf 加密只护宿主磁盘、不护包，必须常驻显示
    expect(html).toContain(zhCN.settings.siteBackup.securityConfNote)
    wrapper.unmount()
  })

  it('英文态不含中文标点：分隔符与项目符号全部走 locale 键', async () => {
    i18n.global.locale.value = 'en-US'
    const { wrapper } = mountCard()
    await flushPromises()
    expect(wrapper.html()).toContain(enUS.settings.siteBackup.securityConfNote)
    expect(wrapper.html()).not.toContain(zhCN.settings.siteBackup.bullet)
    expect(enUS.settings.siteBackup.listSeparator).not.toContain('、')
    wrapper.unmount()
  })
})

describe('全站备份 / 恢复卡：预检 → 导入三段式', () => {
  it('预检无阻碍：展示包摘要与目标现状，且「执行整机替换」可点', async () => {
    const { wrapper } = mountCard()
    await flushPromises()

    await pickFile(wrapper, packJson())
    await fillPasswordAndInspect(wrapper)

    expect(mocks.inspectCalls).toHaveLength(1)
    // 目标现状必须显示将被清空的 jobs 行数（§4.4 副作用明示）
    expect(wrapper.text()).toContain('7')
    expect(wrapper.text()).toContain(zhCN.settings.siteBackup.importReady)

    const importBtn = wrapper
      .findAll('button')
      .find((b) => b.text() === zhCN.settings.siteBackup.importBtn)
    expect(importBtn).toBeTruthy()
    expect(importBtn!.attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })

  it('预检有阻碍项：逐条展示且导入入口禁用（不得让用户点到 422）', async () => {
    mocks.inspectReport = report(['仓库密码文件目录不可写（挂载只读或无权限）'])
    const { wrapper } = mountCard()
    await flushPromises()

    await pickFile(wrapper, packJson())
    await fillPasswordAndInspect(wrapper)

    expect(wrapper.text()).toContain('仓库密码文件目录不可写（挂载只读或无权限）')
    expect(wrapper.text()).toContain(zhCN.settings.siteBackup.blockers)
    const importBtn = wrapper
      .findAll('button')
      .find((b) => b.text() === zhCN.settings.siteBackup.importBtn)
    expect(importBtn!.attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })

  it('旧「配置迁移」包：点名拒绝，不发预检请求（D6 不做兼容）', async () => {
    const { wrapper } = mountCard()
    await flushPromises()

    await pickFile(wrapper, JSON.stringify({ format: 'restic-web-config-export' }))
    await flushPromises()

    expect(mocks.inspectCalls).toHaveLength(0)
    expect(wrapper.text()).not.toContain('site.json')
    wrapper.unmount()
  })
})

describe('全站备份 / 恢复卡：危险操作二次确认（ConfirmGate）', () => {
  it('点「执行整机替换」只开门，不发请求；确认后请求带 mode=replace 与逐字 acknowledge', async () => {
    const { wrapper } = mountCard()
    await flushPromises()

    await pickFile(wrapper, packJson())
    await fillPasswordAndInspect(wrapper)

    const importBtn = wrapper
      .findAll('button')
      .find((b) => b.text() === zhCN.settings.siteBackup.importBtn)
    await importBtn!.trigger('click')
    await flushPromises()

    // 只开门：请求尚未发出（ConfirmentGate 是人工确认的第一道）
    expect(mocks.importCalls).toHaveLength(0)
    const gate = wrapper.findComponent(ConfirmGate)
    expect(gate.exists()).toBe(true)
    expect(gate.props('keyword')).toBe('REPLACE')

    gate.vm.$emit('confirm')
    await flushPromises()
    await flushPromises()

    expect(mocks.importCalls).toHaveLength(1)
    const body = mocks.importCalls[0]!
    expect(body['mode']).toBe('replace')
    // §4.2 / §4.7：逐字等于**包外层** created_at
    expect(body['acknowledge']).toBe('2026-11-04T02:11:07Z')
    wrapper.unmount()
  })

  it('导入成功：展示各段计数与回滚点，并给「前往登录」（sessions 已被清空）', async () => {
    const { wrapper } = mountCard()
    await flushPromises()

    await pickFile(wrapper, packJson())
    await fillPasswordAndInspect(wrapper)
    const importBtn = wrapper
      .findAll('button')
      .find((b) => b.text() === zhCN.settings.siteBackup.importBtn)
    await importBtn!.trigger('click')
    await flushPromises()
    wrapper.findComponent(ConfirmGate).vm.$emit('confirm')
    await flushPromises()
    await flushPromises()

    expect(wrapper.text()).toContain(zhCN.settings.siteBackup.doneTitle)
    expect(wrapper.text()).toContain('20261104T021107Z-ab12cd')
    expect(wrapper.text()).toContain(zhCN.settings.siteBackup.relogin)
    const relogin = wrapper
      .findAll('button')
      .find((b) => b.text() === zhCN.settings.siteBackup.reloginBtn)
    expect(relogin).toBeTruthy()
    wrapper.unmount()
  })
})

/**
 * 真机验收缺陷的回归护栏（Playwright 稳定复现 3 次）：导入成功后服务端清空 sessions，
 * 顶栏两个 15s 轮询拿到的 401 会在约 7.7s 后触发 clearMe + 跳 /login，把刚渲染的
 * 导入报告（含回滚点目录名——误导入后唯一回退依据）冲掉。
 *
 * 修法两层：① 导入成功即置 ui.suppressAuthRedirect（http 层 401 只清态不跳转）；
 * ② 用户显式点「前往登录」时先清标志再跳，或组件卸载时兜底清。
 */
describe('全站备份 / 恢复卡：导入后的鉴权跳转抑制（报告不被 401 冲掉）', () => {
  /** 走到「导入成功」这一态（复用前面用例的完整交互路径）。 */
  async function reachImported(mounted: ReturnType<typeof mountCard>) {
    await pickFile(mounted.wrapper, packJson())
    await fillPasswordAndInspect(mounted.wrapper)
    const importBtn = mounted.wrapper
      .findAll('button')
      .find((b) => b.text() === zhCN.settings.siteBackup.importBtn)
    await importBtn!.trigger('click')
    await flushPromises()
    mounted.wrapper.findComponent(ConfirmGate).vm.$emit('confirm')
    await flushPromises()
    await flushPromises()
  }

  it('导入成功且 logged_out：抑制位被置起（顶栏轮询的 401 此后不再跳转）', async () => {
    const mounted = mountCard()
    await flushPromises()
    expect(mounted.ui.suppressAuthRedirect).toBe(false)

    await reachImported(mounted)

    expect(mounted.ui.suppressAuthRedirect).toBe(true)
    // 会话态已清（界面不得继续显示「已登录」）——与抑制位成对
    expect(mounted.ui.me).toBeNull()
    mounted.wrapper.unmount()
  })

  it('点「前往登录」：抑制位已清再跳转（离开本页后 401 恢复自动跳转）', async () => {
    const mounted = mountCard()
    await flushPromises()
    await reachImported(mounted)
    expect(mounted.ui.suppressAuthRedirect).toBe(true)

    const relogin = mounted.wrapper
      .findAll('button')
      .find((b) => b.text() === zhCN.settings.siteBackup.reloginBtn)
    await relogin!.trigger('click')
    await flushPromises()

    expect(mounted.ui.suppressAuthRedirect).toBe(false)
    expect(mounted.router.currentRoute.value.name).toBe('login')
    mounted.wrapper.unmount()
  })

  it('不点按钮直接离开（组件卸载）：抑制位兜底清除，不污染其他页面', async () => {
    const mounted = mountCard()
    await flushPromises()
    await reachImported(mounted)
    expect(mounted.ui.suppressAuthRedirect).toBe(true)

    mounted.wrapper.unmount()

    expect(mounted.ui.suppressAuthRedirect).toBe(false)
  })
})


/**
 * W3 回归：3 组开关（Q18 / Q10″）、段清单与 partial 警告（Q7 / Q26）、
 * mode 由包标签派生（Q16）、空包拦截。
 */
describe('全站备份 / 恢复卡：W3 段选择', () => {
  /** Naive UI 的 NCheckbox 不渲染原生 input，也吃不下 setValue：
   *  直接发 update:checked 事件（等价于 v-model:checked 的回写）。 */
  async function toggleGroup(wrapper: ReturnType<typeof mountCard>['wrapper'], index: number): Promise<void> {
    const boxes = wrapper.findAllComponents(NCheckbox)
    await boxes[index]!.vm.$emit('update:checked', false)
    await flushPromises()
  }

  /** 导出按钮（按文案取；新文案随 partial 包变，导出区固定用 exportBtn）。 */
  async function clickExport(wrapper: ReturnType<typeof mountCard>['wrapper']): Promise<void> {
    const pw = wrapper
      .findAll('input')
      .find((i) => i.attributes('placeholder') === zhCN.settings.siteBackup.exportPassword)
    await pw!.setValue('the-export-password')
    const btn = wrapper
      .findAll('button')
      .find((b) => b.text() === zhCN.settings.siteBackup.exportBtn)
    await btn!.trigger('click')
    await flushPromises()
  }

  it('默认全选：导出请求带 6 段（完整包），sections 顺序按后端 SITE_SECTIONS', async () => {
    const { wrapper } = mountCard()
    await flushPromises()
    await clickExport(wrapper)

    expect(mocks.exportCalls).toHaveLength(1)
    expect(mocks.exportCalls[0]!['sections']).toEqual([
      'repos', 'tasks', 'config', 'passfiles', 'rclone', 'admin',
    ])
    wrapper.unmount()
  })

  it('取消「数据四件套」→ 四段整体消失（联动，不带残段）', async () => {
    const { wrapper } = mountCard()
    await flushPromises()
    // 第 1 个 checkbox = 数据四件套（导出区共 3 组）
    await toggleGroup(wrapper, 0)
    await clickExport(wrapper)

    expect(mocks.exportCalls[0]!['sections']).toEqual(['rclone', 'admin'])
    wrapper.unmount()
  })

  it('三组全取消 → 导出按钮禁用（空包前端先拦，后端 422 兜底）', async () => {
    const { wrapper } = mountCard()
    await flushPromises()
    for (const index of [0, 1, 2]) {
      await toggleGroup(wrapper, index)
    }

    expect(wrapper.text()).toContain(zhCN.settings.siteBackup.emptySections)
    const btn = wrapper
      .findAll('button')
      .find((b) => b.text() === zhCN.settings.siteBackup.exportBtn)
    expect(btn!.attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })

  it('导出区展示 3 组开关与只读分组说明（Q18 / Q22）', async () => {
    const { wrapper } = mountCard()
    await flushPromises()
    const html = wrapper.html()
    expect(html).toContain(zhCN.settings.siteBackup.groups.dataBundle)
    expect(html).toContain(zhCN.settings.siteBackup.groups.rclone)
    expect(html).toContain(zhCN.settings.siteBackup.groups.admin)
    expect(html).toContain(zhCN.settings.siteBackup.sectionGroupHint)
    wrapper.unmount()
  })

  it('半包预检：展示段清单 + partial 警告，导入按钮与门标题改为「部分恢复」', async () => {
    const { wrapper } = mountCard()
    await flushPromises()
    await pickFile(wrapper, partialPackJson())
    await fillPasswordAndInspect(wrapper)

    expect(wrapper.text()).toContain(zhCN.settings.siteBackup.partialWarning)
    expect(wrapper.text()).toContain(zhCN.settings.siteBackup.sectionsSummaryTitle)
    expect(wrapper.text()).toContain(zhCN.settings.siteBackup.sectionNames.admin)
    // 段清单只回显段名，不带具体 key 名（Q22 / S3）
    expect(wrapper.text()).not.toContain('cred.')

    const importBtn = wrapper
      .findAll('button')
      .find((b) => b.text() === zhCN.settings.siteBackup.importBtnPartial)
    expect(importBtn).toBeTruthy()
    await importBtn!.trigger('click')
    await flushPromises()
    expect(wrapper.findComponent(ConfirmGate).props('title')).toBe(
      zhCN.settings.siteBackup.gateTitlePartial,
    )
    wrapper.unmount()
  })

  it('半包导入发 mode=partial；acknowledge 仍逐字等于包外层 created_at（Q16 / Q26）', async () => {
    const { wrapper } = mountCard()
    await flushPromises()
    await pickFile(wrapper, partialPackJson())
    await fillPasswordAndInspect(wrapper)
    const importBtn = wrapper
      .findAll('button')
      .find((b) => b.text() === zhCN.settings.siteBackup.importBtnPartial)
    await importBtn!.trigger('click')
    await flushPromises()
    wrapper.findComponent(ConfirmGate).vm.$emit('confirm')
    await flushPromises()
    await flushPromises()

    expect(mocks.importCalls).toHaveLength(1)
    expect(mocks.importCalls[0]!['mode']).toBe('partial')
    expect(mocks.importCalls[0]!['acknowledge']).toBe('2026-11-04T02:11:07Z')
    wrapper.unmount()
  })

  it('全量包仍走 replace（Q3：既有行为不动），且不显示 partial 警告', async () => {
    const { wrapper } = mountCard()
    await flushPromises()
    await pickFile(wrapper, packJson())
    await fillPasswordAndInspect(wrapper)

    expect(wrapper.text()).not.toContain(zhCN.settings.siteBackup.partialWarning)
    const importBtn = wrapper
      .findAll('button')
      .find((b) => b.text() === zhCN.settings.siteBackup.importBtn)
    expect(importBtn).toBeTruthy()
    await importBtn!.trigger('click')
    await flushPromises()
    wrapper.findComponent(ConfirmGate).vm.$emit('confirm')
    await flushPromises()
    await flushPromises()
    expect(mocks.importCalls[0]!['mode']).toBe('replace')
    wrapper.unmount()
  })
})
