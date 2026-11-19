/**
 * 首启引导页「复制密码」按钮回归（bug：点击后无反应）。
 *
 * 根因场景复现：首启常常部署在 http://<NAS-IP>:<port>（非安全上下文），
 * navigator.clipboard 为 undefined；旧实现直接调用其 writeText 并空 catch，
 * TypeError 被吞掉且没有任何 toast，用户以为按钮没绑定事件。
 *
 * 本规格三 Case 对齐需求：clipboard 成功 / clipboard 不可用走 execCommand /
 * 两条路都失败给出错误提示。按钮按 `wrapper.element.querySelectorAll` 定位
 * （VTU mount 不带 attachTo 时组件在脱离文档的 div 里，不能全局搜 document）。
 */
import { flushPromises, type VueWrapper } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import BootstrapPage from '@/pages/bootstrap/index.vue'
import { i18n } from '@/i18n'
import { mountPageWithProviders } from '@/test-utils/mount'
import { useUiStore } from '@/stores/ui'

const mocks = vi.hoisted(() => ({
  password: 'Random!Boot#Pass2026',
}))

vi.mock('@/api/auth', () => ({
  fetchBootstrapPassword: vi.fn(async () => ({ password: mocks.password })),
  changePassword: vi.fn(async () => ({ ok: true })),
  fetchMe: vi.fn(async () => ({ username: 'admin' })),
  login: vi.fn(async () => ({ ok: true })),
}))

const restorers: Array<() => void> = []
let wrapper: VueWrapper | null = null

afterEach(() => {
  wrapper?.unmount()
  wrapper = null
  while (restorers.length > 0) {
    restorers.pop()!()
  }
  vi.restoreAllMocks()
})

beforeEach(() => {
  i18n.global.locale.value = 'zh-CN'
})

function stubClipboard(value: { writeText: (text: string) => Promise<void> } | undefined): void {
  const original = Object.getOwnPropertyDescriptor(navigator, 'clipboard')
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value })
  restorers.push(() => {
    if (original) {
      Object.defineProperty(navigator, 'clipboard', original)
    } else {
      Reflect.deleteProperty(navigator, 'clipboard')
    }
  })
}

function stubExecCommand(fn: (commandId: string) => boolean): void {
  const original = Object.getOwnPropertyDescriptor(document, 'execCommand')
  Object.defineProperty(document, 'execCommand', { configurable: true, writable: true, value: fn })
  restorers.push(() => {
    if (original) {
      Object.defineProperty(document, 'execCommand', original)
    } else {
      Reflect.deleteProperty(document, 'execCommand')
    }
  })
}

/** 挂载首启页并等一次性密码加载完成，返回 wrapper 与 ui store（用于断言 notify）。 */
async function mountBootstrap(): Promise<{
  w: VueWrapper
  notify: ReturnType<typeof vi.fn>
}> {
  const mounted = mountPageWithProviders({ component: BootstrapPage })
  wrapper = mounted.wrapper
  await flushPromises()
  const notify = vi.spyOn(useUiStore(mounted.pinia), 'notify')
  return { w: mounted.wrapper, notify }
}

function copyButton(w: VueWrapper): HTMLButtonElement {
  const root = w.element as HTMLElement
  const button = Array.from(root.querySelectorAll('button')).find((el) =>
    el.textContent?.includes('复制密码'),
  )
  if (!button) {
    throw new Error('未找到「复制密码」按钮')
  }
  return button as HTMLButtonElement
}

describe('bootstrap 首启引导 / 复制密码', () => {
  it('Clipboard API 可用：点击复制一次性密码并提示成功', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    stubClipboard({ writeText })
    const execCommand = vi.fn(() => true)
    stubExecCommand(execCommand)
    const { w, notify } = await mountBootstrap()

    copyButton(w).click()
    await flushPromises()

    expect(writeText).toHaveBeenCalledWith(mocks.password)
    expect(execCommand).not.toHaveBeenCalled()
    expect(notify).toHaveBeenCalledWith('success', '已复制到剪贴板')
  })

  it('非安全上下文 clipboard 不可用：降级 execCommand 仍可复制', async () => {
    stubClipboard(undefined)
    let copiedValue = ''
    const execCommand = vi.fn((commandId: string) => {
      copiedValue = document.body.querySelector('textarea')?.value ?? ''
      return commandId === 'copy'
    })
    stubExecCommand(execCommand)
    const { w, notify } = await mountBootstrap()

    copyButton(w).click()
    await flushPromises()

    expect(execCommand).toHaveBeenCalledWith('copy')
    expect(copiedValue).toBe(mocks.password)
    expect(notify).toHaveBeenCalledWith('success', '已复制到剪贴板')
    expect(document.body.querySelector('textarea')).toBeNull()
  })

  it('clipboard 存在但 writeText 被拒绝：仍降级 execCommand 并提示成功', async () => {
    const writeText = vi.fn().mockRejectedValue(new Error('denied'))
    stubClipboard({ writeText })
    let copiedValue = ''
    const execCommand = vi.fn((commandId: string) => {
      copiedValue = document.body.querySelector('textarea')?.value ?? ''
      return commandId === 'copy'
    })
    stubExecCommand(execCommand)
    const { w, notify } = await mountBootstrap()

    copyButton(w).click()
    await flushPromises()

    expect(writeText).toHaveBeenCalledWith(mocks.password)
    expect(execCommand).toHaveBeenCalledWith('copy')
    expect(copiedValue).toBe(mocks.password)
    expect(notify).toHaveBeenCalledWith('success', '已复制到剪贴板')
    expect(document.body.querySelector('textarea')).toBeNull()
  })

  it('两条复制路径都失败：给出可见错误提示，且不把明文写进日志', async () => {
    stubClipboard({ writeText: vi.fn().mockRejectedValue(new Error('denied')) })
    stubExecCommand(() => false)
    const log = vi.spyOn(console, 'log').mockImplementation(() => {})
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    const error = vi.spyOn(console, 'error').mockImplementation(() => {})
    const { w, notify } = await mountBootstrap()

    copyButton(w).click()
    await flushPromises()

    expect(notify).toHaveBeenCalledWith('error', '复制失败，请手动选中复制')
    // S3：双失败路径同样不得残留含明文的临时 textarea
    expect(document.body.querySelector('textarea')).toBeNull()
    for (const spy of [log, warn, error]) {
      for (const call of spy.mock.calls) {
        for (const arg of call) {
          expect(String(arg)).not.toContain(mocks.password)
        }
      }
    }
  })
})
