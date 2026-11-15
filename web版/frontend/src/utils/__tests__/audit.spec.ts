/**
 * 审计结果 → StatusTag 语义态（P1-11）。
 *
 * 背景：同一套 `ok→success / denied→warning / failed→error` 映射曾在两处各写一份
 * （`pages/audit/index.vue` 的 `resultTagType`、`pages/archive/op-log-drawer.vue` 的
 * `resultKind` + `type ResultKind`），而 `utils/audit.ts` 的文件头明写「单一事实来源：
 * 审计页与归档页「操作日志」抽屉…两处各写一份必然漂移」，却只收口了四个格式化函数，
 * 漏了这一件。本规格锁三件事：
 *  - 映射本身：三档一一对应、互不相同；
 *  - 形态：两个消费方都改为 import，源码里不再各自定义映射函数/联合类型；
 *  - 分层：`utils/audit.ts` 对 `components/` 只许 `import type`（编译期擦除），
 *    出现值导入即红——那是 utils 反向依赖组件的开始。
 *
 * 「后端加第四档却没改这里」**不由本文件的用例守**：`auditResultKind` 的 switch
 * 不写 default 且返回类型标注死，靠 `vue-tsc` 报 TS2366 拦截（实测：加一档后
 * 报错位置恰在此处，且从收敛前的两处降为一处）。
 */
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { describe, expect, it } from 'vitest'

import type { AuditResult } from '@/api/types'
import type { StatusTagKind } from '@/components/StatusTag.vue'
import { auditResultKind } from '@/utils/audit'

const CONSUMERS = [
  'src/pages/audit/index.vue',
  'src/pages/archive/op-log-drawer.vue',
] as const

/** 读消费方源码（形态层违规是「写了什么」，读源码比 mount 更直接）。 */
function readConsumer(file: string): string {
  return readFileSync(join(process.cwd(), file), 'utf8')
}

describe('auditResultKind（审计结果 → 语义态）', () => {
  it('ok → success', () => {
    expect(auditResultKind('ok')).toBe('success')
  })

  it('denied → warning', () => {
    expect(auditResultKind('denied')).toBe('warning')
  })

  it('failed → error', () => {
    expect(auditResultKind('failed')).toBe('error')
  })

  it('返回值类型即 StatusTagKind（可直接喂给 <StatusTag :kind>）', () => {
    const kind: StatusTagKind = auditResultKind('ok')
    expect(kind).toBe('success')
  })

  // 注：真正拦住「后端加第四档却漏改」的是 vue-tsc 的 TS2366（switch 无 default +
  // 返回类型标注死），不是这条用例——这里硬写三档，加档时它仍会绿。它守的是
  // 「三档别被复制粘贴成同一个值」，改名以示区分。
  it('三档语义态互不相同且都非空（防复制粘贴退化）', () => {
    const all: AuditResult[] = ['ok', 'denied', 'failed']
    const kinds = all.map((r) => auditResultKind(r))
    // 若某档被复制粘贴成同一结果，审计页与归档页会一起失去区分度
    expect(new Set(kinds).size).toBe(all.length)
    for (const kind of kinds) {
      expect(kind).toBeTruthy()
    }
  })
})

describe('两个消费方共用同一实现（禁止再各写一份）', () => {
  it.each(CONSUMERS)('%s 从 @/utils/audit 导入 auditResultKind 并调用', (file) => {
    const src = readConsumer(file)
    // 必须是 import 语句（不是注释里提一句）——多行具名导入
    expect(src).toMatch(/import \{[^}]*\bauditResultKind\b[^}]*\} from '@\/utils\/audit'/s)
    expect(src, `${file} 应调用 auditResultKind(row.result)`).toContain('auditResultKind(row.result)')
  })

  it.each(CONSUMERS)('%s 不再本地定义映射函数/联合类型/三档 switch', (file) => {
    const src = readConsumer(file)
    // 两种历史形态：审计页的 resultTagType、抽屉的 resultKind + type ResultKind
    expect(src, `${file} 不应再有本地 resultTagType`).not.toContain('function resultTagType')
    expect(src, `${file} 不应再有本地 resultKind`).not.toContain('function resultKind')
    expect(src, `${file} 不应再有本地 type ResultKind`).not.toContain('type ResultKind')
    // 映射本体（三档 switch）不得在消费方复活
    expect(src, `${file} 不应再内联 case 'denied'`).not.toContain("case 'denied':")
  })
})

describe('分层守卫：utils 对组件只许 type-only 依赖', () => {
  it('utils/audit.ts 里指向 @/components 的 import 全是 import type', () => {
    const src = readConsumer('src/utils/audit.ts')
    // 取所有 import 语句（含多行），筛出指向 @/components 的
    const importStmts = src.match(/^import\s[\s\S]*?from\s+'[^']+'/gm) ?? []
    const fromComponents = importStmts.filter((s) => s.includes("from '@/components/"))
    expect(fromComponents.length, 'utils/audit.ts 应恰有一条 components 依赖').toBe(1)
    for (const stmt of fromComponents) {
      // 值导入会让 utils 在运行时依赖组件模块，破坏纯函数可测性
      expect(stmt, `${stmt} 必须是 import type`).toMatch(/^import\s+type\s/)
    }
  })
})
