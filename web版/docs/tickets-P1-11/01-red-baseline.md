# 红前基线：审计结果 → 语义态映射

- **状态**：done（红基线 2026-11-16 实测 10 failed / 0 passed）

新建 `frontend/src/utils/__tests__/audit.spec.ts`（10 条）：映射本身 5 条（纯函数调用）+ 形态守卫 4 条（`it.each` × 2 消费方，读源码断言）+ 分层守卫 1 条（`utils` 不得反向依赖 `components`，指向组件层的 import 恰一条且必须是 `import type`）。

**AC**：
1. 映射三档各一条 + `StatusTagKind` 类型锚一条 + 「三档语义态互不相同且都非空」一条，共 5 条就位（最后一条原名「全集覆盖」——审查指出它硬写三档、拦不住加档，已改名并注明真正兜底是 TS2366）；
2. 形态守卫覆盖两个消费方，且**只认 import 语句**（正则，不认注释提及）；
3. 跑改动前三个源文件得出 **10 failed / 0 passed**（失败原因：`@/utils/audit` 无 `auditResultKind` 导出 ×5；两个消费方仍各写一份 ×4；`utils/audit.ts` 尚无任何 `@/components` 依赖 ×1）；
4. 改动后 10 passed。

**类型层红能力**（独立于 spec）：给 `AuditResult` 临时加第四档 `'pending'`，改动前 `vue-tsc` 在 `op-log-drawer.vue(56,43)` 与 `audit/index.vue(189,46)` 报两处 TS2366；改动后只在 `utils/audit.ts(69,55)` 报一处（该行号随文件头分层说明扩写而位移，函数体未变）。变异已回滚。
