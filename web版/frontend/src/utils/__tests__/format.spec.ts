/** 速率格式化护栏：bytes/s → 自适应单位的 B/s · KiB/s · MiB/s · GiB/s。
 * 单一实现点复用 formatBytes（规范 §3.2），避免在组件里另起单位换算。 */
import { describe, expect, it } from 'vitest'

import { formatBytes, formatRate } from '@/utils/format'

describe('formatRate 速率自适应单位', () => {
  it('低速用 B/s，不提前跳到 KiB', () => {
    expect(formatRate(512)).toBe('512 B/s')
    expect(formatRate(0)).toBe('0 B/s')
  })

  it('按 1024 进制切到 KiB/MiB/GiB', () => {
    expect(formatRate(1536)).toBe('1.5 KiB/s')
    expect(formatRate(5 * 1024 * 1024)).toBe('5.0 MiB/s')
    expect(formatRate(2 * 1024 * 1024 * 1024)).toBe('2.0 GiB/s')
  })

  it('始终等于 formatBytes 的结果后追加 /s', () => {
    for (const value of [0, 512, 1536, 5 * 1024 * 1024, 2 * 1024 * 1024 * 1024]) {
      expect(formatRate(value)).toBe(`${formatBytes(value)}/s`)
    }
  })
})
