/**
 * SSE 帧解析纯函数护栏（E10 Q2）：两个订阅层共用的 JSON 对象守卫。
 *
 * useJobStream（任务日志流）与 useSiteRunStream（全站恢复流）各自写了一份
 * JSON.parse + try/catch；site 侧还多一层 object-guard。收敛到本纯函数，
 * 两处行为等价（非对象/数组/非法 JSON 一律 null），不触碰各自的断链策略。
 */
import { describe, expect, it } from 'vitest'

import { parseSseFrameData } from '@/utils/sseFrame'

describe('parseSseFrameData', () => {
  it('合法对象 JSON → 原对象', () => {
    expect(parseSseFrameData('{"status":"ok","progress":42}')).toEqual({ status: 'ok', progress: 42 })
  })

  it('非字符串 / 非法 JSON → null', () => {
    expect(parseSseFrameData(undefined)).toBeNull()
    expect(parseSseFrameData(42 as unknown as string)).toBeNull()
    expect(parseSseFrameData('not json')).toBeNull()
    expect(parseSseFrameData('')).toBeNull()
  })

  it('数组 / 字面量原语 → null（object-guard，两消费方都只吃对象）', () => {
    expect(parseSseFrameData('[1,2,3]')).toBeNull()
    expect(parseSseFrameData('null')).toBeNull()
    expect(parseSseFrameData('"string"')).toBeNull()
    expect(parseSseFrameData('123')).toBeNull()
    expect(parseSseFrameData('true')).toBeNull()
  })
})
