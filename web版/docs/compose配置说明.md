# docker-compose.yml 配置项说明（运维层）

> 配套文件：`web版/docker/docker-compose.yml`。该模板**只写默认生效项**，每一行做什么、默认值、什么时候改、改错的后果、可选覆盖项怎么开，全部集中在本文件。
> 业务配置（仓库、凭据、策略、调度、通知、时区显示）一律在 Web 界面完成（方案 §4.1）；compose 只负责"容器怎么跑"。
> 权威代码：`backend/app/settings.py`、`backend/app/constants.py`、`backend/app/auth/session.py`、`docker/entrypoint.sh`。本文与代码不符时以代码为准，并请回报修订。

## 0. 三条边界（先读）

1. **compose 插值 ≠ 容器环境**：卷串里的 `${SOURCES_DIR:-./sources}` 由"运行 `docker compose` 的宿主 shell 环境"插值，**不是**容器的 `environment`。要改备份源根，改宿主环境或卷串，不要在 `environment:` 里加 `SOURCES_DIR`。
2. **env 覆盖 vs 界面配置**：`LOG_LEVEL`、`DB_BUSY_TIMEOUT_MS` 这类已迁入界面的项，若同时存在 env 与 DB 值，启动期 `sync_env_overrides` 以 env 为准写入 DB 并标 `source='env'`，界面该字段置灰（E07）。**想在界面调，先把 compose 里那一行删掉**。
3. **两类"配置项"别混**：环境变量（`Settings` 字段，如 `PASSFILE_ROOT`）走进程环境；config 表键（如 `retention.site_restore_runs_days`）只存 DB、由界面或 API 设置。原模板曾把 `RETENTION_SITE_RESTORE_*` 写成 env 注释示例，那是错的——见 §2.2 订正。

---

## 1. 模板默认生效项逐项说明

下表对应 `docker-compose.yml` 里**实际生效**的每一行（无注释），按出现顺序。

| 项                                               | 当前值                                        | 作用                                                                                                | 什么时候改                                          | 改错 / 漏掉的后果                                                                                                   | 代码依据                                                              |
| ----------------------------------------------- | ------------------------------------------ | ------------------------------------------------------------------------------------------------- | ---------------------------------------------- | ------------------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------- |
| `image`                                         | `dolphin738/restic-web:1.1.0-restic0.19.1` | 只用已发布镜像；双版本标签 = 应用版本 + restic 版本                                                                  | 升级应用时换 tag；restic 升级要重新构建镜像                    | 指向不存在的 tag → 拉不到镜像；本地自构建产物顶替该名 → 外观与官方镜像难分辨（故构建走叠加文件）                                                        | 部署指南 §2.5 / §6；`docker-compose.build.yml` 头注                      |
| `container_name`                                | `restic-web`                               | 固定容器名，`docker logs restic-web` 等命令依赖它                                                             | 多实例并存时改成不同名（同时改 compose 项目名避免卷冲突）              | 重名 → `docker compose up` 报 name conflict                                                                     | compose 事实项                                                       |
| `user`                                          | `"0:0"`                                    | root 档：entrypoint 自动 `mkdir` + `chown` + `chmod 700`，保证原位恢复能完整还原属主/权限                             | 安全敏感场景改 `"1000:1000"`（非 root 档）                | 属主不对 → SQLite 建库失败，容器起不来（entrypoint 明确报错退出）                                                                  | `docker/entrypoint.sh:47-67`；部署指南 §2.4                            |
| `TZ`                                            | `Asia/Shanghai`                            | 容器时区，影响日志行首时间戳与界面本地时间显示                                                                           | 部署在非东八区时改                                      | 时间戳与宿主/反代日志错位，排障对不上时间                                                                                        | `settings.py:41`                                                  |
| `PORT`                                          | `"8000"`                                   | 容器内 uvicorn 监听端口；与 `ports` 映射右侧必须一致                                                               | 宿主 8000 被占用时改成如 `18000:8000`（只改左侧）             | 与 `ports` 右侧不一致 → 反代/直连都连不上                                                                                  | `settings.py:69`；`entrypoint.sh:8`                                |
| `SSE_HEARTBEAT_SECONDS`                         | `"15"`                                     | SSE 空闲心跳间隔（秒），反代靠它维持长连接                                                                           | 反代 idle timeout 明显小于 15s 时**下调**（如 10）         | 反代先于心跳断开 → 前端误判断流反复重连                                                                                        | `settings.py:92`；`constants.py:307`；部署指南 §5.4                     |
| `RCLONE_CONFIG`                                 | `/etc/rclone/rclone.conf`                  | rclone 配置文件路径，经容器环境 → restic → rclone 子进程原样传递；显式指定以免随运行用户变路径（root `/root`、nonRoot `/home/backup`） | 改 rclone conf 挂载位置时同步改                         | 删掉后 rclone 用 `$HOME/.config/rclone/rclone.conf`，换运行用户即失效；路径与卷不一致 → 读不到配置                                     | `settings.py:60-65`                                               |
| `PASSFILE_ROOT`                                 | `/repos`                                   | 仓库密码文件根目录，实际路径 `<根>/<repo_id>/password`                                                           | **不要单独改**——必须与下方 `./repos:/repos:rw` 成对改       | 只改其一 → 密码文件读不到 → **所有仓库连不上、备份永久不可解密**                                                                        | `settings.py:54-56,182-194`；`entrypoint.sh:11-15,33-45`；部署指南 §2.6 |
| `SITE_BACKUP_OUTPUT_DIR`                        | `/data/site-backups`                       | v1.32 全站「备份」包服务端落盘目录（设置页导出按钮改「备份」后，E85 写此目录、E86 从此下载，只留最新一份）；v1.33 起可由界面 DB 键 `site.backup_output_dir` 覆盖（DB 键优先；本 env 不在 `ENV_KEY_MAP`、不置灰界面）；v1.34 切换该 DB 键时自动把旧目录生成物移动到新目录 | 想改落盘位置：在界面编辑 DB 键；docker 下仅接受 `/data` 或 `/sources` 两个已挂载卷子树（owner 2026-11-21 裁决放宽到 `/sources`），填其他路径报 422；删掉即回落默认 | 指向未挂载路径 → 备份写盘失败；目录内无关文件不会被清理或迁移（只处理本模块生成物）                                                              | `settings.py:112,141-145`；`constants.py:612,615`；架构文档 §4.3 / §5.1 E85-E87；ADR 0005 |
| volumes `${SOURCES_DIR:-./sources}:/sources:rw` | 宿主 `./sources` → 容器 `/sources`             | 备份源根（A0 唯一形态）；`rw` 支持原位恢复，`ro` 只备份与浏览                                                             | 备份源在别处 → 设宿主 `SOURCES_DIR` 或改卷串；只读安全档改尾部 `:ro` | 指向空目录 → 备份"成功"但没数据；UI 填的路径不在该树内 → 报"仓库不存在或未初始化"                                                              | 部署指南 §2.3                                                         |
| volumes `/restore:/restore`                     | 匿名卷 → 容器 `/restore`                        | 恢复目标（时间戳子目录落点）                                                                                    | 一般不动                                           | 恢复模板会自动建，通常不需改                                                                                               | `settings.py:49`                                                  |
| volumes `./rclone:/etc/rclone:rw`               | 宿主目录 → 容器目录                                | rclone **万能后端**配置目录                                                                               | 用 s3/b2 等原生后端可删；用 rclone: 仓库必须留                | **必须目录挂载，不能单文件**：rclone 保存 conf 走临时文件+两次 rename，单文件 bind mount 下写入静默失效且不返回（WSL 真机实测）；路径与 `RCLONE_CONFIG` 需对应 | 部署指南 §4.2；`rclone配置生成工具设计方案.md` §12                               |
| volumes `./data:/data`                          | 宿主目录 → 容器 `/data`                          | SQLite 库 `restic.db`、任务日志 `jobs/`、审计归档 `audit/archive`——**不含仓库密码文件**                              | 一般不动；迁移需整目录搬                                   | 丢失 → 全部元数据（任务/策略/审计）丢失                                                                                       | `settings.py:44,112-136`；部署指南 §7                                  |
| volumes `./repos:/repos:rw`                     | 宿主目录 → 容器 `/repos`                         | **独立密钥卷**：仓库密码文件 + rclone 加密口令 `rclone.pass`，与 `/data` 分开备份/保管；entrypoint 自动建目录并 chown（root 档）    | **不要单独改**——必须与 `PASSFILE_ROOT` 成对改             | 与 `/data` 放一起备份 → "锁 + 钥匙"一起丢；只改其一 → 仓库全连不上                                                                  | `entrypoint.sh:33-58`；部署指南 §2.6                                   |
| volumes `./cache:/cache/restic`                 | 宿主目录 → 容器 `/cache/restic`                  | restic 缓存，务必持久化                                                                                   | 一般不动                                           | 不挂 → 每次备份全量重扫，慢且吃带宽                                                                                          | `settings.py:45`                                                  |
| `ports`                                         | `"8000:8000"`                              | 宿主 → 容器端口映射；生产建议只经反代暴露                                                                            | 宿主端口冲突改左侧；仅本机访问用 `127.0.0.1:8000:8000`         | 直接对外暴露 8000 → 绕过反代 TLS，cookie 无 `Secure`                                                                     | 部署指南 §5                                                           |
| `stop_grace_period`                             | `60s`（Docker 默认 10s）                    | 容器 stop：发 SIGTERM 后等多久再 SIGKILL。应用内 restic 子进程收尾是 SIGTERM → 30s 宽限 → SIGKILL（`job_runner.py:166`），之后还要等后台任务 gather 与关库；60s = 30s 应用宽限 + 30s 余量 | 大快照备份/check 时可上调（如 `120s`）；一般不动                        | **低于 30s 会在应用删锁前强杀进程** → 仓库残留锁 → 后续任务 exit 11（真机 2026-11-22 取证）；设太长（如 5 分钟）会拖慢部署/重启 | `job_runner.py:166,1056-1084`；`main.py:521-526`（lifespan 收尾时序）；本文件 §1 表格 `restart` 行                        |
| `restart`                                       | `unless-stopped`                           | 容器退出自动重启（手动 stop 不重启）                                                                             | 一般不动                                           | 删除后进程退出不再拉起                                                                                                  | compose 事实项                                                       |
| `logging`                                       | `json-file` / `20m` × `5`                  | 日志轮转，单容器约 100MB 封顶                                                                                | 日志量大可调 `max-size`/`max-file`                   | 默认无上限 → 吃满宿主 `/var/lib/docker` → SQLite 写失败                                                                  | 审查报告 2.4                                                          |

### 1.1 密钥与数据分离为什么是"默认且必查"

`PASSFILE_ROOT: /repos` + `./repos:/repos:rw` 是**一对**，共同实现"密钥数据分离"：备份 `/data` 时不会把加密根密钥一起带走。判定逻辑在 `entrypoint.sh:38-45`：仅当 `PASSFILE_ROOT` 位于 `DATA_DIR` 之外时才单列处理（root 档 chown + chmod 700，非 root 档纳入可写性硬检查）。默认的 `/repos` 天然命中，**默认部署即生效**。存量部署升级到本模板须做一次性迁移，见部署指南 §2.6。

---

## 2. 可选覆盖项（模板默认不写；需要时在 `environment:` 加一行）

以下都是**可选**的，删掉即回落默认值。加行前先确认它是"环境变量"还是"config 表键"（见 §0.3）。

### 2.1 已迁入界面的项（env 覆盖优先，界面置灰）

| env 名 | 默认 | 作用 / 何时加 | 界面对应位置 |
| --- | --- | --- | --- |
| `LOG_LEVEL` | `INFO` | 取值 `DEBUG/INFO/WARNING/ERROR/CRITICAL`。容器日志行首固定带 TZ 时间戳。反代/高并发排障时临时提级 | 系统设置-系统-日志级别 |
| `DB_BUSY_TIMEOUT_MS` | `5000` | SQLite 锁等待（毫秒），范围 100–600000。高并发落库或外部工具长读库频繁 `SQLITE_BUSY` 时上调；过大则失败延迟变长 | 系统设置-系统-SQLite 锁等待 |

> 二者同时受 config 表键 `log.level` / `db.busy_timeout_ms` 控制（`constants.py:316-317`），启动期以 env 覆盖写入 DB（`main.py:450-461`）。

### 2.2 全站恢复 / 保留期阈值（settings 字段，env 可设）

| env 名 | 默认 | 作用 / 何时加 |
| --- | --- | --- |
| `SITE_RESTORE_KEEP_COUNT` | `3` | 全站导入回滚点保留份数，导入时按份数裁剪 `/data/site-restore/<stamp>/`，`0` = 不留。数据卷紧张可下调 |
| `SITE_PLAN_WARN_REMAINING_SECONDS` | `120` | plan 倒计时进入"即将过期"提示的剩余秒数 |
| `SITE_PACK_BLOCK_MAX_BYTES` | `4194304`（4 MiB） | v3 包单块明文切分阈值；调大减块数，调小限单块内存峰值 |
| `SITE_BACKUP_OUTPUT_DIR` | `/data/site-backups` | 全站「备份」包落盘目录（模板已显式给出，见 §1 表）；删掉即回落 `<data_dir>/site-backups`。**v1.33 起可在 Web 界面「全站备份与恢复」页编辑 DB 键 `site.backup_output_dir` 覆盖本 env**（界面留空则回落本 env；本 env 不在 `ENV_KEY_MAP`、不触发界面置灰，DB 键优先），写侧按 S1 白名单校验（docker 限 `data_dir` 与 `sources_root`（已挂载持久化卷，默认 `/sources`，v1.36 放宽）子树、host 放开但禁仓库/应用数据/密码文件目录）；**v1.34 切换该 DB 键时自动把旧目录生成物移动到新目录** |

**订正（原 compose 注释有误）**：下面两项是 **config 表键，不是环境变量**——写进 `environment:` 不会生效。请在 Web 界面「系统设置-存储与清理」设置，或走 config API：

| config 键 | 默认 | 作用 |
| --- | --- | --- |
| `retention.site_restore_runs_days` | `90` | 全站恢复作业行保留天数 |
| `retention.site_restore_points_days` | `30` | 恢复点目录保留天数（与 `SITE_RESTORE_KEEP_COUNT` 取并集保留） |

依据：`constants.py:485-488`、`maintenance.py:324-328`、`retention.py:560-584`。原模板以 `#RETENTION_SITE_RESTORE_RUNS_DAYS: "90"` 形式给出，属口径错误，本次已从 compose 移除并在此更正。

### 2.3 反代 / TLS 配套项（1.4 必查，原模板缺失）

| env 名 | 默认 | 作用 / 何时加 | 代码依据 |
| --- | --- | --- | --- |
| `TRUST_PROXY` | `false` | **反代终结 HTTPS 时必须置 `true`**：信任 `X-Forwarded-Proto`/`X-Forwarded-For`，cookie 的 `Secure` 据此判定，登录限流按真实客户端 IP 计 | `settings.py:72`；`auth/session.py:47-58`；`auth/service.py:67-69`；部署指南 §5.4 |
| `FORCE_HTTPS` | `false` | 无法透传 `X-Forwarded-Proto` 时，直接强制 cookie `Secure`；Cookie 判定中 `force_https` 优先于 `trust_proxy` 分支 | `auth/session.py:52-58` |

> 二者都不配且应用只经 HTTP 访问 → cookie 无 `Secure`，会话可被明文劫持。二选一按需启用（通常 `trust_proxy=true` 更合适）。

### 2.4 运行用户 / 云凭据 / 按需挂载

| 项 | 默认 | 作用 / 何时加 |
| --- | --- | --- |
| `PUID` / `PGID` | `0` / `0` | 非 root 档（`user: "1000:1000"`）时 entrypoint chown 的目标 uid/gid；root 档无需设置。改非 root 档前须在宿主机 `chown -R 1000:1000 ./data ./cache ./repos` |
| `AWS_ACCESS_KEY_ID` 等 | 空 | GitOps / secret 注入式部署时覆盖界面凭据（优先于 UI 值）；默认在 Web 界面配置即可，不要硬编码进 compose |
| `- /mnt/backup/restic-repo:/repo` | 不开 | **仅"本地路径仓库"需要**：restic 跑在容器内只认容器路径，UI 仓库地址填 `/repo`（或子目录），首次先跑 init。对象存储后端可整行不加 |
| `- ./ssh/id_ed25519:/root/.ssh/id_ed25519:ro`<br>`- ./ssh/known_hosts:/root/.ssh/known_hosts:ro` | 不开 | **仅 sftp 后端需要**：私钥 0600 且属主匹配运行用户（root 档挂 `/root/.ssh`，nonRoot 档 `/home/backup/.ssh`）；known_hosts 预先 `ssh-keyscan` 生成，否则首次 host key 确认非交互失败 |

### 2.5 通知来源实例名（多台机器共用一个渠道时必配，2026-11-20）

| env 名 | 默认 | 作用 / 何时加 |
| --- | --- | --- |
| `NOTIFY_INSTANCE_NAME` | 空（回落到主机名） | 通知标题与正文里的来源标识，如 `nas-01`。多台机器推同一个 webhook / 同一部手机 / 同一个收件箱时，不设就分不清是哪台发的 |

- **优先级：界面 > env > 主机名**。界面「通知设置-全局告警规则-实例名称」（config 键 `notify.instance_name`）优先；界面留空才读 `NOTIFY_INSTANCE_NAME`；两者都空回落到容器主机名（通常是容器 ID，**重建会变**，别当长期标识）。
- 与 §2.1 的区别：那里 env **覆盖**界面并置灰输入；这里**界面优先**、env 只兜底（`resolve_instance_name()` 的固定顺序，暂不支持 env 反压界面）。
- **自建 webhook 模板**可用占位 `{instance}`，例：`{"text": "[{instance}] {status}：{file_count} 文件"}`。该标签不是凭据，`redact` 开启时仍发真实值（其余敏感变量照旧清空）。
- 验证：通知页点「发送测试」，标题应形如 `restic-web[nas-01]：备份任务成功`。详见《部署指南.md》§7.2。
- 依据：`backend/app/constants.py:375-379`、`backend/app/services/notifier.py:129-153`、架构 §5.1 E23。

---

## 3. 上线前配置核对清单（对应发布审查报告 §1.4）

> 真实环境的打勾须由部署方在上线的宿主机上完成——本清单把"查什么、怎么判"固化下来，逐条勾完再上线。
> 检查命令在**部署目录**（compose 文件所在目录）执行，`restic-web` 为默认容器名。

| ✓ | 核对项 | 判定方法 | 配错的后果 |
| --- | --- | --- | --- |
| ☐ | `PASSFILE_ROOT: /repos` 与 `./repos:/repos:rw` **同时存在** | `grep -nE 'PASSFILE_ROOT\|/repos:/repos' docker-compose.yml` 应同时命中；`docker compose exec restic-web ls -l /repos/default/password` 能读到文件 | 只改其一 → 密码文件读不到 → **所有仓库连不上** |
| ☐ | `SOURCES_DIR` 指向真实备份源（非默认空 `./sources`） | `echo ${SOURCES_DIR:-<未设置>}` 与 `docker compose exec restic-web ls -la /sources` 确认有真实数据 | 空目录 → 备份"成功"但没数据 |
| ☐ | 反代终结 HTTPS，且 `trust_proxy=true`（或 `force_https=true`）已加进 `environment:` | 登录成功后浏览器 cookie 带 `Secure`；`curl -kI https://<域名>/api/health` 正常；真实 IP 来源下连续 6 次错误密码触发限流 | cookie 无 `Secure` → 会话可被明文劫持；限流按反代 IP 计形同虚设 |
| ☐ | 用户档与属主一致：root 档保持 `"0:0"`；nonRoot 档 `user: "1000:1000"` 且宿主机已 `chown -R 1000:1000 ./data ./cache ./repos` | `docker compose exec restic-web id`；`ls -ld data cache repos` 属主匹配 | 属主错 → SQLite 建库失败，容器起不来（entrypoint 报错退出） |
| ☐ | 本地路径仓库另挂 `/repo`（若用本地路径仓库） | `docker compose exec restic-web ls -ld /repo` 存在且为预期目录；UI 仓库地址填容器内路径 | 未挂 → UI 填宿主机路径报"仓库不存在或未初始化" |
| ☐ | rclone 后端为**目录挂载** `./rclone:/etc/rclone:rw`（若用 rclone: 仓库）；非单文件挂载 | `docker compose exec restic-web sh -c 'test -d /etc/rclone && echo DIR_OK'`；UI 里建/改 remote 后 `docker compose exec restic-web cat /etc/rclone/rclone.conf` 能看到写入 | 单文件挂载 → rclone 配置写入静默失效，UI 操作看着成功实则不落盘 |
| ☐ | 首启后立即改密；确认日志无明文口令 | 首启随机密码只返回一次，先改密再做业务；`docker logs restic-web \| grep -i password` 无明文 | 随机口令经日志/反代 access log 留存 → 管理员口令泄漏 |
| ☐ | `stop_grace_period: 60s` 未被下调 | `grep -n stop_grace_period docker-compose.yml` 命中且 ≥ `30s`（应用内 restic 宽限值） | 低于 30s：容器在应用删锁前强杀 → 仓库残留锁 → 后续任务 exit 11 |

---

## 4. 相关文档

- 部署全流程、反代配置、升级回滚、灾难恢复：`部署指南.md`（§2.2 / §2.4 / §2.6 / §4.2 / §5.4 / §6）
- 三条版本线与发布 SOP：`依赖升级指南.md`
- 面向使用者的一页说明：`../RELEASE_NOTES.md`
