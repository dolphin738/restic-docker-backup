/**
 * 测试助手：按点路径检查 i18n 语言包里的键是否存在。
 *
 * 首个使用者是 `utils/__tests__/repoCredentials.spec.ts`（仓库类型标签键），
 * 第二个使用者是 `__tests__/enum-single-source.spec.ts`（任务枚举词条）——
 * 按规范 §3.2 ③/④「新增前 grep 既有实现、第二次使用才抽公共实现」收口到此。
 *
 * 语言包是嵌套对象，键名里含点（`jobs.type.prune`）时不能直接 `node['a.b']`，
 * 故按 `.` 逐段下钻；中途遇到非对象即视为缺键。
 */

export function hasDottedKey(node: unknown, dotted: string): boolean {
  let cur: unknown = node
  for (const seg of dotted.split('.')) {
    if (cur === null || typeof cur !== 'object') return false
    cur = (cur as Record<string, unknown>)[seg]
  }
  return cur !== undefined
}
