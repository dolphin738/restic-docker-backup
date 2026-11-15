/** 审计展示层共用格式化（E26）。
 *
 * 单一事实来源：审计页与归档页「操作日志」抽屉都要把 audit_logs 行渲染成人能读的
 * 样子，两处各写一份必然漂移（键名译文缺一处就会一处中文一处英文）。故收口到这里。
 *
 * 两条纪律（与审计页原实现一致，勿"优化"掉）：
 *   1. **缺键一律回落原文**——宁可显示英文动作名/键名，也不显示空标签或 `[object]`；
 *   2. **detail 可能不是 JSON**（契约不保证）→ 解析失败原样透传，不抛、不吞。
 *
 * `t` / `te` 由调用方注入（不直接 import i18n 单例）：便于单测，也避免 utils 层
 * 反向依赖 i18n 实例。
 *
 * P1-11：第五件——**结果 → 语义态映射**（`auditResultKind`）。
 *
 * 分层例外（**仅此一处，勿当惯例复制**）：本文件属 utils 层，不得反向依赖 components；
 * 这里允许的唯一例外是一条 `import type { StatusTagKind }`——语义态枚举由
 * `components/StatusTag.vue` 定义并导出，在 utils 里重抄一份三态联合就是第六个漂移面。
 * type-only 编译后完全擦除，不引入运行时依赖、不破坏纯函数可测性。
 * 该边界由可执行断言守着（`utils/__tests__/audit.spec.ts` 的「分层守卫」：指向
 * components 的 import 恰一条且必须是 `import type`，改成值导入即红）。
 * 形式上可参考 `components/task/scanScopeTree.ts`（它也 import 组件类型），
 * 但那是 components→components，**层次不同，不能据此类推**。
 */

import type { AuditResult } from '@/api/types'
import type { StatusTagKind } from '@/components/StatusTag.vue'

/**
 * 把 detail（JSON 文本原文）解析成对象。
 *
 * @returns 解析成功且是「非数组对象」时返回它；否则 null（调用方回落原文展示）。
 */
export function parseAuditDetail(detail: string): Record<string, unknown> | null {
  try {
    const parsed = JSON.parse(detail) as unknown
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)
      : null
  } catch {
    return null
  }
}

/** 动作名 → 本地化文案（键 `audit.action.<action>`）；未收录回落原文。 */
export function auditActionLabel(action: string, t: (k: string) => string, te: (k: string) => boolean): string {
  const key = `audit.action.${action}`
  return te(key) ? t(key) : action
}

/** detail 键名 → 本地化文案（键 `audit.detailKey.<key>`）；未收录回落原键名。 */
export function auditDetailKeyLabel(
  key: string,
  t: (k: string) => string,
  te: (k: string) => boolean,
): string {
  const i18nKey = `audit.detailKey.${key}`
  return te(i18nKey) ? t(i18nKey) : key
}

/**
 * 审计结果 → `StatusTag` 语义态。
 *
 * 口径（两处调用点原本三档 `case`/`return` 臂逐字相同，只有函数签名不同；勿各自"优化"）：
 * ok=绿 / denied=橙 / failed=红。
 * switch 不写 default、返回类型标注死 `StatusTagKind`：后端给 `AuditResult` 加第四档时
 * 类型检查会报 TS2366（缺返回值）——**收敛前是两处各报一次，现在只有这一处**，
 * 补档位不必再想「另一个页面改了吗」。
 */
export function auditResultKind(result: AuditResult): StatusTagKind {
  switch (result) {
    case 'ok':
      return 'success'
    case 'denied':
      return 'warning'
    case 'failed':
      return 'error'
  }
}

/** detail 值 → 可读文本：布尔走 是/否、耗时补单位、数组顿号连接、对象回落 JSON。 */
export function auditDetailValue(key: string, value: unknown, t: (k: string) => string): string {
  if (value === null || value === undefined) {
    return '—'
  }
  if (typeof value === 'boolean') {
    return value ? t('audit.value.yes') : t('audit.value.no')
  }
  if (key === 'latency_ms' && typeof value === 'number') {
    return `${value} ms`
  }
  if (Array.isArray(value)) {
    return value.length ? value.map((item) => String(item)).join('、') : '—'
  }
  if (typeof value === 'object') {
    return JSON.stringify(value)
  }
  return String(value)
}
