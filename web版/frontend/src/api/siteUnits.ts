/**
 * 阶段一「可导出恢复单元」清单（批次 3 / 核查报告 §12.6 前端验收清单 #1）。
 *
 * 数据源全部是既有端点（不新增契约，契约重生零漂移）：
 * - GET /api/repos                     仓库单元（含 passfile_status 派生态）
 * - GET /api/config                   凭据组 / 全局配置项计数（敏感项只回 has_value，S3）
 * - GET /api/repos/{id}/backup-tasks  每仓任务总数（limit=1 只取 Page.total）
 *
 * 固定单元 global / admin 的显示名不在本层硬编码中文：返回空 name，由组件走 i18n
 * （规则：可见文本全走 t()）。导出请求传 **owner 口径**（repo_id / global / admin），
 * 与后端 export_site_pack(units=...) 一致；None = 全选，显式数组 = 勾选集合。
 */
import { request } from './http'
import { listRepos } from './repo'
import { getConfig } from './config'
import type { Page, TaskCard } from './types'

export const SITE_GLOBAL_UNIT_ID = 'global'
export const SITE_ADMIN_UNIT_ID = 'admin'

export type SiteUnitKind = 'repo' | 'global' | 'admin'

export interface SiteExportUnit {
  /** owner 口径：repo_id / 'global' / 'admin'。 */
  id: string
  /** 仓库名；固定单元为空（由 i18n 渲染）。 */
  name: string
  kind: SiteUnitKind
  tasks: number
  creds: number
  configRows: number
  passfileConfigured: boolean
  /** 未配置密码文件的在用仓库置灰（fail-closed 的用户面），不可勾选。 */
  disabled: boolean
}

/** cred.<repo_id>.<field> → 该仓库的一组凭据（口径与后端 crypto.owner_of 一致）。 */
const CRED_PREFIX = /^cred\.([^.]+)\./

export async function loadExportUnits(): Promise<SiteExportUnit[]> {
  const [repos, config] = await Promise.all([listRepos(), getConfig()])
  const credByRepo = new Map<string, number>()
  let globalCreds = 0
  for (const item of config.items) {
    if (!item.has_value) continue
    const match = CRED_PREFIX.exec(item.key)
    if (match?.[1]) {
      credByRepo.set(match[1], (credByRepo.get(match[1]) ?? 0) + 1)
    } else if (item.sensitive) {
      globalCreds += 1
    }
  }

  const rows = await Promise.all(
    repos.map(async (repo): Promise<SiteExportUnit> => {
      let tasks = 0
      try {
        // 任意已存在仓库都可查；单仓失败不阻塞整张清单（导出侧仍会 fail-closed 复核）。
        const page = await request<Page<TaskCard>>(
          `/api/repos/${encodeURIComponent(repo.id)}/backup-tasks`,
          { query: { limit: 1 } },
        )
        tasks = typeof page.total === 'number' ? page.total : 0
      } catch {
        tasks = 0
      }
      const passfileConfigured = repo.passfile_status === 'configured'
      return {
        id: repo.id,
        name: repo.name,
        kind: 'repo',
        tasks,
        creds: credByRepo.get(repo.id) ?? 0,
        configRows: 0,
        passfileConfigured,
        disabled: !passfileConfigured,
      }
    }),
  )

  return [
    ...rows,
    {
      id: SITE_GLOBAL_UNIT_ID, name: '', kind: 'global',
      tasks: 0, creds: globalCreds, configRows: config.items.length,
      passfileConfigured: true, disabled: false,
    },
    {
      id: SITE_ADMIN_UNIT_ID, name: '', kind: 'admin',
      tasks: 0, creds: 0, configRows: 0,
      passfileConfigured: true, disabled: false,
    },
  ]
}

/**
 * 勾选集合 → 导出请求 units。
 * 全部可选且全部勾选时传 null（整站接管预设，后端按全选处理）；
 * 存在置灰单元或用户取消勾选时必须传显式数组，否则后端会把缺口令文件的仓库也纳入。
 */
export function selectedUnitsToPayload(
  units: readonly SiteExportUnit[],
  selected: ReadonlySet<string>,
): string[] | null {
  const chosen = units.filter((u) => !u.disabled && selected.has(u.id)).map((u) => u.id)
  return chosen.length === units.length ? null : chosen
}

// ---------------------------------------------------------------- 批次 4 S1-4/S1-5：owner 级依赖图

/** E81 响应的单元行（owner 口径；**不含 unit_id**）。 */
export interface SiteUnitGraphUnit {
  owner: string
  kind: SiteUnitKind
  display_name: string
  counts: Record<string, number>
  disabled_reason: string | null
}
export interface SiteUnitGraphEdge {
  from: string
  to: string
  reason_code: string
  reason_text: string
}
export interface SiteUnitGraphAdvisory {
  owner: string
  code: string
  detail: string
  hint: string
}
export interface SiteUnitGraph {
  units: SiteUnitGraphUnit[]
  edges: SiteUnitGraphEdge[]
  advisories: SiteUnitGraphAdvisory[]
}

/** E81 只读端点：唯一数据源是后端 `build_units().requires`，前端不重写 G3/G5。 */
export function loadUnitGraph(): Promise<SiteUnitGraph> {
  return request<SiteUnitGraph>('/api/site-backup/unit-graph')
}

/**
 * 从显式勾选沿 `edges` 求闭包，返回「因依赖自动加入」的 owner → 理由。
 *
 * **只用于 UI 预览**：导出请求仍只传用户显式勾选的 owner 列表，服务端会重算闭包，
 * 两份结果不进包、也不互相写回（判据 17）。
 */
export function closureFromEdges(
  selected: ReadonlySet<string>,
  edges: readonly SiteUnitGraphEdge[],
  known: ReadonlySet<string>,
): Map<string, string> {
  const result = new Map<string, string>()
  const frontier = [...selected]
  const visited = new Set(frontier)
  while (frontier.length) {
    const current = frontier.pop() as string
    for (const edge of edges) {
      if (edge.from !== current || !known.has(edge.to) || visited.has(edge.to)) continue
      visited.add(edge.to)
      if (!selected.has(edge.to)) result.set(edge.to, edge.reason_text)
      frontier.push(edge.to)
    }
  }
  return result
}
