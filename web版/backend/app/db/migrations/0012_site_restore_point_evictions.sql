-- 0012_site_restore_point_evictions.sql —— M1 存储清理：恢复点淘汰墓碑（设计 v1.1 §3.2.4 / §6.2）
--
-- 为什么**不写进 site_restore_runs**：该表本身受本批新增的
-- ``retention.site_restore_runs_days``（缺省 90 天）清理约束，墓碑会被连带删掉，
-- 列表又回到「点开就 404」。独立轻量表不参与任何保留期清理（M0 统一框架未获批，
-- 本批不引入第二套清理语义）。
--
-- 恢复点在 DB 里**没有主记录**（主实体是磁盘目录，site_restore_runs.restore_point_id
-- 只是外键引用），故墓碑是「目录已不存在」这一事实的唯一持久化来源：列表据此
-- 派生 status_code=evicted，而不是让前端靠「曾见过但不在列表」臆测。
--
-- 字段一律短码 / 时间，不含任何凭据、目录路径或包原文（S3）；phase_at_evict 记
-- 淘汰瞬间的收敛状态（committed / manual / ...），供事后区分「正常淘汰」与
-- 「人工处置现场被清理」。point_id 作主键：同一点重复淘汰幂等，不产生第二行。
--
-- 幂等：CREATE TABLE / CREATE INDEX 一律 IF NOT EXISTS；迁移器按 user_version 守卫。

CREATE TABLE IF NOT EXISTS site_restore_point_evictions (
    point_id        TEXT PRIMARY KEY,   -- 恢复点目录名 <ts>-<rand6>
    evicted_at      TEXT NOT NULL,      -- ISO 8601 UTC
    reason          TEXT NOT NULL,      -- keep_count / age / marked / superseded
    phase_at_evict  TEXT NOT NULL       -- 淘汰瞬间的 state.json.phase
);

CREATE INDEX IF NOT EXISTS idx_site_restore_point_evictions_evicted_at
    ON site_restore_point_evictions (evicted_at DESC);

PRAGMA user_version = 12;
