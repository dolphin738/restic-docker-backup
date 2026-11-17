/**
 * 任务枚举单一来源护栏（审查报告 P1 #12）。
 *
 * 背景：`JobStatus` / `JobType` 在后端有两份（`schemas/enums.py` 的 StrEnum 进 wire 契约、
 * `constants.py` 的 tuple 做白名单），前端 `api/types.ts` 又手写了第三份；
 * 而 `api/schema.d.ts`（由 `openapi.json` 生成）里其实已经有这两个枚举，却零消费者。
 * 手写第三份已经两次出事：任务历史页筛选下拉先漏 `repair`/`recover`（G2），
 * 后漏 `prune`（R-016 独立回收），两次都是「用户可提交的任务在筛选里选不到」。
 *
 * 本用例把链路钉成四段，任何一段漂移即红：
 * 1. `schema.d.ts` 的枚举联合 == `openapi.json` 的 enum（防生成物陈旧）；
 *    覆盖 JobStatus / JobType / RepoType（后者 A2/E5 Q5 起进契约）。
 * 2. `types.ts` 从 `components['schemas']` 派生，不再手写联合；
 * 3. 任务历史页的 `JOB_TYPES`/`JOB_STATUSES` 覆盖后端枚举全集（防第三次漏项）；
 * 4. 后端每个枚举成员在 zh-CN / en-US 都有 `jobs.type.*` / `jobs.status.*` 词条。
 */

import { describe, expect, it } from 'vitest'
import { readFileSync } from 'node:fs'

import { hasDottedKey } from './helpers/dottedKey'
import openapiJson from '@/api/openapi.json'
import enUS from '@/i18n/locales/en-US'
import zhCN from '@/i18n/locales/zh-CN'

type OpenApiSchema = { enum?: string[] }
const openapi = openapiJson as unknown as {
  components: { schemas: Record<string, OpenApiSchema> }
}

function read(relative: string): string {
  return readFileSync(relative, 'utf-8')
}

/** 从 `schema.d.ts` 里取出某个枚举的联合成员（`JobType: "a" | "b";`）。 */
function generatedUnion(name: string): string[] {
  const source = read('src/api/schema.d.ts')
  const match = new RegExp(`\\s${name}: ((?:"[a-z0-9_]+"\\s*\\|\\s*)*"[a-z0-9_]+");`).exec(source)
  expect(match, `schema.d.ts 里找不到 ${name} 枚举`).not.toBeNull()
  return match![1].split('|').map((part) => part.trim().replace(/"/g, ''))
}

/** 从任务历史页源码里取出一个手写数组的字面量成员。
 *  正则不锚定「单行 / 无尾逗号 / 具体类型名」——`as const`、换行重排都不该让守卫误红，
 *  它守的是**成员集合**，不是写法。 */
function pageArray(name: string): string[] {
  const source = read('src/pages/jobs/index.vue')
  const match = new RegExp(`const ${name}: [^=\\n]+= \\[([\\s\\S]*?)\\]`).exec(source)
  expect(match, `jobs/index.vue 里找不到 ${name} 数组`).not.toBeNull()
  return match![1]
    .split(',')
    .map((part) => part.trim().replace(/'/g, ''))
    .filter((part) => part.length > 0)
}

describe('任务枚举单一来源', () => {
  it('schema.d.ts 的枚举与 openapi.json 一致（生成物不得陈旧）', () => {
    // RepoType：A2/E5 Q5 起进契约（后端 enums.py::RepoType 为唯一真源），一并纳入防生成物陈旧。
    for (const name of ['JobStatus', 'JobType', 'RepoType']) {
      const fromJson = openapi.components.schemas[name].enum
      expect(fromJson, `openapi.json 里没有 ${name} 枚举`).toBeDefined()
      expect([...generatedUnion(name)].sort(), `schema.d.ts 的 ${name} 与 openapi.json 不一致`).toEqual(
        [...fromJson!].sort(),
      )
    }
  })

  it('types.ts 从生成物的 components.schemas 派生，不再手写联合', () => {
    const source = read('src/api/types.ts')
    for (const name of ['JobStatus', 'JobType', 'RepoType']) {
      expect(source, `types.ts 仍在手写 ${name} 联合`).not.toMatch(
        new RegExp(`export type ${name} = '`),
      )
      expect(source, `types.ts 未从生成物派生 ${name}`).toContain(
        `export type ${name} = components['schemas']['${name}']`,
      )
    }
  })

  it('任务历史页筛选数组覆盖后端枚举全集', () => {
    expect(pageArray('JOB_TYPES').sort(), 'JOB_TYPES 与后端 JobType 不一致').toEqual(
      [...openapi.components.schemas.JobType.enum!].sort(),
    )
    expect(pageArray('JOB_STATUSES').sort(), 'JOB_STATUSES 与后端 JobStatus 不一致').toEqual(
      [...openapi.components.schemas.JobStatus.enum!].sort(),
    )
  })

  it('SSE 终态子集声明为 JobStatus，且恰好是四个终态', () => {
    const source = read('src/composables/useJobStream.ts')
    // 正则不锚定单行也不要求具体写法：换行重排、改 `as const` 都不会误红（审查 Spec 轴指出过这点）。
    const match = /const TERMINAL_STATUSES: readonly JobStatus\[\] = \[([\s\S]*?)\]/.exec(source)
    expect(match, 'useJobStream.ts 里找不到「const TERMINAL_STATUSES: readonly JobStatus[] = [...]」').not.toBeNull()
    const declared = match![1]
      .split(',')
      .map((part) => part.trim().replace(/'/g, ''))
      .filter((part) => part.length > 0)
      .sort()
    // 期望集合**写死**：终态子集是前端语义（后端 TERMINAL_JOB_STATUSES 不在 wire 契约里，派生不出来）。
    // 只断言「成员合法 + 长度 < 全集」拦不住「漏掉 cancelled」——那样 SSE 永远收不到取消终态，
    // 而 5 条用例仍全绿（审查 Spec 轴 (a)1）。
    expect(declared, '终态子集必须恰好是 success/failed/interrupted/cancelled').toEqual([
      'cancelled',
      'failed',
      'interrupted',
      'success',
    ])
    const allStatuses = openapi.components.schemas.JobStatus.enum!
    for (const value of declared) {
      expect(allStatuses, `终态 ${value} 不在后端 JobStatus 枚举内`).toContain(value)
    }
  })

  it('后端每个任务枚举成员都有中英文词条', () => {
    for (const value of openapi.components.schemas.JobType.enum!) {
      expect(hasDottedKey(zhCN, `jobs.type.${value}`), `zh-CN 缺 jobs.type.${value}`).toBe(true)
      expect(hasDottedKey(enUS, `jobs.type.${value}`), `en-US 缺 jobs.type.${value}`).toBe(true)
    }
    for (const value of openapi.components.schemas.JobStatus.enum!) {
      expect(hasDottedKey(zhCN, `jobs.status.${value}`), `zh-CN 缺 jobs.status.${value}`).toBe(true)
      expect(hasDottedKey(enUS, `jobs.status.${value}`), `en-US 缺 jobs.status.${value}`).toBe(true)
    }
  })
})