/**
 * 审计页筛选条形态（P1-10）：与任务历史页 / 快照页共用 FilterBar，禁止页内自写一份。
 *
 * 背景：`docs/UI全量改造方案.md` v1.31 的 FilterBar 收敛只登记了任务历史页与快照页，
 * 审计页被漏在外面，自己写了一份「n-space + 三个控件 + 查询/重置/导出」——这是 S-4
 * （L2 形态层「必须是共用组件 + 单一 skin 文件，禁止页内各写一份」）的现存违反。
 *
 * 本规格从**源码形态**上钉住迁移结果（与 remote-pagination-census.spec.ts 同一手法：
 * 直接读 .vue 源码断言，不 mount——形态层违规是「写了什么」而非「渲染成什么」，
 * 读源码比 mount 更直接且不受 naive 内部结构变化影响）：
 *  ① 审计页必须 import 并渲染 FilterBar；
 *  ② apply / reset / loading 三个接线必须正确（loading 绑 isFetching）；
 *  ③ 不得再出现自写的筛选按钮（自写按钮的 audit.apply / audit.reset 两个键已退役）；
 *  ④ 导出按钮仍在、且**在 FilterBar 之外**（导出不是筛选语义，不该塞进形态层）；
 *  ⑤ 三个筛选控件仍带固定宽度 class（FilterBar 要求控件自带宽度，否则 flex 里被挤成 0 宽）；
 *  ⑥ draft 语义仍由页面持有（控件仍 v-model 到 draft*）；
 *  ⑦ 两个退役 i18n 键不得复活（中英双包都查）。
 */
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { describe, expect, it } from 'vitest'

const source = readFileSync(join(process.cwd(), 'src/pages/audit/index.vue'), 'utf8')

describe('审计页筛选条：共用 FilterBar（S-4 形态层）', () => {
  it('导入并渲染 FilterBar', () => {
    expect(source, '审计页应 import FilterBar').toContain(
      "from '@/components/FilterBar.vue'",
    )
    expect(source, '审计页模板应渲染 <FilterBar>').toContain('<FilterBar')
  })

  it('FilterBar 的 apply/reset 接到页面的 applyFilters/resetFilters', () => {
    const tag = source.match(/<FilterBar[\s\S]*?>/)
    expect(tag, '应存在 FilterBar 开标签').not.toBeNull()
    expect(tag![0]).toContain('@apply="applyFilters"')
    expect(tag![0]).toContain('@reset="resetFilters"')
    expect(tag![0], 'loading 必须绑 auditQuery.isFetching（Implementation Decision 5）').toContain(
      ':loading="auditQuery.isFetching.value"',
    )
  })

  it('不再自写筛选按钮（audit.apply / audit.reset 两个键退役）', () => {
    expect(source, '自写「查询」按钮应已删除').not.toContain("t('audit.apply')")
    expect(source, '自写「重置」按钮应已删除').not.toContain("t('audit.reset')")
  })

  it('导出按钮保留，且在 FilterBar 之外（导出不是筛选语义）', () => {
    expect(source, '导出入口不得丢失').toContain("t('audit.export.btn')")
    const filterBarClose = source.indexOf('</FilterBar>')
    const exportBtn = source.indexOf("t('audit.export.btn')")
    expect(filterBarClose, '应有 </FilterBar> 闭合').toBeGreaterThan(-1)
    expect(exportBtn, '导出按钮应在 FilterBar 之后（插槽外）').toBeGreaterThan(filterBarClose)
  })

  it('三个筛选控件保留固定宽度 class（否则 flex 里被挤成 0 宽）', () => {
    // 断言 `class="cls"` 全串，而不是裸类名：样式块里是 `.cls {` 形态、不含 `class="`，
    // 所以全串断言已能区分「模板在用」与「只剩 CSS」，无需切 template 段。
    // 曾用 source.indexOf('</template>') 切片，但那命中第一个具名插槽的闭合（:387），
    // 只覆盖 27% 模板——naive-imports.spec.ts 记过同一个非贪婪截断的坑（v1.30 快照页
    // 5 处漏导入却全绿），不再重犯（Standards 审查 2026-11-16）。
    for (const cls of ['audit__action-select', 'audit__result-select', 'audit__range']) {
      expect(source, `${cls} 应仍在模板中使用（class="${cls}"）`).toContain(`class="${cls}"`)
    }
  })

  it('draft 语义仍由页面持有（FilterBar 不接管查询）', () => {
    // 控件仍 v-model 到 draft*，而不是 FilterBar 内部状态
    expect(source).toContain('v-model:value="draftAction"')
    expect(source).toContain('v-model:value="draftResult"')
    expect(source).toContain('v-model:value="draftRange"')
  })
  it('退役的 audit.apply / audit.reset 两个 i18n 键不得复活（FilterBar 用 common.*）', () => {
    const zh = readFileSync(join(process.cwd(), 'src/i18n/locales/zh-CN.ts'), 'utf8')
    const en = readFileSync(join(process.cwd(), 'src/i18n/locales/en-US.ts'), 'utf8')
    const auditBlock = (src: string) => {
      const start = src.indexOf('\n  audit: {')
      expect(start, '应能定位 audit 段').toBeGreaterThan(-1)
      // 段结束 = 下一个同级两空格键
      const rest = src.slice(start + 1)
      const end = rest.search(/\n  \w+: \{/)
      return end === -1 ? rest : rest.slice(0, end)
    }
    for (const [name, src] of [['zh-CN', zh], ['en-US', en]] as const) {
      const block = auditBlock(src)
      expect(block, `${name} 的 audit 段不应再有 apply 键（文案统一走 common.applyFilters）`).not.toMatch(
        /^\s+apply:\s*'/m,
      )
      expect(block, `${name} 的 audit 段不应再有 reset 键（文案统一走 common.reset）`).not.toMatch(
        /^\s+reset:\s*'/m,
      )
    }
  })
})

