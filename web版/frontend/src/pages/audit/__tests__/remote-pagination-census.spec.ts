/**
 * 全站服务端分页普查（收敛方案 B）——
 * 三处服务端分页（快照 / 审计日志 / 任务历史）统一为「独立 <n-pagination>」形态：
 * 数据由 ?limit=&offset= 服务端切好，分页条由页面直接把 total 交给 NPagination，
 * n-data-table 不接 :pagination（否则非 remote 时 naive-ui 会把 itemCount 覆写成本页行数，
 * 导致总数大于一页时只显示 1 页——审计页用户报告症状）。
 *
 * 本规格从源码形态上钉住这一约定：新增服务端分页页面必须照抄同一形态。
 */
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { describe, expect, it } from 'vitest'

// vitest 在 frontend/ 根启动（vite.config.ts 的 root），故 cwd/src 即源码根。
const root = join(process.cwd(), 'src') + '/'

/** 三处已知的服务端分页页面（页面 → 相对 src/ 的路径）。新增同类页面必须登记在此。 */
const SERVER_PAGED_PAGES: Array<{ name: string; path: string }> = [
  { name: '快照', path: 'pages/snapshots/index.vue' },
  { name: '审计日志', path: 'pages/audit/index.vue' },
  { name: '任务历史', path: 'pages/jobs/index.vue' },
]

describe('全站服务端分页统一形态：独立 n-pagination', () => {
  for (const { name, path } of SERVER_PAGED_PAGES) {
    it(`${name}页：数据表不接 :pagination，分页条独立且带 item-count / prefix / disabled`, () => {
      const source = readFileSync(root + path, 'utf8')

      // ① n-data-table 一律不托管分页（避免 itemCount 被覆写 / 页号被钳制）
      const tableTags = source.match(/<n-data-table[\s\S]*?>/g) ?? []
      expect(tableTags.length, '页面应存在 n-data-table').toBeGreaterThan(0)
      for (const tag of tableTags) {
        expect(tag, `${name} 的数据表不应带 :pagination`).not.toContain(':pagination')
        expect(tag, `${name} 的数据表不应再需要 remote`).not.toMatch(/\bremote\b/)
      }

      // ② 独立分页条：total 直达 item-count，翻页写回 page，加载中禁用
      expect(source, `${name} 应有独立 <n-pagination>`).toContain('<n-pagination')
      expect(source, `${name} 的 item-count 应直接取服务端 total`).toMatch(/:item-count="[A-Za-z]*[Tt]otal"/)
      expect(source, `${name} 翻页应写回 page ref`).toContain('@update:page')
      expect(source, `${name} 加载中应禁用翻页`).toMatch(/:disabled="[\s\S]*?isFetching/)
      expect(source, `${name} 分页条应带总数前缀`).toContain('#prefix')
    })
  }
})
