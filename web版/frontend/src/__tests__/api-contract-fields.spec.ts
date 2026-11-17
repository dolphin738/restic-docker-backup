/**
 * API 类型字段集合护栏（E5，Q1-Q4：先立护栏、不批量改）。
 *
 * 背景：types.ts 有 113 个手写 interface，其中 92 个与 openapi.json 生成的 schema 同名。
 * 字段名集合此前靠人工同步，历史已两次漏字段（任务筛选漏 repair/recover/prune），
 * 只有运行时暴露。本护栏把「前端漏/多一个字段」变成 CI 红：
 * - 同名 interface 的字段名集合 == openapi 该 schema 的 properties 键集合；
 * - schema 中不存在的 21 个类型是前端聚合/展示模型（Page/TaskCard/PolicyOut 等），
 *   客观无法派生，列入白名单；新增 interface 若不进白名单又没有同名 schema 即红；
 * - 不校验 optionality / 类型文本（当前有意容忍的现状，全量派生属独立批次）。
 *
 * 与 enum-single-source.spec.ts 的分工：那里守 2 个枚举的值集，这里守接口字段名集合。
 */

import { describe, expect, it } from 'vitest'
import { readFileSync } from 'node:fs'

import openapiJson from '@/api/openapi.json'

const typesSource = readFileSync('src/api/types.ts', 'utf-8')
const openapi = openapiJson as unknown as {
  components: { schemas: Record<string, { properties?: Record<string, unknown> }> }
}

/** 前端聚合/展示模型：后端 schema 中无同名类型，客观无法派生。
 *  新增前端专属 interface 必须显式登记此处，防止无人知晓的新裂缝。 */
const FRONTEND_ONLY = new Set([
  'ErrorBody', 'Page', 'JobProgressPayload', 'JobLogPayload', 'JobDonePayload',
  'RcloneConfigItem', 'RcloneConfDisableRequest', 'RcloneConfUnlockRequest',
  'PolicyOut', 'PolicyUpsertRequest', 'TaskCard', 'BackupTask',
  'NtpProbe', 'SystemTimeResponse', 'TimeSyncResponse', 'SystemRuntimeResponse',
  'CheckErrorItem', 'ReportBucket', 'BackupSuccessReport',
  'SitePackExportReport', 'MaintenanceItem',
])

function ifaceNames(): string[] {
  return [...typesSource.matchAll(/export interface (\w+)/g)].map((m) => m[1])
}

/** 解析 interface 字段名集合；extends 的父接口字段一并计入（AuditPageResponse extends Page、CheckDetailResponse extends JobOut）。 */
function ifaceFieldSet(name: string, seen = new Set<string>()): Set<string> {
  expect(seen.has(name), `interface 继承成环: ${name}`).toBe(false)
  seen.add(name)
  const match = new RegExp(`export interface ${name}(?:<[^>]+>)?(?: extends ([^{\n]+))? \\{([\\s\\S]*?)\n\\}`).exec(typesSource)
  expect(match, `types.ts 里找不到 interface ${name}`).not.toBeNull()
  const fields = new Set<string>()
  const base = match![1]
  if (base) {
    const parentName = base.trim().replace(/<.*$/, '').trim()
    for (const f of ifaceFieldSet(parentName, seen)) fields.add(f)
  }
  for (const line of match![2].split('\n')) {
    const l = line.trim()
    if (!l || l.startsWith('/**') || l.startsWith('*') || l.startsWith('//')) continue
    const fm = /^(\w+)(\??):/.exec(l)
    if (fm) fields.add(fm[1])
  }
  return fields
}

describe('API 接口字段名集合单一来源（E5）', () => {
  it('types.ts 的每个 interface 要么有同名 schema，要么在前端专属白名单里', () => {
    const schemas = openapi.components.schemas
    for (const name of ifaceNames()) {
      if (schemas[name]) continue
      expect(FRONTEND_ONLY.has(name), `${name} 既无同名 schema 也未登记白名单`).toBe(true)
    }
  })

  it('92 个同名 interface 的字段名集合与 openapi schema 一致（漏字段即红）', () => {
    const schemas = openapi.components.schemas
    let checked = 0
    for (const name of ifaceNames()) {
      const schema = schemas[name]
      if (!schema) continue
      checked++
      const schemaFields = new Set(Object.keys(schema.properties ?? {}))
      if (schemaFields.size === 0) continue
      expect([...ifaceFieldSet(name)].sort(), `${name} 字段名集合与 openapi 不一致`).toEqual(
        [...schemaFields].sort(),
      )
    }
    expect(checked, '同名 interface 数量漂移，检查护栏是否仍覆盖').toBeGreaterThanOrEqual(90)
  })

  it('白名单中的前端专属类型确实不在 schema 里（防白名单陈旧）', () => {
    for (const name of FRONTEND_ONLY) {
      expect(openapi.components.schemas[name], `白名单项 ${name} 已有同名 schema，应移除白名单`).toBeUndefined()
    }
  })
})
