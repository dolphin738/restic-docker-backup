/**
 * 真机回归（2026-11-20）：陈旧锁场景下「手动解锁」按钮必须可点。
 *
 * 后端 E30 探活走 `restic cat config`，该命令不取仓库锁 → stale lock 时仍回
 * `connected=true / locked=false`。旧实现把按钮禁用条件写成 `!locked`，结果
 * 真机上唯一能清锁的入口反而是灰的。unlock 幂等，三重确认门负责防误触。
 */

import { flushPromises, mount } from '@vue/test-utils'
import { QueryClient, VueQueryPlugin } from '@tanstack/vue-query'
import { NConfigProvider } from 'naive-ui'
import { defineComponent, h } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { i18n } from '@/i18n'
import RepoMaintenanceCard from '@/pages/repo/RepoMaintenanceCard.vue'

vi.mock('@/api/settings', () => ({
  getCacheUsage: vi.fn(async () => ({
    path: '/cache/restic',
    size_bytes: 0,
    items_count: 0,
    measured_at: '2026-11-20T00:00:00Z',
    truncated: false,
  })),
}))

function mountCard(repoStatus: { locked?: boolean; connected?: boolean } | null) {
  const Host = defineComponent({
    setup: () => () =>
      h(RepoMaintenanceCard, {
        repoStatus,
        passfileMissing: false,
        unlockJobId: '',
        repairJobId: '',
        recoverJobId: '',
        unlocking: false,
        repairing: false,
        recovering: false,
        cacheClearing: false,
      }),
  })
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return mount(NConfigProvider, {
    slots: { default: () => h(Host) },
    global: { plugins: [i18n, [VueQueryPlugin, { queryClient }]] },
  })
}

/** VTU 2.5 mount 挂脱离文档的 div —— 只能在 wrapper.element 里查。 */
function unlockButton(wrapper: ReturnType<typeof mountCard>): HTMLButtonElement | undefined {
  const root = wrapper.element as HTMLElement
  const buttons = Array.from(root.getElementsByTagName('button'))
  return buttons.find((el) => el.textContent?.includes('手动解锁')) as HTMLButtonElement | undefined
}

beforeEach(() => {
  i18n.global.locale.value = 'zh-CN'
})

describe('RepoMaintenanceCard · 手动解锁按钮', () => {
  it('cat config 探活成功但存在陈旧锁（locked=false）时仍可点', async () => {
    const wrapper = mountCard({ connected: true, locked: false })
    await flushPromises()

    const btn = unlockButton(wrapper)
    expect(btn).toBeDefined()
    expect(btn?.disabled).toBe(false)

    wrapper.unmount()
  })

  it('仓库不可达且未识别到锁时禁用', async () => {
    const wrapper = mountCard({ connected: false, locked: false })
    await flushPromises()

    expect(unlockButton(wrapper)?.disabled).toBe(true)
    wrapper.unmount()
  })

  it('识别到锁残留时始终可点（即使探活失败）', async () => {
    const wrapper = mountCard({ connected: false, locked: true })
    await flushPromises()

    expect(unlockButton(wrapper)?.disabled).toBe(false)
    wrapper.unmount()
  })
})
