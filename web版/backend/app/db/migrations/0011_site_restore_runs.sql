-- 0011_site_restore_runs.sql —— 全站备份 / 恢复 v2：异步 apply 作业表（方案 §10.9.5 / ADR 0004 D7）
--
-- 为什么**不复用 jobs 表**（D7 原裁决）：jobs.repo_id NOT NULL REFERENCES repos(id) 且
-- 无 ON DELETE 级联（0003_multi_repos.sql:15），而全站恢复要按域先删 repos 行 → 作业行
-- 自己撞外键；且 JOB_TYPES 是 restic 命令族，混入非 restic 作业会污染任务页与错误语义。
--
-- 表内容一律**不含任何凭据**（S3）：write_set_json / report_json 只记单元标识、显示名、
-- 计数与结果，绝不记条目 ID / config key 名 / 凭据值 / 口令 / 包原文。本表也**不进全站包**
-- （§1.1 排除清单 +1 项），故不需要随包搬运，也不参与恢复点 db.json。
--
-- 刷新页面靠 GET /runs/{id} 拿完整现状，SSE 只是加速：每单元开始/结束各 UPDATE report_json
-- 一次（§10.9.5），故 report_json 是可增量覆盖的 JSON 文本，不是 append-only 日志。
--
-- 幂等：CREATE TABLE / CREATE INDEX 一律 IF NOT EXISTS；迁移器按 user_version 守卫，
-- 仅应用 version > current 的脚本，重跑返回 0（与 test_migrations 幂等用例同口径）。

CREATE TABLE IF NOT EXISTS site_restore_runs (
    id                  TEXT PRIMARY KEY,        -- ULID（python-ulid，可排序）
    kind                TEXT NOT NULL,           -- 'restore' | 'rollback'（回滚本身也是一次 apply）
    status              TEXT NOT NULL,           -- pending/running/success/failed/interrupted
    plan_fingerprint    TEXT NOT NULL,           -- apply 四道复核之③：服务端 plan 表内且未过期
    write_set_json      TEXT NOT NULL,           -- 写集快照键（单元标识清单，不含凭据）
    report_json         TEXT NOT NULL DEFAULT '{}',  -- 逐单元进度 / verify 结果 / 短码
    restore_point_id    TEXT,                    -- 本次生成的恢复点目录名（成功后可回滚）
    error               TEXT,                    -- 失败原因（可操作文案，不含凭据）
    started_at          TEXT,                    -- ISO 8601 UTC
    finished_at         TEXT,                    -- ISO 8601 UTC
    created_at          TEXT NOT NULL            -- ISO 8601 UTC
);

-- 互斥双保险之「表内 status='running'」：列出活跃作业时走此索引，避免全表扫。
CREATE INDEX IF NOT EXISTS idx_site_restore_runs_status_created
    ON site_restore_runs (status, created_at DESC);

PRAGMA user_version = 11;
