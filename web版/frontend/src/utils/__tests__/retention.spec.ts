/** 保留档位 count 档去重上界护栏。
 * 口径（owner 2026-12-04 拍板）：只预测 daily/weekly/monthly/yearly 四档；
 * 出现 keep_last / keep_within* / keep_tag / keep_hourly 任一不可预测档 → 不预测（null）。
 * 去重上界 = 各档之和 - (非空档数 - 1)：最新快照必落日/周/月/年各一桶，重复计入只算一次。 */
import { describe, expect, it } from 'vitest'

import { countTierUpperBound, type RetentionTierInput } from '@/utils/retention'

function tiers(over: Partial<RetentionTierInput> = {}): RetentionTierInput {
  return {
    keep_last: 0,
    keep_hourly: 0,
    keep_daily: 0,
    keep_weekly: 0,
    keep_monthly: 0,
    keep_yearly: 0,
    keep_within: '',
    keep_within_hourly: '',
    keep_within_daily: '',
    keep_within_weekly: '',
    keep_within_monthly: '',
    keep_within_yearly: '',
    keep_tags_text: '',
    ...over,
  }
}

describe('countTierUpperBound 保留档位每组去重上界', () => {
  it('默认 7+4+6+1 → 去重上界 15', () => {
    expect(countTierUpperBound(tiers({ keep_daily: 7, keep_weekly: 4, keep_monthly: 6, keep_yearly: 1 }))).toBe(15)
  })

  it('单档不重复扣减：keep_daily=7 → 7', () => {
    expect(countTierUpperBound(tiers({ keep_daily: 7 }))).toBe(7)
  })

  it('多档重叠扣减：keep_daily=1,keep_weekly=1 → 1', () => {
    expect(countTierUpperBound(tiers({ keep_daily: 1, keep_weekly: 1 }))).toBe(1)
  })

  it('四档全空 → null（无可预测档位）', () => {
    expect(countTierUpperBound(tiers())).toBeNull()
  })

  it('填了 keep_last → 不预测', () => {
    expect(countTierUpperBound(tiers({ keep_daily: 7, keep_last: 3 }))).toBeNull()
  })

  it('填了 keep_hourly → 不预测（非授权四档）', () => {
    expect(countTierUpperBound(tiers({ keep_daily: 7, keep_hourly: 2 }))).toBeNull()
  })

  it('填了任一 keep_within* → 不预测', () => {
    for (const key of ['keep_within', 'keep_within_hourly', 'keep_within_daily', 'keep_within_weekly', 'keep_within_monthly', 'keep_within_yearly'] as const) {
      expect(countTierUpperBound(tiers({ keep_daily: 7, [key]: '30d' }))).toBeNull()
    }
  })

  it('填了 keep_tags_text → 不预测', () => {
    expect(countTierUpperBound(tiers({ keep_daily: 7, keep_tags_text: '重要' }))).toBeNull()
  })

  it('负数/非有限值按 0 处理', () => {
    expect(countTierUpperBound(tiers({ keep_daily: -1, keep_weekly: 4 }))).toBe(4)
  })
})
