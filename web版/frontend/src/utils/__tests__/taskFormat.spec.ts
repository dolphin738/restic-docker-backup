/**
 * taskFormat 纯函数护栏（E8）：状态语义色 / 时长 / 时长兜底 / 时间口径。
 *
 * 重点锁定 E8 新增的 formatDurationOr：null/负数/无效 → 调用方注入的占位，
 * 有效值 → 与 formatDurationMs 同一紧凑串；卡片与表格两处不再各自包一份兜底。
 */

import { describe, expect, it } from 'vitest'
import { readFileSync } from 'node:fs'

import { formatDurationMs, formatDurationOr, statusKind } from '@/utils/taskFormat'

describe('statusKind', () => {
  it('running/pending=info，success=success，failed=error，interrupted=warning，其余 default', () => {
    expect(statusKind('running')).toBe('info')
    expect(statusKind('pending')).toBe('info')
    expect(statusKind('success')).toBe('success')
    expect(statusKind('failed')).toBe('error')
    expect(statusKind('interrupted')).toBe('warning')
    expect(statusKind('cancelled')).toBe('default')
  })
})

describe('formatDurationMs', () => {
  it('负数返回空串（纯格式化，占位交给调用方）', () => {
    expect(formatDurationMs(-1)).toBe('')
  })

  it('毫秒 → M:SS / H:MM:SS', () => {
    expect(formatDurationMs(0)).toBe('0:00')
    expect(formatDurationMs(93_000)).toBe('1:33')
    expect(formatDurationMs(3_723_000)).toBe('1:02:03')
  })
})

describe('formatDurationOr（E8 空值兜底单一实现）', () => {
  it('null / 负数 → 占位', () => {
    expect(formatDurationOr(null, '—')).toBe('—')
    expect(formatDurationOr(-5, '—')).toBe('—')
    expect(formatDurationOr(null, 'N/A')).toBe('N/A')
  })

  it('有效值 → 与 formatDurationMs 同串，不受占位影响', () => {
    expect(formatDurationOr(93_000, '—')).toBe('1:33')
    expect(formatDurationOr(0, '—')).toBe('0:00')
  })
})

describe('五语义态类型单一来源（E7）', () => {
  it('StatusTag 的 StatusTagKind 是 StatusKind 的 re-export，不再手写同值联合', () => {
    const src = readFileSync('src/components/StatusTag.vue', 'utf-8')
    expect(src).toContain("from '@/utils/taskFormat'")
    expect(src).toMatch(/export type StatusTagKind = StatusKind\b/)
    // 不能再出现手写的五字面量联合（防第三份漂移）
    expect(src).not.toMatch(/export type StatusTagKind = ['"](?:success|error|warning|default|info)['"]\s*\|/)
  })
})
