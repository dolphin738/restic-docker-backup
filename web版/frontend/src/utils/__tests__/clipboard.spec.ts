/**
 * 全站剪贴板实现（`utils/clipboard.ts`）单测——复制密码 bug 的核心回归网。
 *
 * 覆盖三条真实浏览器路径：① Clipboard API 成功；② 非安全上下文（http://LAN-IP）
 * 下 navigator.clipboard 为 undefined，降级 execCommand；③ 两条路径都失败时返回
 * false 由调用方给出可见提示。附带 S3 断言：临时 textarea 用完即移除，明文不残留 DOM。
 */
import { afterEach, describe, expect, it, vi } from 'vitest'

import { copyText, copyWithNotify } from '@/utils/clipboard'

const SECRET = 'Random!Boot#Pass2026'

/** 每个用例登记的全局属性恢复函数（navigator.clipboard / document.execCommand）。 */
const restorers: Array<() => void> = []

afterEach(() => {
  while (restorers.length > 0) {
    restorers.pop()!()
  }
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

/** 用 defineProperty 而非替换整个 navigator：VTU/happy-dom 依赖真实 navigator 的其他属性。 */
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

/** 删除 execCommand，模拟不支持该 API 的旧浏览器 / 受限环境。 */
function removeExecCommand(): void {
  const original = Object.getOwnPropertyDescriptor(document, 'execCommand')
  Reflect.deleteProperty(document, 'execCommand')
  restorers.push(() => {
    if (original) {
      Object.defineProperty(document, 'execCommand', original)
    }
  })
}

describe('copyText', () => {
  it('Clipboard API 可用时直接写入，不走 execCommand', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    stubClipboard({ writeText })
    const execCommand = vi.fn(() => true)
    stubExecCommand(execCommand)

    await expect(copyText(SECRET)).resolves.toBe(true)
    expect(writeText).toHaveBeenCalledWith(SECRET)
    expect(execCommand).not.toHaveBeenCalled()
  })

  it('navigator.clipboard 不存在（非安全上下文）时降级 execCommand', async () => {
    stubClipboard(undefined)
    let copiedValue = ''
    const execCommand = vi.fn((commandId: string) => {
      copiedValue = document.body.querySelector('textarea')?.value ?? ''
      return commandId === 'copy'
    })
    stubExecCommand(execCommand)

    await expect(copyText(SECRET)).resolves.toBe(true)
    expect(execCommand).toHaveBeenCalledWith('copy')
    expect(copiedValue).toBe(SECRET)
    // S3：临时节点必须移除，明文不得残留 DOM
    expect(document.body.querySelector('textarea')).toBeNull()
  })

  it('Clipboard API 存在但被拒绝时仍降级 execCommand', async () => {
    const writeText = vi.fn().mockRejectedValue(new Error('denied'))
    stubClipboard({ writeText })
    const execCommand = vi.fn(() => true)
    stubExecCommand(execCommand)

    await expect(copyText(SECRET)).resolves.toBe(true)
    expect(writeText).toHaveBeenCalledWith(SECRET)
    expect(execCommand).toHaveBeenCalledWith('copy')
  })

  it('两条路径都失败时返回 false 且不抛异常', async () => {
    stubClipboard({ writeText: vi.fn().mockRejectedValue(new Error('denied')) })
    stubExecCommand(() => false)

    await expect(copyText(SECRET)).resolves.toBe(false)
  })

  it('空文本直接判失败，不触碰任何剪贴板 API', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    stubClipboard({ writeText })
    const execCommand = vi.fn(() => true)
    stubExecCommand(execCommand)

    await expect(copyText('')).resolves.toBe(false)
    expect(writeText).not.toHaveBeenCalled()
    expect(execCommand).not.toHaveBeenCalled()
  })

  it('clipboard 不可用且 document.execCommand 不存在时返回 false 不抛', async () => {
    stubClipboard(undefined)
    removeExecCommand()

    await expect(copyText(SECRET)).resolves.toBe(false)
  })

  it('execCommand 抛异常时收敛为 false，临时 textarea 仍被移除', async () => {
    stubClipboard(undefined)
    stubExecCommand(() => {
      throw new Error('execCommand blocked by permission policy')
    })

    await expect(copyText(SECRET)).resolves.toBe(false)
    expect(document.body.querySelector('textarea')).toBeNull()
  })

  it('无 document 环境（SSR）时返回 false 不抛', async () => {
    stubClipboard(undefined)
    vi.stubGlobal('document', undefined)

    await expect(copyText(SECRET)).resolves.toBe(false)
  })

  it('复制后恢复原焦点，且不残留临时 textarea', async () => {
    stubClipboard(undefined)
    stubExecCommand(() => true)
    const anchor = document.createElement('button')
    document.body.appendChild(anchor)
    anchor.focus()
    expect(document.activeElement).toBe(anchor)

    await expect(copyText(SECRET)).resolves.toBe(true)

    expect(document.activeElement).toBe(anchor)
    expect(document.body.querySelector('textarea')).toBeNull()
    anchor.remove()
  })
})

describe('copyWithNotify', () => {
  it('成功时展示 copied 文案', async () => {
    stubClipboard({ writeText: vi.fn().mockResolvedValue(undefined) })
    stubExecCommand(() => false)
    const message = { success: vi.fn(), warning: vi.fn() }

    await copyWithNotify(SECRET, message, '已复制', '复制失败')

    expect(message.success).toHaveBeenCalledWith('已复制')
    expect(message.warning).not.toHaveBeenCalled()
  })

  it('彻底失败时展示 copyFailed 文案（提示不含明文）', async () => {
    stubClipboard(undefined)
    stubExecCommand(() => false)
    const message = { success: vi.fn(), warning: vi.fn() }

    await copyWithNotify(SECRET, message, '已复制', '复制失败，请手动选中复制')

    expect(message.warning).toHaveBeenCalledWith('复制失败，请手动选中复制')
    for (const call of [...message.success.mock.calls, ...message.warning.mock.calls]) {
      for (const arg of call) {
        expect(String(arg)).not.toContain(SECRET)
      }
    }
  })

  it('空文本判失败，不误弹成功提示', async () => {
    stubClipboard({ writeText: vi.fn().mockResolvedValue(undefined) })
    stubExecCommand(() => true)
    const message = { success: vi.fn(), warning: vi.fn() }

    await copyWithNotify('', message, '已复制', '复制失败')

    expect(message.success).not.toHaveBeenCalled()
    expect(message.warning).toHaveBeenCalledWith('复制失败')
  })
})
