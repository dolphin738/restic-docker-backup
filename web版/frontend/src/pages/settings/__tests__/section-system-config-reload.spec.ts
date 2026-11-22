/**
 * 系统域配置回显回归（与 site-restore-backup-dir.spec.ts 同构 Bug）。
 *
 * SectionSystem 与其余分区共享 ['config','settings-page']，设置页 v-if 挂载：
 * 重新登录 / 切回「系统」分区时数据已在 vue-query 缓存且挂载后不再变化，
 * 旧回填 watch 无 immediate → 界面停在默认 INFO/5000，而 systemDirty 拿默认值与
 * 缓存真值比对判为 dirty → 用户一点保存就把默认值写回，覆盖真实配置。
 *
 * 本 spec 用真实 useConfigPatch，只替身 query 与 transport：
 * ① 缓存预置 DEBUG/10000 → 挂载即回显且非 dirty；② 保存 → refetch → 回显新值；
 * ③ 非法 busy 回落 5000、log.level 大写归一化保持。
 */
import { flushPromises, mount } from '@vue/test-utils'
import { NConfigProvider, NInputNumber, NMessageProvider, NSelect } from 'naive-ui'
import { createPinia, setActivePinia } from 'pinia'
import { h } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { i18n } from '@/i18n'
import zhCN from '@/i18n/locales/zh-CN'
import type { ConfigItem, ConfigResponse } from '@/api/types'
import { lightThemeOverrides } from '@/theme/tokens'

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

import SectionSystem from '@/pages/settings/sections/SectionSystem.vue'
import { saveConfigPatch } from '@/api/settings'

function item(key: string, value: string): ConfigItem {
  return {
    key,
    value,
    has_value: value !== '',
    source: 'ui',
    sensitive: false,
    degraded: false,
    degraded_reason: null,
  }
}

function setConfig(pairs: Array<[string, string]>): void {
  harness.data.value = {
    items: pairs.map(([key, value]) => item(key, value)),
    passfile_status: 'configured',
  }
}

function mountSection() {
  const pinia = createPinia()
  setActivePinia(pinia)
  return mount(NConfigProvider, {
    props: { themeOverrides: lightThemeOverrides },
    slots: {
      default: () => h(NMessageProvider, null, {
        default: () => h(SectionSystem),
      }),
    },
    global: { plugins: [i18n, pinia] },
  })
}

function saveButton(wrapper: ReturnType<typeof mountSection>) {
  return wrapper.findAll('button').find((b) => b.text() === zhCN.common.save)
}

function displayed(wrapper: ReturnType<typeof mountSection>): [string, number | null] {
  return [
    wrapper.findComponent(NSelect).props('value') as string,
    wrapper.findComponent(NInputNumber).props('value') as number | null,
  ]
}

beforeEach(() => {
  i18n.global.locale.value = 'zh-CN'
  setConfig([])
  // clearMocks 只清调用记录；这里把上一用例的 once 实现也清掉，恢复默认空实现。
  harness.refetch.mockReset()
  harness.refetch.mockImplementation(async () => undefined)
})

describe('SectionSystem 配置回显（v-if 挂载 + 共享缓存回归）', () => {
  it('挂载前缓存已有真实值 → log.level / busy_timeout_ms 立即回显且保存按钮非 dirty', async () => {
    setConfig([['log.level', 'DEBUG'], ['db.busy_timeout_ms', '10000']])

    const wrapper = mountSection()
    await flushPromises()

    expect(displayed(wrapper)).toEqual(['DEBUG', 10000])
    expect(saveButton(wrapper)?.attributes('disabled')).toBeDefined()
  })

  it('保存 → 重新加载配置 → 回显新值且 dirty 复位（完整链路）', async () => {
    setConfig([['log.level', 'INFO'], ['db.busy_timeout_ms', '5000']])
    const wrapper = mountSection()
    await flushPromises()
    expect(displayed(wrapper)).toEqual(['INFO', 5000])

    wrapper.findComponent(NSelect).vm.$emit('update:value', 'WARNING')
    wrapper.findComponent(NInputNumber).vm.$emit('update:value', 8000)
    await flushPromises()
    expect(saveButton(wrapper)?.attributes('disabled')).toBeUndefined()

    harness.refetch.mockImplementationOnce(async () => {
      // refetch 拿到服务端最新 E06 值
      setConfig([['log.level', 'WARNING'], ['db.busy_timeout_ms', '8000']])
      return undefined
    })
    await saveButton(wrapper)!.trigger('click')
    await flushPromises()

    expect(saveConfigPatch).toHaveBeenCalledWith({
      'log.level': 'WARNING',
      'db.busy_timeout_ms': '8000',
    })
    expect(harness.refetch).toHaveBeenCalledTimes(1)
    expect(displayed(wrapper)).toEqual(['WARNING', 8000])
    expect(saveButton(wrapper)?.attributes('disabled')).toBeDefined()
  })

  it('边界：log.level 小写归一化大写，非法 busy 值回落 5000', async () => {
    setConfig([['log.level', 'debug'], ['db.busy_timeout_ms', 'not-a-number']])

    const wrapper = mountSection()
    await flushPromises()

    // 归一化后与缓存值的大写形态一致 → 不误判 dirty（旧实现挂载时连归一化都不执行）
    expect(wrapper.findComponent(NSelect).props('value')).toBe('DEBUG')
    expect(wrapper.findComponent(NInputNumber).props('value')).toBe(5000)
  })

  it('env 覆盖任一键 → 整区置灰且保存按钮禁用', async () => {
    setConfig([['log.level', 'DEBUG'], ['db.busy_timeout_ms', '10000']])
    harness.data.value.items[0]!.source = 'env'

    const wrapper = mountSection()
    await flushPromises()

    expect(wrapper.findComponent(NSelect).props('disabled')).toBe(true)
    expect(wrapper.findComponent(NInputNumber).props('disabled')).toBe(true)
    expect(saveButton(wrapper)?.attributes('disabled')).toBeDefined()
    expect(saveConfigPatch).not.toHaveBeenCalled()
  })
})
