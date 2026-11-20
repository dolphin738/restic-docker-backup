# 发布说明 · v1.1.0

> 面向使用者的一页说明：这次升级要做什么、要注意什么、出问题怎么退。
> 完整变更记录见 [`CHANGELOG.md`](./CHANGELOG.md)，部署与回滚细节见 [`docs/部署指南.md`](./docs/部署指南.md)。

## 本版是什么

**v1.1.0 · restic 0.19.1 · rclone 1.75.2** —— 单容器 Web 备份管理端（FastAPI + Vue 3），
浏览器内完成仓库配置、备份源选择、手动备份（SSE 实时进度）、快照浏览与恢复到时间戳子目录。

## 升级要点

- **前后端依赖与构建 Node 全部升到当前最新稳定版**：前端 14 个包、后端 9 个包、构建阶段 Node 22 → 26（LTS）。
- **前端 5 个 major 升级零业务代码改动**（vue-router 5 / pinia 4 / vue-i18n 11 / vueuse 15 / vite 8），全量回归通过。
- **镜像版本标签补全**：`docker inspect` 现可直接读到 `1.1.0-restic0.19.1`（此前只有 restic 版本）。
- **CI 与镜像构建的 Node 版本对齐**到 26，避免两处产物行为不一致。
- **compose 增加日志轮转上限**（单容器 20MB × 5 份），防止长期运行写满宿主磁盘。
- **通知能看出是哪台机器发的**：多台机器共用一个 webhook / 手机推送 / 收件箱时，在
  「通知设置 → 全局告警规则 → 实例名称」填个名字（如 `nas-01`），通知标题就变成
  `restic-web[nas-01]：备份任务成功`；自建 webhook 模板里可用 `{instance}` 占位。
  也可用环境变量 `NOTIFY_INSTANCE_NAME` 兜底（界面优先）。同时修掉了 Webhook 模板页
  「可用占位」提示显示成空串的老问题（现在以常驻清单展示，含 `{instance}`）。
  **注意**：升级后若暂不设置，通知标题会带容器主机名（通常是一串 12 位容器 ID，如
  `restic-web[a1b2c3d4e5f6]：备份任务成功`）——这是回退链最后一档，属预期，填个名字即可消除。

## 升级前必须知道的三件事

1. **无需数据库迁移**。本版 `user_version` 仍为 **13**，未新增迁移。升级只需替换镜像并重建容器，
   **不需要动 `/data` 数据库**。但按部署指南惯例，**首次投产 / 升级前仍建议先备份 `data` 与 `repos`**（两者分开存放）。
2. **仓库密码文件丢失 = 备份永久不可解密**。它独立挂在 `./repos` 卷（`PASSFILE_ROOT=/repos`），
   与 `./data` 分开保管。升级、迁移、清理磁盘时都不要误删该卷。
3. **首启后立即改密**。随机管理员密码只在首次返回一次，数据库只存 SHA-256；改密前不要做业务操作。

## 升级步骤（摘要）

```bash
# ① 备份（data 与 repos 分开存到异地）
cp -a data repos /path/to/backup/

# ② 改 compose 的 image 标签到 1.1.0-restic0.19.1 后重建
docker compose pull && docker compose up -d

# ③ 确认健康
curl -fsS http://127.0.0.1:8000/api/health
```

完整步骤、反代 / TLS / 非 root 档 / 远端后端配置见 [`docs/部署指南.md`](./docs/部署指南.md) §2、§5、§6。

## 回滚

**改回上一个镜像 tag 重建即可**，无需恢复数据库（本版无迁移）：

```yaml
# docker/docker-compose.yml
image: dolphin738/restic-web:<上一个版本>-restic0.19.1
```

```bash
docker compose up -d
```

> 注意：SQLite `user_version` 只升不降。本版未升版本，故可安全回退到旧镜像；
> 若未来某版升了 `user_version`，回退前必须先恢复该版的 `/data` 备份。

## 已知限制

- **TypeScript 停在 6.0.3**（未到 7）：TS 7 是编译器原生重写版，移除了 `./lib/tsc` 导出，
  而 `vue-tsc@3.3.14` 依赖的 `@volar/typescript`（当前最新 2.4.31）peer 仍硬写 `typescript <7`。
  这是上游生态限制，不影响运行时功能；等 volar 支持后再升。
- **网络压缩未启用**：静态资源未开 gzip。内网访问无感；公网 / 慢链路首次加载会偏慢，
  且开启 gzip 需排除 SSE 进度流（`/api/jobs/*/stream`），留待后续版本处理。
- **任务级前后钩子**（C1）为暂缓需求，本版不提供，发布说明不作为该能力的承诺。
