# 收敛审计结果映射到 utils/audit.ts

- **状态**：done

1. `frontend/src/utils/audit.ts`：新增 `auditResultKind(result: AuditResult): StatusTagKind`（三档 switch，无 `default`，返回类型标注死）；新增 `import type` × 2；文件头补「为什么此处允许 import 组件类型」一段。
2. `frontend/src/pages/audit/index.vue`：删本地 `resultTagType`（10 行），import 加 `auditResultKind`，调用点改 `auditResultKind(row.result)`。
3. `frontend/src/pages/archive/op-log-drawer.vue`：删本地 `type ResultKind` + `resultKind()`（12 行），`OpLogRow.resultKind` 改 `StatusTagKind`，调用点改 `auditResultKind(row.result)`；删孤儿 import `AuditResult`（本文件不再引用），`StatusTag` import 改为带 `type StatusTagKind`。

**AC**：
1. 全仓 `grep "case 'denied'"` 只剩 `utils/audit.ts` 一处；
2. `utils/audit.ts` 仍是纯函数文件（无 IO、无 i18n 单例），新增 import 均为 `import type`（编译后擦除）；
3. 审计页 `AuditResult` import 保留（另有 5 处使用，非孤儿）；
4. 净变化 +46 / −30（净 +16：代码 24 + 注释 20 + 空行 2）；两页渲染行为零变化（`audit-log-i18n.spec.ts` 3 条仍绿）。
