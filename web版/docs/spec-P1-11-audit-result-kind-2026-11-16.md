# P1-11：审计结果 → 语义态映射收口到 `utils/audit.ts`

> 来源：`docs/审查报告-重复实现与可复用清单-2026-11-14.md` P1 #11
> 日期：2026-11-16　分支：`feat/p1-11-audit-result-kind`

## Problem Statement

`utils/audit.ts` 的文件头自己写着「单一事实来源：审计页与归档页「操作日志」抽屉都要把 audit_logs 行渲染成人能读的样子，两处各写一份必然漂移」，但它只收口了四件（`parseAuditDetail` / `auditActionLabel` / `auditDetailKeyLabel` / `auditDetailValue`），**漏了第五件：结果 → 语义态映射**。

于是两个消费方各写一份：

- `pages/audit/index.vue:189-198`：`resultTagType(result: AuditResult): 'success' | 'warning' | 'error'`
- `pages/archive/op-log-drawer.vue:54-65`：`type ResultKind = 'success' | 'warning' | 'error'` + `resultKind(result: AuditResult): ResultKind`

这是 **§3.2 ② A 域外重复 = 🟡**（前端应收敛到 `composables/` / `api/` / `components/`，而 `utils/audit.ts` 已是本域既定的单一实现点）。不是理论风险：抽屉那份多带一个类型别名，正是「同一职责被抄两遍后开始各自演化」的第一步。

### 事实核查纠正（2026-11-16）

报告初稿对本条有**三处失准**，逐条核验后修正（记此教训同前十项：量化结论须逐行核验后才能作为开工依据）：

| 初稿说法 | 实际 |
|---|---|
| `audit/index.vue:197-206` | 报告成稿时（`1b509a0`，2026-11-14）在 **:188-197**；P1-10 的 FilterBar 迁移删掉一段模板后变成 **:189-198**（当前 `HEAD`）。两处都对不上 :197——**:197 是从未存在过的行号** |
| 两处「逐字重复」 | **不是逐字**：`resultTagType` 函数块 **225 字节 / sha256 `acabb400d2cd9092`**，`resultKind` 函数块 **201 字节 / sha256 `19b9a780dfe4a2a2`**（各取 10 行，`git show 1b509a0:… | sed -n` 提取后 `node:crypto` 实测）。真正逐字相同的是三档 `case`/`return` 臂（各 6 行 / 120 字节 / 两边同 sha256 `a62b75ad566913d5`，`diff` 零差异）；差异全在签名行——审计页内联联合、抽屉用 `ResultKind` 别名，另有抽屉独有的一行 `type ResultKind`（第三份三态拼写） |
| 「预期收益约 10 行」 | **高估**。净变化 **+46 / −30 = 净 +16**（脚本级 `git diff --numstat` 实测，含审查收口后追加的分层说明）：删 22 行（12 + 10），加 24 行代码 + 20 行注释 + 2 空行。所谓「省 10 行」实际是**净增 16 行**——收益在「一处改两页跟随」，不在行数 |

初稿另**漏记一处**：抽屉的 `type ResultKind` 是第三份「三态联合」拼写，报告只提了两个函数，没收口这份类型别名（本次一并删掉）。

## Solution

在 `utils/audit.ts` 增 `auditResultKind(result: AuditResult): StatusTagKind`，两个消费方改为 import。

**改动**（3 文件，+46 / −30；净 +16）：
1. `frontend/src/utils/audit.ts`
   - 新增 `auditResultKind()`（三档 switch，无 `default`，返回类型标注死 `StatusTagKind`）；
   - 新增两个 type-only import（`AuditResult` / `StatusTagKind`）；
   - 文件头补一段说明为什么这里允许 import 组件类型。
2. `frontend/src/pages/audit/index.vue`：删 `resultTagType`（10 行），import 里加 `auditResultKind`，调用点 `:238` 改 `auditResultKind(row.result)`。
3. `frontend/src/pages/archive/op-log-drawer.vue`：删 `type ResultKind` + `resultKind()`（12 行），`OpLogRow.resultKind` 类型改 `StatusTagKind`，调用点 `:84` 改 `auditResultKind(row.result)`；孤儿 import `AuditResult` 删除（该文件不再引用它），`StatusTag` 的 import 改为 `import StatusTag, { type StatusTagKind }`。

**不做**：抽 `ResultKind` 到独立 `types/` 文件、给 `StatusTag.vue` 加映射表。理由见 Further Notes。

## User Stories

1. 作为**运维人员**，我希望审计页和归档页「操作日志」抽屉里同一个 result 永远同一个颜色，这样我不用怀疑两处判断口径不同。
2. 作为**开发者**，后端将来加审计结果档位时，我希望只在一个文件补一个 `case` 就让两页同时正确，而不是记得去两个页面各改一遍。
3. 作为**审查者**，我希望有测试钉住「两页必须共用同一实现」，这样将来有人图省事再抄一份时 CI 会红。

## Implementation Decisions

1. **返回类型用 `StatusTagKind`，不另写本地三态联合**。语义态枚举已由 `StatusTag.vue:18` 定义并导出，在这里重抄一份 `'success' | 'warning' | 'error'` 就是**第六个漂移面**——正是本条要消灭的东西。`components/task/scanScopeTree.ts:16`（`import type { TreeItem, TreePage } from '@/components/VirtualTree.vue'`）**形式相同但层次不同**（components→components），只能作写法参考，不能据此类推 utils 也可以随意 import 组件。
2. **`utils/audit.ts` 允许 type-only import 组件类型，但仅此一处**。该文件此前零 import，纪律是「不依赖 i18n 单例、不做 IO」；type-only import 在编译后被完全擦除（`verbatimModuleSyntax: true` 下 `import type` 保证不进运行时），不引入运行时依赖，也不破坏纯函数可测性。文件头已写明这是**例外**，避免后人当成惯例到处 import 组件。
3. **`switch` 不写 `default`，返回类型标注死**。`AuditResult` 是封闭三值联合；不写 `default` 时，后端加第四档会让 `vue-tsc` 在**这里**报 TS2366。已实测双向验证（见 Testing Decisions）。
4. **`OpLogRow.resultKind` 从 `ResultKind` 改成 `StatusTagKind`**，而不是保留本地别名 `type ResultKind = StatusTagKind`。别名会重新长成第二份拼写；直接把字段类型写成 `StatusTagKind` 最省。
5. **抽屉的 `AuditResult` import 是本次改动造成的孤儿，删除**；审计页的 `AuditResult` import **保留**（该页另有 5 处使用：`draftResult` / `appliedResult` / 三个下拉选项）。这符合「只清自己造成的孤儿，不动既有代码」。

## Testing Decisions

`frontend/src/utils/__tests__/audit.spec.ts`（新增，**10 条**）：

映射本身（5 条，纯函数调用）：
1. `ok → success`；2. `denied → warning`；3. `failed → error`；
4. 返回值类型即 `StatusTagKind`（用 `const kind: StatusTagKind = ...` 钉住，类型不兼容会编译失败）；
5. 三档语义态互不相同且都非空（防复制粘贴退化）。

形态守卫（4 条，读源码；`it.each` × 2 消费方）：
6. 两个消费方都**用 import 语句**从 `@/utils/audit` 导入 `auditResultKind` 并调用（正则 `import \{[^}]*\bauditResultKind\b[^}]*\} from '@/utils/audit'`——不是注释里提一句就算）；
7. 两个消费方都**不再本地定义**映射：无 `function resultTagType` / `function resultKind` / `type ResultKind`，且无内联 `case 'denied':`。

分层守卫（1 条，审查收口后补）：
8. `utils/audit.ts` 里指向 `@/components` 的 import **恰有一条且必须是 `import type`**——把这条边界从「代码注释里的约定」升级为可执行断言。

**红能力验证**（2026-11-16 实测，用当前 10 条 spec 跑改动前三个源文件）：**10 failed / 0 passed**——全部 10 条都红，其中 5 条因 `auditResultKind` 不存在（模块无此导出），4 条因两个消费方仍各写一份，1 条因 `utils/audit.ts` 尚无 components 依赖。改动后 **10 passed**。

**第 8 条的红能力单独验证**（它此前全绿，因为改动本身已满足）：把 `utils/audit.ts:26` 的 `import type { StatusTagKind }` 改成值导入 `import { StatusTagKind }`，该条立刻转红（实测），改回即绿。

**类型层红能力验证**（独立于 spec，证明「不写 default」真的能拦住漏档）：把 `AuditResult` 临时加第四档 `'pending'`，
- 改动**后**：`vue-tsc` 只在 `src/utils/audit.ts(69,55): error TS2366` 报**一处**（该行号随文件头分层说明扩写而位移，函数体未变）；
- 改动**前**（临时 `git checkout` 回退三个源文件）：同一处漏档在 `op-log-drawer.vue(56,43)` 与 `audit/index.vue(189,46)` 报**两处**。
即：漏档从「两处各报一次」变成「一处报一次」，且**位置从页面挪进了单一实现点**。两次变异均已回滚（`git diff --stat` 复核：只有预期 3 文件）。

**不新增 mount 级测试**：既有 `audit-log-i18n.spec.ts`（3 条，mount 审计页并断言 `已拒绝` 渲染）与 `audit/__tests__/pagination.spec.ts`（2 条）在迁移后全绿，即证明审计页渲染未坏；更强证据是前端全量 **77 文件 / 736 条**全绿（基线 76 / 726，本次 +1 文件 +10 条）。

## Out of Scope

- 抽独立 `ResultKind` 类型文件或给 `StatusTag.vue` 加映射表（见 Further Notes）。
- `pages/settings/sections/siteRestore/PanelPlan.vue:194-206` 的 `stateTag` / `verifyTag`——**不同域**（站点恢复单元状态 `state_code`、报告状态 `ok/skipped/failed`），不是本条重复。
- 归档页 `pages/archive/index.vue` 与 `op-log-drawer.vue` 的其他重复面（无本次新增发现）。
- P1-12（手写枚举 vs `schema.d.ts` 生成物）——相邻但独立的一条。

## Further Notes

### 为什么不给 `StatusTag.vue` 加「result → kind」映射表

`StatusTag.vue:12` 的 docstring 明确「本组件不内置词条、不持有业务映射」——它是纯展示壳（`kind` + `label` 由调用方给）。把 `ok/denied/failed` 塞进去会让一个通用徽章组件认识审计域的业务枚举，违反分层。映射属于「审计展示层」，`utils/audit.ts` 正是该层的单一实现点。

### 为什么不抽独立 `types/resultKind.ts`

只有两个消费方 + 一个 utils 用到这个类型，而 `StatusTagKind` 已经是它的权威定义。再包一层 `export type ResultKind = StatusTagKind` 是纯转发，属于规范 §3.2 的「过度抽象」反例。

### 双轴审查收口（2026-11-16）

**Standards 轴**（0 🔴 / 2 🟡 / 3 💭）——无红线违规，§3.2 ② 判定与 ④ 刹车条款（恰为第二次使用）均成立。逐条处置：

1. 🟡 **层次倒置是新先例，且只有注释在守**。`utils/audit.ts:26` 的 `import type { StatusTagKind } from '@/components/StatusTag.vue'` 是仓库首条 utils→components 边（既有方向都是 components→utils，如 `ConfirmGate.vue`、`TaskWizard.vue`）。审查者 grep 过 `代码审查规范.md` / `架构设计文档.md` / `AGENTS.md`：**"src/utils"、"组件类型"、"import type" 全部零命中**——即这条边界此前没有任何成文规范，只写在我新加的代码注释里，而「注释级标准」最容易被后人当惯例复制。→ **处置：把约定升级为可执行断言**，新增第 8 条分层守卫（指向 `@/components` 的 import 恰一条且必须 `import type`），并实测红能力（改成值导入即红，改回即绿）。同时把文件头注释从「VirtualTree 有同样的先例」改写成明确的分层说明（见下条）。
2. 💭 **先例引述夸大了**。原注释说 `VirtualTree.vue` 的 `TreeItem`/`TreePage` 是「同样的 type-only 先例」——实际那是 `components/task/scanScopeTree.ts:16`，**components→components**，形式相同但层次不同，不能直接类推。→ 已改写注释，把「同类形式」与「同一层次」分开说清。
3. 🟡 **测试名过誉，实测不成立**。原第 5 条叫「AuditResult 全集覆盖」，但内部硬写 `['ok','denied','failed']`——枚举的第三份复述。审查者给 `AuditResult` 加 `'pending'` 后实测：`vue-tsc` 报 TS2366（文档声称的收益成立），但 `vitest` **仍 10/10 全绿**。→ 已改名为「三档语义态互不相同且都非空（防复制粘贴退化）」，并在用例上方注明「真正拦漏档的是 TS2366，不是这条」。
4. 💭 **形态守卫只堵两种历史写法**。`not.toContain("case 'denied':")` 堵不住 `const resultKind = (r) => …` 箭头函数形态或 `{ denied: 'warning' }` 映射表形态。→ **接受此取舍**：仓库已有同类读源码先例（`filterbar-form.spec.ts`、`remote-pagination-census.spec.ts`），穷举所有形态会变成脆弱的正则军备竞赛；真正的兜底是类型层（TS2366）+ 审查。
5. 💭 **`OpLogRow.resultKind` 字段名与类型语义略错位**（存的是语义态，不是 result 的 kind）。→ **不动**：该字段名是既有代码，改名属「顺手重命名」，超出本条范围（AGENTS.md「手术式改动」）。此处只记录，供将来若真要统一命名时参考。

**审查者报告的环境问题（已处理）**：审查过程在工作树留下 6 个未跟踪脚本 `_tmp_hash{,2..6}.py`（其变异实验产物），已全部删除；并复核 `frontend/src/api/types.ts` 的 `AuditResult` 已还原为三档（`git diff` 该文件为空）——审查者看到的 `'pending'` 污染是实验进行中的瞬时状态，非最终态。

### 文档与实测对齐（2026-11-16 收口）

三份 ticket 与本文的量化声明逐条按实测订正，改动后**重新跑过三门禁**（结论未变）：

- `docs/tickets-P1-11/01-red-baseline.md`：9 条 / 9 failed → **10 条 / 10 failed**（补第 8 条分层守卫），TS2366 行号 `(62,55)` → **`(69,55)`**。
- `docs/tickets-P1-11/02-converge-result-kind.md`：净变化 `+39 / −30` → **`+46 / −30`**（净 +16）。
- `docs/tickets-P1-11/03-gate-and-review.md`：状态 `in_progress` → **`done`**；AC 的「期望 77 文件 / 735 条」→ 实测 **77 / 736**，「19 项 + ○ 跳过 G8」→ **20 项零跳过**。

行号漂移的根因：审查收口时把文件头 P1-11 段的分层说明从初版 5 行扩写到 11 行（净 +6 行，实测该段现为 11 行），其后的代码整体下移 6 行，`auditResultKind` 从 `:63` 到 `:69`（69 − 63 = 6，与净增行数一致）；函数体本身未动，`audit.ts` 的 `git diff --numstat` 相应从 28/0 变成 34/0。注意这是**工作树内的迭代位移**——相对 `HEAD` 该段 11 行全是新增（`HEAD` 的 `utils/audit.ts` 没有 P1-11 段），故 `HEAD` 侧无从对比行号。

### 环境注记

前端测试只能在 Windows 跑（WSL 侧无 node）。本次全量 `pnpm run test`：**77 文件 / 736 条全绿**，`pnpm run typecheck` 退出码 0，`bash scripts/verify_redlines.sh` 输出 **20 个 ✓ 检查项、零跳过**，汇总句「✓ 全部 20 项红线检查通过」。

> 口径订正：P1-8/P1-9/P1-10 三份 spec 记的「19 项 + G8 跳过」是**当时那台机器没有 python 解释器**的环境差异——脚本 `verify_redlines.sh:460-469` 对 G8 走 `python3 → python` 探测，都没有才打印 `○ 跳过`。本机 `command -v python` = `/c/Program Files/PyManager/python`，故 G8 实际执行并通过。脚本自报的「20 项」是**含 G8 的**检查项总数，与「19 条红线 + 1 条构建一致性校验」是同一件事的两种数法，不是版本漂移。
