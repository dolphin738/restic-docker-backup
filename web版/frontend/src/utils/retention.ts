/** 保留档位 count 档的每组去重上界（owner 2026-12-04 拍板口径）。
 * 只预测 daily/weekly/monthly/yearly 四档：它们都是 count 档，存在有限上界。
 * 一旦出现 keep_last / keep_within* / keep_tag / keep_hourly 任一不可预测档 → 返回 null（不预测）。
 * 去重扣减：最新快照必同时落日/周/月/年各一个时间桶，被多档重复计入只算一个，
 * 故上界 = 各非空档之和 - (非空档数 - 1)。按 group_by 每组独立计算，实际可能更少。 */
export interface RetentionTierInput {
  keep_last: number
  keep_hourly: number
  keep_daily: number
  keep_weekly: number
  keep_monthly: number
  keep_yearly: number
  keep_within: string
  keep_within_hourly: string
  keep_within_daily: string
  keep_within_weekly: string
  keep_within_monthly: string
  keep_within_yearly: string
  keep_tags_text: string
}

const COUNT_TIER_KEYS = ['keep_daily', 'keep_weekly', 'keep_monthly', 'keep_yearly'] as const
const WITHIN_KEYS = ['keep_within', 'keep_within_hourly', 'keep_within_daily', 'keep_within_weekly', 'keep_within_monthly', 'keep_within_yearly'] as const

function positive(value: number): number {
  return Number.isFinite(value) && value > 0 ? Math.floor(value) : 0
}

export function countTierUpperBound(value: RetentionTierInput): number | null {
  // 不可预测档任一启用 → 无有限上界，不预测
  if (positive(value.keep_last) > 0 || positive(value.keep_hourly) > 0) return null
  if (WITHIN_KEYS.some((key) => value[key].trim() !== '')) return null
  if (value.keep_tags_text.trim() !== '') return null

  const counts = COUNT_TIER_KEYS.map((key) => positive(value[key])).filter((n) => n > 0)
  if (counts.length === 0) return null
  const sum = counts.reduce((acc, n) => acc + n, 0)
  return sum - (counts.length - 1)
}
