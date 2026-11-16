-- 0013_drop_dump_config.sql —— R-019 dump 功能整体下架：清理遗留配置行
--
-- 背景：owner 裁决不再采用「直接备份数据库」方案，dump.* 八键、DumpService /
-- DumpCmd、设置页分区、作业 dump 阶段与每日产物清理均已删除。
--
-- 本迁移只删除 config 表中 key LIKE 'dump.%' 的行（含可能的 dump.password 密文），
-- 不触碰 audit_logs（A1/S6）、不触碰其它配置。删除前已从开发库导出留档到
-- D:/agent/tmp/dump-config-backup-20261117.json。
--
-- 幂等：DELETE 可重复执行；PRAGMA user_version 由迁移器按文件名序号守卫。

DELETE FROM config WHERE key LIKE 'dump.%';

PRAGMA user_version = 13;
