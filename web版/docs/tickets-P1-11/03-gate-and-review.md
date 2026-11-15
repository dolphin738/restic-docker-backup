# 门禁与双轴审查

- **状态**：done

前端全量 vitest + vue-tsc。
`verify_redlines.sh`。
双轴 `/code-review`（Standards + Spec）。

**AC**：
1. 前端全量绿（基线 76 文件 / 726 条 → 实测 **77 文件 / 736 条**）、`vue-tsc` 退出码 0；
2. 红线脚本通过（汇总句「全部 20 项」= 19 条红线 + G8 构建一致性校验，**本机有 python 故零跳过**）；
3. 审查发现逐条处置，spec `Further Notes` 回填门禁实测与收口。
