# 全站数据备份与恢复设计方案（v1，A 级 + B 级）——已归档

> **状态：已被取代（superseded，2026-11-11 W12 归档）**。本文件是《全站数据备份与恢复设计方案》v1.5 的**A/B 级正文原样搬迁件**：§0–§9 设计结论与 §10.1–§10.8 实施记录**逐字未改**（含文首附记一至十八的原始判断）。
> **取代者**：`docs/全站数据备份与恢复设计方案.md` **v2.0**（恢复单元 + 包格式 v3 + 三阶段 packs/plan/apply + 恢复点回滚）。
> **为什么整篇归档而不是就地改写**：v2 是**第二代整体替换**（ADR 0004，accepted 2026-11-10），恢复了「域（恢复单元）」而非「段 + 条目」，且包格式从 v2 单载荷升到 v3 块级信封——两套语义无法在同一篇里共存而不误导读者；按《文档管理规范》§3「结论被上位文档吸收 → 移入 `docs/archive/`」，正文原样保留供追溯，现行方案只留 v2。
> **阅读指引**：查 v1 的段级/条目级语义、A 级 W1–W6 落地证据、§6.4 七条验收旧口径 → 看本文件；查现行怎么做（端点、错误码、恢复点、崩溃收敛）→ 看 v2.0。
> **不要再按本文件实施**。凡本文件与 v2.0 冲突处以 v2.0 为准（逐条取代清单见 v2.0 的「§1 与 v1 的关系」）。
> **内部引用提示**：正文里指向「§10.9」的段落，其内容已随 v2 迁入现行方案；本文只保留到 §10.8 为止。

---

## 0. 结论先行

**既有「配置迁移」（批次 E，`services/config_transfer.py` + `routers/ops.py` 的 `POST /api/config/export|import`）不能满足本需求**，必须新增独立通道并由其取代。三条硬理由：

1. **它明确不搬仓库密码文件**（`docs/archive/配置迁移导入导出说明-2026-10-22.md:43`；该文档已于 2026-11-08 归档，引用仅作历史取证）。而本项目的 **restic 仓库密码就存在该文件里**——`services/restic.py:392` 把 `RESTIC_PASSWORD_FILE` 指向 `settings.passfile_path(repo_id)`；且该文件同时是 `enc:v2:` 凭据的**密钥源**（`services/crypto.py:145-179` 用密码文件内容经 HKDF-SHA256 派生密钥）。少了它，新机既打不开 restic 仓库，也解不开库里的加密凭据——**不是「配置不全」，是「恢复不了」**。
2. 它只搬 `behavior.* / notify.* / cred.*` 三族配置键，`timezone`、`log.level`、`db.busy_timeout_ms`、`schedule.*`、`dump.*`、`retention.*`、`metrics.token`、`security.cred_encryption` 等**全部不进包**（`config_transfer.py:65-66`）。
3. 它的导入是 **merge 语义**（仓按 id、任务按 `(repo_id, name)` 匹配，默认跳过冲突），并把任务 `id/tag` 剔除。全站恢复是**整机替换**语义，且**必须保留任务 id**——restic 快照上打的是 `task-<id>` tag（`task_repo.py:302-305`），换 id 会让 `forget --tag` 的集合算错、历史快照变孤儿。

**范围**：本功能只备份 **本 Web 应用自身的配置与设置类数据**，**明确排除 restic 产生的备份数据**（仓库、快照、索引、缓存）。

### 0.1 假设（已固化为方案前提）

| # | 假设 | 依据 |
|---|---|---|
| A1 | 技术栈 = 仓库现状：FastAPI + aiosqlite（单写连接 WAL）/ Vue 3.5 + Vite + Naive UI / pyca-cryptography | 读代码所得，非猜测；用户原任务书「技术栈：待补充」据此固化 |
| A2 | 目标机是「干净实例」（可起容器并完成首启）再导入；不支持「无后端裸文件还原」 | 验收标准「干净环境导入后应用可正常运行」 |
| A3 | 恢复语义 = **整机替换（replace）**，不提供合并 | 合并会把两台机器的 admin/repos/任务混在一起，语义无法定义 |
| A4 | 包内携带 restic 仓库密码文件内容 | 否则无法达成「整机恢复」，见上 |
| A5 | `jobs` / `audit_logs` / 任务日志 / dump 产物 / restic 仓库数据 / 缓存**不进包** | 换机无意义 + 用户明确排除 restic 数据 |
| A6 | 导入后**保留任务 id**（与配置迁移包相反） | `task-<id>` tag 契约，见上 |

### 0.2 owner 六项裁决（2026-11-04，均已收敛）

| # | 议题 | 裁决 | 落点 |
|---|---|---|---|
| D1 | `rclone.conf` 是否纳入 | **纳入**（可选勾选、默认勾上；含 OAuth token，UI 明写风险）。**v1.5**：v1.17 起 conf 可能处于 rclone 自身加密态，D1 的前提由 Q2 补齐（§1.2-8 口令随包） | §1.2-6 / §1.2-8 / §2.3 / §3.3 / §4.5 |
| D2 | `repo_tombstones` 是否纳入 | **不纳入**（通俗说明见 §1.4：它是「死亡证明」，无恢复能力） | §1.3 / §1.4 |
| D3 | 导入是否强制「无活跃作业」 | **强制**（`JobRepo.list_active()` 非空 → 409 `JOB_CONFLICT`；不提供「强杀后导入」） | §1.5 / §4.3 / §4.7 |
| D4 | 回滚点保留份数 | **保留最近 3 份**（`settings.site_restore_keep_count = 3`，可调阈值，不裸写在业务逻辑） | §4.5 / §6.1 |
| D5 | 与既有「配置迁移」的关系 | **取代**（非并存），相关代码与文档在阶段 ② 同批退役 | §7 |
| D6 | 是否兼容旧包 / 退役节奏 | **不兼容旧包**（owner 确认无存量）、**阶段 ② 上线即删**，无迁移窗口、无 deprecated 端点、无兼容适配器 | §2.4 / §4.7 / §7.1 / §7.2 |

### 0.3 v1.5 追加裁决（owner 2026-11-06，Q1–Q7）

触发：v1.4 定稿后的 11-05～11-06 提交引入 rclone conf 落盘加密（v1.17）与密钥/数据分离布局，**D1 的前提被改写**（conf 不再恒为明文）。逐条核对结论见 §9。

| # | 议题 | 裁决 | 落点 |
|---|---|---|---|
| Q1 | 本轮交付形态 | **直接出 v1.5**（事实校准 + 已裁决的设计补充一次落进文档） | 全文 |
| Q2 | conf 加密态怎么进包 | **`rclone.pass` 随包**（源机 conf 已加密时必需），导入写回并**进程内重建 `RCLONE_PASSWORD_COMMAND`**；同时 §4.3 新增「两侧加密态必须一致」硬校验 | §1.2-8 / §1.6-5 / §2.3 / §3.3-6 / §4.3-6 / §4.5 / §4.6 / §6.4-6 |
| Q3 | 单任务包导入通路 | **保留 `POST /api/config/import` 但收窄为只接受 `kind=backup-task`**，删全量支路 | §7.3 |
| Q4 | 行号锚点策略 | **符号名为主、行号为辅**，文首声明行号不单独修订 | 文首 / 全文引用 |
| Q5 | 逃生备份 `conf-backup.conf` | **不随包**，写进 §1.3 排除清单（包内 conf + 口令齐备时目标机可自行重建；明文 conf 入包会破坏 §2.1） | §1.3 |
| Q6 | 导入后口令通道 | **进程内重建 env**，§4.6 结论维持「无需重启容器」，依据从「子进程重读 conf」改为「重建 env + 子进程重读 conf」 | §4.6 |
| Q7 | 连带修别的文档吗 | **本轮一并补齐** `docs/架构设计文档.md` §5.0 与 `docs/代码审查规范.md` §3.2 的登记欠账，但**按独立提交处理**，不与本方案混在一个 diff | §5.3 前置欠账 + 独立提交 |

---

## 1. 数据范围

### 1.1 结论

纳入 = `/data/restic.db` 中**五张表的逻辑内容** + `<passfile_root>/<repo_id>/password` **全部文件** + （可选）`rclone.conf` + 其形态表 + （条件性）**rclone conf 加密口令** `<passfile_root>/rclone.pass`。排除 = 全部 restic 仓库/快照/缓存/源目录，以及全部运行期与历史数据。

**不备份 SQLite 物理文件**：只搬逻辑行。理由——① 物理文件会连带 `jobs`/`audit_logs`/`sessions` 与 `-wal/-shm` 一起走；② 目标机的 schema 版本由本机迁移器决定，跨版本靠列映射（§2.4），不靠二进制兼容。

### 1.2 纳入清单（逐项给存储位置）

| # | 数据项 | 存储位置 | 为什么必须带 |
|---|---|---|---|
| 1 | `config` 全部键值 | `restic.db` / `config(key,value,source,updated_at)` | 系统设置（`timezone`、`log.level`、`db.busy_timeout_ms`、`schedule.cron_default|jitter`）、`behavior.*`、`notify.*`、`dump.*`、`retention.*`、`metrics.token`（库内已是 SHA-256 硬哈希）、`security.cred_encryption`、`cred.<repo_id>.*` 云后端凭据 |
| 2 | `repos` 全部行 | `restic.db`（0002 + 0003 + 0009 扩列） | 仓库身份 `id/name/url/host_tag` + `url_source/host_tag_source` + `created_at/deleted_at`。`id` 同时是 `cred.<id>.*` 命名空间与密码文件目录名，**必须原样保留** |
| 3 | `backup_tasks` 全部行 | `restic.db`（0002/0004/0005/0006/0007 扩列；v1.5 补 0005） | 任务即策略：源、排除、`keep_*`/`keep_within*`/`keep_tags`、cron、压缩、限速、`mirror_repo_ids`、重试预算 |
| 4 | `admin_account` 单行 | `restic.db`（恒 `id=1`） | 登录口令哈希（argon2，跨机可校验）、`must_change` |
| 5 | **仓库密码文件** | `<passfile_root>/<repo_id>/password`。`passfile_root` 口径分两层：**代码默认** `/data/repos`（`settings.py` 的 `passfile_root` 字段），**容器默认** `/repos`（`docker/docker-compose.yml` 的 `PASSFILE_ROOT`，v1.17「密钥/数据分离」起为默认布局，另挂 `./repos:/repos:rw`）。生效值一律经 `settings.passfile_path(repo_id)` 取，**不写字面量**（S1） | **restic 仓库密码**（`restic.py:392`）+ **凭据加密密钥源**（`crypto.py:145-179`）。缺一即全站不可用 |
| 6 | `rclone.conf`（可选，默认勾上） | 生效路径 = `services/rclone.py::resolve_conf_path(settings)`：`settings.rclone_config`（容器档 `RCLONE_CONFIG=/etc/rclone/rclone.conf`，`docker/docker-compose.yml:42`；**挂载点** `./rclone:/etc/rclone:rw` 在同文件 `:92`，v1.4 误引 `:83`——那是注释行）→ 未设置时回落 `$HOME/.config/rclone/rclone.conf` | `rclone:` 后端仓库的唯一可达性来源。**宿主机挂载文件**，不在 `/data` 内。**v1.17 起有两种形态**：明文（含 OAuth refresh_token 与 `rclone obscure` 混淆密码 = 等价凭据）或 **rclone 自身加密态**（`rclone config encryption set`，常量 `constants.py::RCLONE_CONF_ENCRYPTED_MARKERS`、判定 `services/rclone.py::conf_encrypted`）——后者**必须与 #8 同进同出**，否则目标机拿到密文 conf 打不开 |
| 7 | `rclone_credential_forms` | `restic.db`（0008 建表 `:22-29`，值哈希列 `value_sha256`；v1.4 误引 `:10-13`，那是文件头注释） | 记录「conf 里哪些值落过 `--obscure`」，靠 `value_sha256` 与 conf 现值绑定。**只搬 conf 不搬它** → 形态判「未知」，改密码时会被就地转换跳过；反之亦然。故与 #6 同进同出 |
| 8 | **rclone conf 加密口令**（**Q2 裁决，条件性**） | `<passfile_root>/rclone.pass`（明文 32 位口令，`services/rclone_crypto.py::RcloneCryptoService._pass_path`；容器档即 `/repos/rclone.pass`） | **仅当 #6 处于加密态时必需**：`RCLONE_PASSWORD_COMMAND` 由启动自检从该文件读出口令喂给 rclone（`main.py` 的启动自检段），文件缺失即**全部 `rclone:` 远端不可达**（`RCLONE_CONF_LOCKED` 文案「请恢复 /repos/rclone.pass 配置口令」）。**不随包 = 目标机导入成功但事后不可用**，且导入过程不报任何错——本项正是为此而设。conf 为明文态时本项为空、`included=false` |

### 1.3 明确排除清单

| 排除项 | 位置 | 理由 |
|---|---|---|
| restic 仓库数据（objects/snapshots/index/keys） | `/repo`、`rclone:` 远端、s3/b2 | 用户明确排除；数据在 restic 仓库里，新机指向同一存储即可见 |
| restic 缓存 | `/cache/restic` | 纯派生，导入重建 |
| 备份源 / 恢复目标 | `/sources`、`/restore` | 是**被备份的数据**，不是应用配置 |
| `jobs` 表 + `/data/jobs/<id>.log` | `restic.db`、`data_dir/jobs/` | 每机独立执行历史（但见 §4.4：因外键约束，replace 时连带清空，**不导出**） |
| `audit_logs` | `restic.db` | S6 append-only + 每机独立留痕（导入动作本身会在目标机记一条） |
| `sessions` | `restic.db` | 会话 token 是 bearer 秘密、绑定旧机；导入后强制重登（§4.6） |
| dump 产物 | `data_dir/dump/` | 被备份的**数据产物** |
| 审计归档 | `data_dir/audit/archive/*.jsonl.gz` | 属审计历史（R-020） |
| `rclone_config_archives` | `restic.db`（0009） | 迁移注释已定性「等价于凭据，**排除在配置导出之外**」（`0009_repo_archive.sql:19`） |
| `repo_tombstones` | `restic.db`（0009） | **owner 裁决 D2：不纳入**，理由见 §1.4 |
| `policies` 表 | `restic.db`（0001） | Q1 选删后代码面已无消费点，属死表 |
| compose / env / ssh 私钥 / TLS 证书文件 | 宿主机 | 部署事实；仅把**非敏感部署项**写进 `source.deploy_env` 作提示，**不参与恢复**（§2.3） |
| **`conf-backup.conf`（rclone 明文 conf 滚动备份）** | `<passfile_root>/conf-backup.conf`（同名历史备份 `conf-backup-*.conf`） | **Q5 裁决：不纳入**。它是启用 conf 加密前写下的**明文** conf（`services/rclone_crypto.py::_write_escape_backup`），塞进包内会成为加密载荷里唯一的明文 conf，破坏 §2.1「除四个头字段外全部加密」的自立纪律；且包内已有 `conf_b64` + #8 口令，目标机导入后**可自行重建**该备份。代价明示：源机销毁后该逃生备份随之消失（源机存活时它仍在源机上） |
| `server.tls_cert` / `server.tls_key` | `config` 键 | **已废弃（2026-11-04 删除内置 TLS）**：`main.py` 的 `def main()`（v1.4 误引 `:540-555`，那是 `_register_exception_handlers`；纯 HTTP 证据在 docstring「以纯 HTTP 启动，HTTPS 由反向代理终结」与 `uvicorn.run` 处）恒纯 HTTP，HTTPS 仅由反向代理终结（`docs/架构设计文档.md:346`）。存量值随 `config` 全表带走但不再被读取，**无「重启才生效」语义** |

### 1.4 `repo_tombstones` 通俗说明（D2 的依据）

**一句话：它是「死亡证明」——记录「这个仓库曾经存在过、已经没了」，但不含任何能把它救回来的东西**（不存密码、不存凭据、不存数据）。

> 类比：你家有个车库（restic 仓库）。不想要了，先**封起来**（= `repos.deleted_at` 置位，叫「归档」，30 天内可一键解封）。封存到期后车库拆掉、**车也一起没了**（密码文件 + 凭据被清）。车库没了，账本上仍留一行：「B2026 号车库，2026-10-01 建，2026-11-05 拆，当时停了 12 辆车」——**这一行就是墓碑**。它只让你知道「这儿曾经有过什么」，不能把车找回来。

表结构见 `0009_repo_archive.sql:30-39`：`repo_id/name/type/url_display/archived_at/snapshot_count/data_destroyed/released_at`——全是元数据，无密钥。

**不纳入的三条理由**：① 无恢复价值（不含密码/凭据/数据）；② 会制造假信息（新机没见过这个仓库却被记成「已销毁」，污染归档页）；③ 包内已有真信息——`repos.deleted_at` 已纳入（§1.2-2），墓碑是它的下游衍生物。

> 出处：`0009_repo_archive.sql:4`「**记录会过期，数据永不自动删**」——墓碑属于「记录」，不属于「数据」。

### 1.5 「无活跃作业」的定义（D3 的依据）

**结论：`jobs` 表里不存在 `status` 为 `running` 或 `pending` 的行。** 定义在 `constants.py:26`（`ACTIVE_JOB_STATUSES = ("running", "pending")`），判据接口 `JobRepo.list_active(repo_id=None)`（`job_repo.py:68-85`，`None` = 不限仓库）。

通俗讲：**当前没有正在跑或正排着队的 restic 操作**——backup / restore / forget / check / unlock / init / dump / prune / repair / recover / copy。

**为什么必须卡**：

| 导入动作 | 若此刻有 backup 在跑 |
|---|---|
| 覆写 `<passfile_root>/<repo>/password` | 子进程的 `RESTIC_PASSWORD_FILE` 指向它，密码中途换掉 → 该次备份收尾 `Fatal: wrong password`，已传数据块成孤儿 |
| `DELETE FROM jobs` + `DELETE FROM backup_tasks` | 作业行被删但子进程还活着 → 写终态找不到行，SSE 推不动，日志变无主孤儿 |

`pending` 也算活跃：调度器随时会把它拉起来，同样被撞。

**代价**：用户须先等作业结束或到任务页取消。故 `inspect` 报告（§4.2）要**列出当前活跃作业**（任务名 + 类型 + 开始时间）并给「去任务页取消」入口。

### 1.6 关键陷阱（实现必须处理）

1. **`source='env'` 不能原样搬**：源机由 `AWS_*` / `RESTIC_REPOSITORY` / `LOG_LEVEL` 覆盖的键在库里是 `source='env'`（`env_sync.py:47-71`）。新机若无该 env，启动期 `sync_env_overrides` 会**删除**这些键（`env_sync.py:191-195`）→ 静默丢配置。**导入一律归一为 `source='ui'`**，`repos.url_source/host_tag_source` 同理，并在报告中列出被归一的键。
2. **凭据密文不跨机搬**：`enc:v2:` 由旧机密码文件派生。**解密后的载荷内**一律存**明文**（载荷本身经 §2.2 的 AES-256-GCM 加密），导入时按目标机 `ConfigRepo` 的写侧加密重新落库（`config_repo.py:239-245`）。
3. **任务 id 必须保留**（与 `config_transfer.task_values_from_pack` 的剔除策略相反）：`task-<id>` 是 restic 快照 tag（`task_repo.py:302-305`）。
4. **导出不完整的包最危险**：任一在用仓库的密码文件缺失/不可读 → **拒绝导出**（fail-closed，§3.3）。
5. **rclone conf 加密态必须与口令同进同出**（v1.5 新增）：conf 可能处于 rclone 自身加密态（判定 `services/rclone.py::conf_encrypted`，零子进程）。**只搬 conf 不搬口令** → 目标机所有 `rclone:` 远端不可达且**导入不报错**（启动自检发现 conf 已加密但 `rclone.pass` 缺失，只记 `RCLONE_CONF_LOCKED` 文案）——这是本方案里唯一「导入成功、事后静默不可用」的路径，故 §1.2-8 与 #6 强绑定。反之，目标机**原本加密**而包内 conf 是明文：写回后 conf 变明文、而 `RCLONE_PASSWORD_COMMAND` 仍指向旧口令文件 → `rclone` 会因「口令给了但 conf 未加密」而行为不明（无对应分支，代码不覆盖）。**导入必须在 §4.3 第 6 步硬校验两侧加密态一致**（不一致即拒），这是 Q2 的一部分，不是可选加固。
6. **`RESTIC_PASSWORD_FILE` 全局覆盖**：`settings.passfile_path()` 会把所有仓库指向同一个文件（`settings.py:156-179`）。包内按 `repo_id` 记录逻辑键 + 内容 + sha256，**与路径解耦**；导入写到目标机自己的 `passfile_path(repo_id)`；目标机也设了覆盖时写到该路径并提示「全局共用模式」。

---

## 2. 文件格式

### 2.1 结论

> **〔2026-11-10 已被 §10.9.3 取代〕** v3 = manifest（明文）+ N 个独立加密块 + envelope；七键外层 / 11 键载荷 / `_SUPPORTED_VERSIONS={2}` 均为历史，本节与 §2.2–§2.4 保留作历史。v3 的识别点与旧包拒绝路径见 §10.9.3 末段。

单文件 JSON：**最小明文头 + 一个 AES-256-GCM 加密载荷**。不做压缩、不做「明文段 + 加密段」双层——全站包头部以下**全部内容**都敏感（含仓库密码、admin 哈希、全部凭据、rclone conf）。头部用 **AAD 绑定**，篡改 `version` 即 GCM 校验失败。

### 2.2 外层结构

```jsonc
{
  "format":      "restic-web-site-backup",   // 与旧配置迁移包 "restic-web-config-export" 区分
  "version":     1,                          // 〔A 级 W1 校准〕现行代码为 2（v1 全站包明确拒绝）
  "created_at":  "2026-11-04T02:11:07Z",
  "partial":     false,                      // 〔A 级 W1 校准〕新增：是否半包（与 sections 一并纳入 AAD）
  "sections":    ["repos","tasks","config","passfiles","rclone","admin"],  // 〔A 级 W1 校准〕新增：随包业务段
  "encryption": {
    "algo": "PBKDF2-HMAC-SHA256",
    "iterations": 600000,                    // 与 pack_crypto.PBKDF2_ITERATIONS 同值
    "salt": "<b64 16B>",
    "cipher": "AES-256-GCM",
    "aad":  "<canonical-json-of-header-minus-aad>"
  },
  "payload": "<b64(nonce[12] || ciphertext||tag)>"
}
```

- **不压缩**：内容 KB 级（若干仓库 + 任务 + 配置 + 每仓 ~32 字节密码文件 + 一个 conf），gzip 无收益，反多一层解析面。若未来纳入审计归档，升 `version=2` 再引入。
- **加密强制**：不提供「无口令导出」。包内含 restic 仓库密码 = 整个备份数据的万能钥匙。口令下限 `pack_crypto.PASSWORD_MIN_LENGTH = 10`（**W1 已落地**：常量随加解密原语一同从 `config_transfer` 迁入 `services/pack_crypto.py`，旧模块以别名引用，值不变）。

> **〔A 级 W1 校准〕** 上图保留 v1 五键形态作历史对照；现行 `PACK_VERSION = 2`、`_SUPPORTED_VERSIONS = {2}`，外层为**七键**（含 `partial` / `sections`），两者一并纳入 AAD 认证（Q21），改标签即解不开；v1 全站包明确拒绝、不写兼容层（Q5）。载荷仍 **11 键不拆段**（Q22），§2.3 / §6.4-1 的十一键不变式不受影响。

### 2.3 载荷结构（解密后）

> **〔A 级 W1–W2 校准〕** 下图**逐键不变**（Q22：不拆段、不新增第 12 个顶层键，`cred.*` 仍随 `config` 整段）。段选择落在**包外层头**（§2.2）+ 载荷内「未勾段空壳化」（`[]` / `None` / `included:false`）， eleven keys 保持；`passfiles` 与 `repos` 口径对齐（含归档仓库、缺失 fail-closed，Q17/Q23）。

```jsonc
{
  "schema_version": 10,
  "app_version": "1.0.0",
  "created_at":  "2026-11-04T02:11:07Z",
  "source": {
    "deploy_mode": "docker",
    "deploy_env": { "TZ": "Asia/Shanghai", "DEPLOY_MODE": "auto", "RCLONE_CONFIG": "/etc/rclone/rclone.conf" },
    "normalized_env_keys": []               // §1.6-1：被归一化的 config 键，仅供导入报告回显
  },
  "admin":  { "password_hash": "$argon2id$...", "must_change": 0 },
  "repos": [{
    "id": "default", "name": "默认仓库", "url": "/repo", "host_tag": null,
    "url_source": "ui", "host_tag_source": "ui",
    "created_at": "2026-10-01T00:00:00Z", "deleted_at": null
  }],
  "tasks": [{
    "id": 7, "repo_id": "default", "name": "整机每日", "tag": "task-7",
    "sources": ["/sources"], "excludes": [], "cron": "0 3 * * *",
    "keep_daily": 7, "keep_within": "1y", "keep_tags": [], "mirror_repo_ids": [],
    "...": "其余列见 task_repo._COLUMNS（模块级常量，task_repo.py:26）"
  }],
  "config": [
    {"key": "timezone", "value": "Asia/Shanghai", "source": "ui"},
    {"key": "cred.default.aws_secret_access_key", "value": "…", "source": "ui"}
  ],
  "passfiles": [
    {"repo_id": "default", "content_b64": "…", "sha256": "…", "mtime_ns": 1762300000000000000}
  ],
  "rclone": {
    "included": true,
    "conf_path_hint": "/etc/rclone/rclone.conf",
    "conf_sha256": "…",
    "conf_b64": "…",
    "conf_encrypted": false,          // v1.5：conf 是否处于 rclone 自身加密态（services/rclone.py::conf_encrypted）
    "has_crypt_section": false,
    "forms": [{"remote": "gdrive", "field": "password", "obscured": 1, "value_sha256": "…", "updated_at": "…"}],
    "pass": {                          // v1.5：Q2 裁决——conf 加密口令（<passfile_root>/rclone.pass）
      "included": false,               // 仅当 conf_encrypted=true 且源机口令文件可读时为 true
      "content_b64": "…",              // 32 位明文口令，随载荷整体加密
      "sha256": "…",
      "mtime_ns": 1762300000000000000
    }
  },
  "warnings": ["config 键 log.level 在源机由 env 覆盖，导入后归一为界面值"]
}
```

### 2.4 版本与跨版本兼容策略

结论：**两个版本号分离**——`version`（包结构）与 `schema_version`（DB 结构）。导入接受集合而非严格相等（沿用 `config_transfer._SUPPORTED_PACK_VERSIONS` 的「集合而非相等」口径；该常量当前为 `frozenset({1, 2})`（`config_transfer.py:48`），v1.4 引的 `:46-48` 是上下文行区间。**注意本方案的 `version` 独立于该常量**：`_SUPPORTED_PACK_VERSIONS` 管的是旧配置迁移包的 `version`，全站包用自己的 `_SUPPORTED_VERSIONS`。

> **〔A 级 W1 校准〕** 全站包 `_SUPPORTED_VERSIONS = frozenset({2})`、`PACK_VERSION = 2`（D7/Q5）：v1 全站包**明确拒绝**、不写兼容适配层；下表 `version` 行的 `{1}` 为 v1 时期口径，现行以 `{2}` 为准。E36b 单任务配置包 `restic-web-config-export` 的 `{1,2}` 兼容集合不受影响（Q6）。

当前 `schema_version` 目标值 = **10**（迁移 `0001`–`0010`，`PRAGMA user_version = 10` 见 `0010_drop_dead_task_columns.sql:21`）。

| 情形 | 处理 |
|---|---|
| `format` 不符 | 422 `SITE_PACK_INVALID`；若 `format == "restic-web-config-export"` → 提示「这是旧版配置迁移文件，本功能不支持；请在原机用本功能重新导出全站备份包」（**D6：不兼容旧包**） |
| `version` 不在 `{1}` | 422 `SITE_PACK_INVALID`，message 带「请升级应用」/「请用新版导出」。**〔A 级 W1 校准〕** 现行集合为 `{2}`；`version=1` 的全站包按 D7/Q5 明确拒绝并指路重新导出 |
| `schema_version > 当前` | 422 `SITE_SCHEMA_UNSUPPORTED`（**前置拒绝**：不写入；`schema_version` 本身位于加密载荷内（§2.3），故须先经 §4.3 第 3 步 GCM 解密才能读到——「不解密」在物理上不成立，按 §4.3 表序第 5 步判定，**解密后、任何写入之前**拒绝） |
| `schema_version < 当前` | 允许，走**列映射表**：多余列丢弃并记 warning，缺失列取 `task_repo._SEED_DEFAULTS` / NULL（**模块级常量**，非类属性，`task_repo.py:43`；v1.4 误记为 `TaskRepo._SEED_DEFAULTS`）；`warnings` 进导入报告 |
| 载荷缺字段 / 类型非法 | 422 `SITE_PACK_INVALID`（结构严格校验，不猜） |

`app_version` 与 `source.deploy_env` 仅供诊断展示，不参与任何校验或恢复；`source.normalized_env_keys`（来源 `services/site_backup.py::_normalize_env_source`，§1.6-1 / §4.2）**仅供导入报告回显**，不参与校验或恢复——它是 `source` 的子键，**不是第 12 个顶层载荷键**，顶层键集仍以 §6.4-1 的十一键为准。

---

## 3. 导出

### 3.1 结论

`POST /api/site-backup/export` → 一次性返回文件流。一致性靠 **`BEGIN IMMEDIATE` 只读快照（纯 SQL、毫秒级）** + **事务外读密码文件与 rclone.conf**；**不需要停任务**（`jobs` 不进包、运行期列被剔除，§3.4）。

### 3.2 接口

```python
class SiteExportRequest(_Base):
    password: str = Field(min_length=10, max_length=256)
    include_rclone_conf: bool = True       # D1：默认勾上；UI 明写「含网盘授权令牌」
    # 〔A 级 W1 校准〕新增：随包业务段，默认全段 = 完整包（Q8）
    sections: list[SiteSection] = Field(default_factory=_default_site_sections)

# 〔A 级 W1 校准〕SiteSection = Literal["repos","tasks","config","passfiles","rclone","admin"]
# 四件套联动（Q10）与空包拒绝（Q8）由 model_validator 422 兜底

# POST /api/site-backup/export  → application/json 附件
# Content-Disposition: attachment; filename="restic-web-site-2026-11-04.json"
```

### 3.3 一致性与完整性

1. **DB 侧**：在一个 `Database.transaction()`（`BEGIN IMMEDIATE`，`database.py::Database.transaction`）内顺序 `fetch_all` **五张表**（config / repos / backup_tasks / admin_account / rclone_credential_forms）+ 取 `user_version` → 全量进内存 dict；事务内**不发任何非 SQL await**（A5 事务纪律）。
   > v1.4 写「六张表」把 `user_version` 算进了表——它是 `PRAGMA user_version` 标量（`database.py::Database.user_version`），不是表，本版更正措辞。
2. **文件侧**：事务结束后读 `<passfile_root>/*/password`、`resolve_conf_path(settings)`，**以及（conf 为加密态时）`<passfile_root>/rclone.pass`**。跨资源无原子性 → 在 `passfiles[].mtime_ns/sha256`、`rclone.conf_sha256`、`rclone.pass.sha256` 留证据，供导入后诊断。
3. **前置完整性检查（fail-closed）**：

```python
async def assert_passfiles_complete(settings, repos) -> None:
    missing = [r["id"] for r in repos if r["deleted_at"] is None
               and not settings.passfile_path(r["id"]).is_file()]
    if missing:
        raise SitePassfileIncompleteError(missing)   # 422 SITE_PASSFILE_INCOMPLETE
```

4. **降级键**：`ConfigRepo.list_all()` 返回 `degraded=True` 的行（密钥源失效）→ 写进 `warnings`，沿用 `config_transfer.py:218-222` 的 v2 `degraded` 思路。第 3 条已拒绝密码文件缺失，正常不出现。
5. **rclone conf 缺失**：`include_rclone_conf=True` 而 `resolve_conf_path()` 指向的文件不存在 → **不报错**，`included=false` + `warnings` 记「源机未配置 rclone.conf（可能未用 rclone 后端）」；`forms` 仍照搬。**conf 存在但不可读** → 前置 422，不静默产出残缺包。
6. **conf 加密态但口令缺失 → fail-closed**（v1.5，Q2 的必要配套）：`conf_encrypted(conf_path)` 为真而 `<passfile_root>/rclone.pass` 不存在或不可读 → **拒绝导出**（422 `SITE_PASSFILE_INCOMPLETE`，message 指明「源机 rclone conf 已加密但配置口令不可读，导出的包在新机不可用」）。理由与第 3 条同构：一个打不开 conf 的包 = 所有 `rclone:` 远端在目标机不可用，而导出侧是唯一能发现这件事的地方。**conf 为明文态时 `rclone.pass` 不采集**（`pass.included=false`），目标机也不会被写入多余口令。**〔A 级 W2 校准（行为收窄，owner 已裁决「9 按建议走」）〕** 该守卫的判据由「`conf_encrypted` 为真」收紧为「**本次真的带 conf** 且 `conf_encrypted` 为真」（`if include and encrypted`）：rclone 组未勾时半包不携带 conf 字节面（Q19 / Q11），源机的 conf 加密态与配置口令缺失与本包无关，不得因此拒绝导出；带 conf 时语义与原句完全一致。代码侧由 `test_export_allows_missing_rclone_pass_when_rclone_not_included` 钉死该边界（防后人「修回去」）。
6. **不阻塞活跃作业**：`jobs` 不进包、`last_run_at` 剔除（§3.4），导出与备份并发无害。

### 3.4 生成与下载

> **〔A 级 W1–W3 校准〕** 下方为 v1 骨架，保留作对照。现行 `build_site_pack(state, password, *, sections=None)`：外层头为**七键** `format/version/created_at/partial/sections/encryption/payload`，AAD 覆盖 `format/version/created_at/partial/sections` 五键（Q21）；`sections` 由导出卡片 3 组开关产出（W3），`collect_state` 按段采集、未勾段空壳化（W2）。审计 detail 新增 `partial` / `sections`（Q14，见 §5.3/§5.4）。

```python
async def build_site_pack(state: dict, password: str) -> dict:
    header = {"format": PACK_FORMAT, "version": PACK_VERSION, "created_at": utc_iso()}
    enc_head, blob = seal(payload=state, password=password, aad=canonical(header))
    return {**header, "encryption": enc_head, "payload": blob}

@router.post("/site-backup/export", dependencies=_PROTECTED)
async def export_site_backup(payload: SiteExportRequest, request: Request, ...) -> Response:
    state = await collect_state(request.app.state, include_rclone=payload.include_rclone_conf)
    pack  = await build_site_pack(state, payload.password)
    await audit.record(AUDIT_SITE_EXPORT, target="site",
        detail={"repos": len(state["repos"]), "tasks": len(state["tasks"]),
                "config_keys": len(state["config"]), "passfiles": len(state["passfiles"]),
                "rclone_conf": state["rclone"]["included"]}, result="ok")
    return Response(content=json.dumps(pack), media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="restic-web-site-{stamp}.json"'})
```

**剔除的运行期列**（沿用 `config_transfer.task_values_from_pack` 精神，但**保留 id/tag**）：

```python
_TASK_DROP = {"last_run_at", "dry_run_pending"}
# last_run_at：目标机无该执行历史，带回会谎报「上次备份时间」
# dry_run_pending：导入不是待确认草稿，按 0 落库
# 注意：id / tag / repo_id / created_at 一律保留（§1.6-3）
```

**审计**：`site.export`，detail 只含计数（S3/S6）。

---

## 4. 导入

### 4.1 结论

三段式：**`inspect`（只读预检，零写入）→ `import`（单事务替换 + 文件回滚点）→ 热生效**。默认落地语义是 `replace`；失败永不留下半成品。

> **〔A 级 W1–W3 校准〕** D7 起 `replace` 与 `partial` **并存不取代**（Q3）：全量包走 `replace`（既有行为一个字节不动），半包走 `partial`（只写选中段、未勾段不写入）。`mode` 与包外层 `partial` 标签一致性由 `assert_mode_matches` 校验 422（Q16）；`acknowledge` 维持逐字等于外层 `created_at` 不动（Q26）。

> owner 裁决（2026-11-07）：「零业务写入」只指不改动业务数据/业务文件；`describe_target` 对 `passfile_root` 的 `create=True` 试写能力探测（临时探针文件即删）属能力探测，按 §4.3 第 6 步① 保持。

### 4.2 接口

```python
class SiteExportRequest(_Base):            # E69
    password: str = Field(min_length=10, max_length=256)
    include_rclone_conf: bool = True           # D1：默认勾上

class SiteInspectRequest(_Base):           # E70
    pack: dict
    password: str = Field(min_length=1, max_length=256)   # 与 §3.2 导出口令同口径；空口令直接 422

class SiteImportRequest(SiteInspectRequest):  # E71
    mode: Literal["replace"]      # 〔A 级 W1 校准〕现行 Literal["replace","partial"]
    acknowledge: str = ""          # 目标非空时须等于包外层 created_at（服务端二次确认，配合前端 ConfirmGate）
    # 〔A 级 W1 校准〕契约占位，A 级不读；段清单唯一权威 = 包外层头（AAD 已认证）。
    # B 级 W-B1 扩成「段 → 条目」两级后再在服务端生效。
    sections: list[SiteSection] | None = None

class PackSummary(_Base):                      # 包自述摘要（只计数与布尔，不含凭据）
    format, version, created_at, schema_version, app_version, deploy_mode,
    repos, tasks, config_keys, passfiles,
    rclone_conf_included, rclone_conf_encrypted, rclone_forms, rclone_pass_included,
    warnings: list[str]

class SiteTargetSummary(_Base):                # 目标机现状（**W4 实名**：避开与
    repos, repos_configured, tasks, config_keys, jobs,   # services 层 TargetSummary 撞名，
    active_jobs: list[str],                              # 后者仍为服务层 dataclass）
    restic_available, passfile_writable, rclone_conf_writable,
    rclone_conf_encrypted, rollback_keep_count

class SiteInspectReport(_Base):
    pack:     PackSummary
    target:   SiteTargetSummary
    blockers: list[str]        # 与 import 侧 422 data.blockers **同源**（同一个 target_blockers）

class SiteImportReport(_Base):
    applied: dict[str, int]              # repos / tasks / config / forms / passfiles / rclone_conf / rclone_pass
    normalized_env_keys: list[str]
    warnings: list[str]
    rollback_dir: str                   # 本次回滚点**目录名**（不含路径，容器形态路径不出 API）
    logged_out: bool = True             # sessions 已清空，前端须跳登录页
```

> **W4 落地说明（2026-11-07）**：端点序号定为 **E69 / E70 / E71**（`routers/site_backup.py`）；`inspect` 只报**能力类**阻碍（密码目录不可写 / restic 不可用 / conf 加密态不一致），活跃作业与「目标非空」不列为 `blockers`——它们分别要用户去等或去确认，属可化解的前置条件，由 `import` 侧以 409 表达。`inspect` 为只读，**不写审计**（S6 清单只登记 `site.export` / `site.import`）。
> **W4 审查后 Spec 轴收口（2026-11-07，owner「Spec 7 项修了」）**：按规范 §4.3 步骤 3「文档超前 / 实现偏离一律提交 owner 裁决」，本轮对 3 项**规格自身自相矛盾/骨架简写**采用「改文档降级」而非改代码（裁决口径：不动包格式、不降防御）：
> ① **§2.4「前置拒绝：不解密」** —— `schema_version` 位于加密载荷内（§2.3），不解密读不到；且 §4.3 表序把它列为第 5 步（解密之后、任何写入之前）。实现按 §4.3 执行，故校准 §2.4 措辞为「不写入；解密后、写入前拒绝」，**不改代码**（把 schema 提到明文头会改包格式并破坏 AAD 绑定）。
> ② **§4.2 `SiteInspectRequest.password: str` 骨架简写** —— 实现补 `Field(min_length=1, max_length=256)`（与 §3.2 导出口令同口径、空口令 422 前置）；属骨架省略的字段约束，非规格外能力，故**同步 §4.2 骨架**而非删校验。
> ③ **§5.3 审计 detail 计数列表** —— 原写 5 项、实现含 `rclone_pass` 布尔（Q2「口令是否随包」必须可审计）与 `mode` / `rollback_dir`；S6 v1.20 权威口径本就是「各段计数、模式与回滚点目录名」。故**同步 §5.3 列表**，不删字段（删掉反而不满足 v1.20）。
> 另 4 项是**实现偏离规格**，已改代码：§4.7「返回目标现状摘要」（`SiteTargetNotEmptyError.data.target`）；§1.5 活跃作业「任务名 + 类型 + 开始时间」（`describe_target` 经 `TaskRepo.get` 取名、`started_at` 回落 `created_at`）；§4.2/§4.7「`acknowledge` 逐字等于**包外层 `created_at`**」（`assert_target_ready(expected_created_at=...)`，路由层从 `payload.pack` 传入）；§4.5 第 6 步「`state.json` 改 `committed` → 热生效」（`_mark_committed` 提到 DB 提交后、env 重建前）。详见 §10.6。

### 4.3 文件校验顺序（每一步失败都不写任何东西）

> **〔2026-11-10 已被 §10.9.5 取代〕** 第 8 步「目标非空 → 409 `SITE_TARGET_NOT_EMPTY`」在 v2 **不存在**（改为逐单元三态 + L0/L1/L2 分级确认 + plan 指纹绑定）；前 7 步的语义由 v3 的「明文结构校验 → envelope 解密 → 块校验」重排，见 §10.9.3 / §10.9.5。

| 序 | 检查 | 失败响应 |
|---|---|---|
| 1 | JSON 可解析、`format` 匹配 | 422 `SITE_PACK_INVALID` |
| 2 | `version ∈ {1}` | 422 `SITE_PACK_INVALID` |
| 3 | AAD 重算一致 + GCM 解密（错口令/篡改一律 GCM 失败） | 401 `PASSWORD_WRONG`（「口令错误或文件被篡改」） |
| 4 | 载荷结构 schema 校验（键集/类型） | 422 `SITE_PACK_INVALID` |
| 5 | `schema_version ≤ 当前 user_version` | 422 `SITE_SCHEMA_UNSUPPORTED` |
| 6 | 目标能力与**加密态一致性**：① `passfile_root` 可写（临时文件试写）；② rclone conf 父目录存在且可写（仅 `included=true` 时）；③ restic 二进制可执行；④ **`rclone.conf_encrypted` 必须等于目标机 `conf_encrypted(resolve_conf_path(settings))`**（v1.5，Q2 配套）——包内密文而目标机明文态、或包内明文而目标机加密态，一律拒绝 | 422，`blockers` 明示（④ 的 message：「包内 rclone conf 为<加密/明文>态，与目标机<明文/加密>态不一致，导入会使全部网盘远端不可用；请先在目标机调整 conf 加密态或更换包」） |
| 7 | **无活跃作业**：`job_repo.list_active()` 为空 | **409 `JOB_CONFLICT`**（D3 强制） |
| 8 | 目标已有数据 → 需 `mode=replace` + `acknowledge` | 409 `SITE_TARGET_NOT_EMPTY` **〔2026-11-10 已被 §10.9.5 取代〕** |

### 4.4 覆盖策略（为什么只有 replace）

- **合并无法定义**：两台机器的 `admin_account`（单行 `id=1`）、`repos.default`、`config` 同名键都会撞；「哪边的时区算数」没有客观答案。
- **`replace` = 先清后插，全程单事务**。清表顺序受 `PRAGMA foreign_keys=ON` 约束（`database.py:105`）：
  1. `DELETE FROM jobs` —— **必须删**：`jobs.repo_id REFERENCES repos(id)` 且列 `NOT NULL`、无 `ON DELETE` 级联（`0003_multi_repos.sql:15`），不删 jobs 就删不掉 repos；
  2. `DELETE FROM backup_tasks` → `DELETE FROM repos` → `DELETE FROM config` → `DELETE FROM sessions` →（`included=true` 时）`DELETE FROM rclone_credential_forms`；
  3. `UPDATE admin_account`（单行覆写）；
  4. `INSERT repos` → `INSERT backup_tasks`（显式 id + `tag='task-<id>'`）→ `INSERT config`（预加密后的存储形态）→ `INSERT rclone_credential_forms`。

> **副作用明示**：replace 会清空目标机的 `jobs` 执行历史（不导出、也不保留）。`inspect` 报告的 `target` 摘要必须显示 jobs 行数，让用户确认前看见。

```python
# app/db/repositories/site_repo.py —— 新增仓储（A1：DB 访问只在 repositories）
async def replace_all(self, tx: Tx, state: dict) -> dict[str, int]:
    for sql in ("DELETE FROM jobs", "DELETE FROM backup_tasks", "DELETE FROM repos",
                "DELETE FROM config", "DELETE FROM sessions"):
        await tx.execute(sql)
    if state["rclone"]["included"]:
        await tx.execute("DELETE FROM rclone_credential_forms")
    for r in state["repos"]:            # 列名白名单校验，同 task_repo._assert_columns 口径（模块级函数，task_repo.py:308）
        await tx.execute("INSERT INTO repos "
            "(id,name,url,host_tag,url_source,host_tag_source,created_at,deleted_at) "
            "VALUES (?,?,?,?,?,?,?,?)", (...))
    for t in state["tasks"]:
        await tx.execute(f"INSERT INTO backup_tasks ({cols}) VALUES ({ph})", (...))
    for c in state["config"]:           # 存储形态已在事务外算好（明文/密文）
        await tx.execute("INSERT INTO config (key,value,source,updated_at) VALUES (?,?,?,?)", (...))
    await tx.execute("UPDATE admin_account SET password_hash=?, must_change=?, bootstrap_shown=1, "
        "bootstrap_password_hash=NULL, failed_attempts=0, lock_level=0, locked_until=NULL, "
        "updated_at=? WHERE id=1", (...))
    return {"repos": ..., "tasks": ..., "config": ...}
```

> **加密为什么在事务外做**：`ConfigRepo._maybe_encrypt` 需读密码文件（文件 IO），事务内不得有非 SQL await（`database.py:9-11`）。做法：`ConfigRepo.encode_for_storage(key, value) -> str | None`（`_maybe_encrypt` 的公开薄封装，**W1 已落地**），导入在事务外对每个敏感键预加密，事务内只落 SQL——**加密实现仍是唯一一份**。

### 4.5 失败回滚（跨「文件 + DB」两资源）

导入顺序刻意 **先文件、后 DB**：文件内容单一、体积极小，回滚代价最低；DB 有事务天然原子。

```
0  前置检查（§4.3 1–8）                              —— 失败：零写入
1  全量解密 + 结构校验（纯内存）                      —— 失败：零写入
2  事务外预加密 config 敏感值                          —— 失败：零写入
3  回滚点（D4：保留最近 3 份，可调）
   ├ 复制现有 <passfile_root>/**/password
   ├ 复制现有 rclone.conf（仅 included=true 且目标存在时）
   ├ 复制现有 <passfile_root>/rclone.pass（v1.5：仅目标机 conf 为加密态时）
   └ 写 /data/site-restore/<ts>/state.json = {"phase":"prepared"}
                                                    —— 失败：中止（旧文件未动）
4  原子写新密码文件（utils/passfile.write_passfile：0600 + os.replace）
   + 原子写新 rclone.conf（**按包内 conf_b64 原样字节写回**：加密态就是 rclone
     加密态、明文态就是明文，**不做解密/重加密转换**——加密态切换是用户
     在 rclone 配置页的显式动作（`/api/rclone/conf-encryption/*`），本方案只搬运。落盘 0600 与 rclone.conf 自身在 0600 的
     既有语义一致；混淆密码 / OAuth token / 密文都在文件里，权限不可省）
   + 原子写新 rclone.pass（0600 + 同目录 mkstemp + os.replace，**无尾随换行**，
     与 rclone_crypto._write_pass 的写法逐字对齐；仅包内 pass.included=true 时）
                                                    —— 失败：从第 3 步恢复 → 500，DB 未动
5  Database.transaction() → SiteRepo.replace_all(tx, state)
                                                    —— 失败：事务 rollback（DB 未变）
                                                             → 从第 3 步恢复文件 → 500
6  成功：state.json 改 "committed" → 热生效（§4.6）→ 审计 site.import → 返回报告
   按 settings.site_restore_keep_count（默认 3）裁掉更早的回滚点目录
```

**D4 的「3 份」具体是什么**：`/data/site-restore/<时间戳>/` 目录，里面只有两类文件——

```
/data/site-restore/2026-11-04T021107Z/
  ├─ passfiles/default/password            ← 每个仓库一个，32 字节左右
  ├─ passfiles/<其他 repo_id>/password
  ├─ rclone.conf                          ← （可选）几 KB～十几 KB
  ├─ rclone.pass                          ← （可选，v1.5）32 字节口令明文
  └─ state.json                           ← {"phase":"prepared"|"committed", ...}
```

体积估算：10 个仓库 × 32 B × 3 份 ≈ **960 B**，rclone.pass 再 +96 B；加上 conf 每份十几 KB → 3 份仍**几十 KB 量级**。只保留最近 3 个时间戳目录，第 4 个自动删除。**份数是 `settings` 可调阈值**（`site_restore_keep_count = 3`，默认值写 `constants.py`；不裸写在业务逻辑里，遵守 AGENTS.md「可调阈值不得裸写数值」），`<=0` = 不保留（不推荐）。

**崩溃窗口**：仅在第 4 步之后、第 5 步提交之前——盘上是「新密码文件（含新 rclone.pass）+ 旧 DB」，旧 DB 的 `enc:v2:` 密文按旧密钥解不开、且 conf 的加密态已随新包切换。三个文件（password / rclone.conf / rclone.pass）必须**在同一个第 4 步内成组切换**：任一个先落盘都会制造混合态（例如新口令 + 旧 conf = `RCLONE_CONF_LOCKED`）。兜底：`state.json` 写 `phase=prepared`；启动期在 lifespan 检测到未完成状态时**告警并指路** `/data/site-restore/<ts>/`，由人工决定「继续导入」还是「回滚文件」（不自动执行，避免二次破坏）。

### 4.6 导入后如何生效

| 变更项 | 生效方式 |
|---|---|
| `repos / backup_tasks / config / admin_account` | 立即（DB 已替换） |
| 调度器（cron / 时区 / 抖动） | `await app.state.scheduler.reload()`（同 `routers/config.py:187-193` 用法） |
| 日志级别 | `apply_log_level(await config_repo.get_value(LOG_LEVEL_KEY))` |
| SQLite 锁等待 | `db.apply_busy_timeout(int(...))` |
| restic 子进程时区 | `restic.set_timezone(await config_repo.get_value(TIMEZONE_KEY))` |
| 状态/快照缓存 | `invalidate_repo_status_cache()` + `invalidate_snapshot_catalog()` |
| **会话** | `sessions` 表已清空 → **当前请求结束后即 401**，前端须跳登录页（响应体先返回，再跳转） |
| **rclone.conf** | 文件已按包内字节覆写；`rclone` 子进程每次启动重读 conf，**无需重启**；报告提示「网盘授权已随包迁移」 |
| **rclone 加密口令 / `RCLONE_PASSWORD_COMMAND`**（v1.5 / **C3 已选型**） | 文件已写回后**必须在进程内重建 env**。**接入形态（C3 = 选项②「模块级公开包装」）**：在 `services/rclone_crypto.py` 增两个模块级公开函数 `set_password_command_env(pass_path)` / `clear_password_command_env()`，内部仍走唯一的 `password_command_for()`（**不新增第二份命令构造**），`RcloneCryptoService` 的同名私有方法改为一**行委托**（消重）；`site_backup.apply_state()` 在事务提交后调 `set_password_command_env(resolve_pass_path(settings))`，包内 `rclone_pass.included=false` 时调 `clear_password_command_env()`。**不采用**选项①（跨模块实例化 `RcloneCryptoService` 调私有方法）：私有成员不是契约，且服务层本不必依赖该实例。**只写文件不重建 env 会静默失效**——原 env 由 `main.py` 启动自检算出、指向旧口令 |
| 部署项（`DEPLOY_MODE`/`SOURCES_ROOT`/`PORT`…） | 不在包内，不生效 |
| ~~TLS~~ | **已废弃**：内置 TLS 于 2026-11-04 删除，`main.py` 的 `def main()` 恒纯 HTTP，无重启生效项 |

> 结论：**本方案无需重启容器**；只需前端在成功后跳登录页。
>
> **v1.5 修正**：v1.4 的「rclone.conf 行 → 无需重启」在 **conf 加密态**下**依据不成立**——`RCLONE_PASSWORD_COMMAND` 只在 `main.py` 的启动自检里赋值（且仅当 `rclone config encryption check` 返回 0 时才赋），导入改变加密态或口令后该 env 不会自己更新。结论「无需重启」仍然成立，但**依据改为「进程内重建 env + 子进程每次重读 conf」**，且重建是**必做项**而非优化项。

### 4.7 异常与提示一览

| 异常 | 错误码 / 状态 | 用户看到的提示 | 现有数据 |
|---|---|---|---|
| 文件损坏 / 非 JSON / 结构非法 | `SITE_PACK_INVALID` 422 | 「不是有效的全站备份文件」 | 未动 |
| 旧格式包（配置迁移） | `SITE_PACK_INVALID` 422 | 「这是旧版配置迁移文件，已停止支持；请在原机用本功能重新导出全站备份包」 | 未动 |
| 口令错 / 文件被篡改 | `PASSWORD_WRONG` 401 | 「口令错误或文件已损坏」 | 未动 |
| 包版本不支持 | `SITE_PACK_INVALID` 422 | 「包版本 N 不受支持，请升级应用 / 重新导出」 | 未动 |
| 包 schema 比应用新 | `SITE_SCHEMA_UNSUPPORTED` 422 | 「该包来自更新版本的应用（schema 12 > 10），请先升级」 | 未动 |
| 目标已有数据 | `SITE_TARGET_NOT_EMPTY` 409 | 返回目标现状摘要 + 「确认整机替换」 | 未动 |
| **有活跃作业** | `JOB_CONFLICT` 409 | 「有任务正在运行或等待中：<清单>，请等它结束或先取消」 | 未动 |
| 密码文件不可写 / conf 父目录缺失 | 422 `blockers` | 「/data/repos 挂载只读或无权限」「/etc/rclone 目录不存在」 | 未动 |
| 源机密码文件缺失（导出侧） | `SITE_PASSFILE_INCOMPLETE` 422 | 「仓库 X 的密码文件缺失，导出已中止（包会不完整）」 | 未动 |
| **rclone conf 加密态不匹配**（v1.5） | 422 `blockers` | 「包内 rclone conf 为加密态，目标机为明文态（或反之），导入后网盘远端将全部不可用」 | 未动 |
| **源机 conf 已加密但口令缺失**（导出侧，v1.5） | `SITE_PASSFILE_INCOMPLETE` 422 | 「源机 rclone conf 已加密但配置口令不可读，导出的包在新机不可用；请先恢复 `/repos/rclone.pass`」 | 未动 |
| 写入中途失败 | 500 `INTERNAL` + `data.rolled_back=true` | 「导入失败，已回滚到导入前状态」 | **完全恢复** |

> owner 裁决（2026-11-07）：本表末行的 500 是**文件写入 `OSError` 被转换后的响应**；DB 事务中途抛出的异常一律按 §6.2 原样 `raise`（不包装成 500、不改写 `rolled_back`），文件从回滚点恢复。目标非空行须走「确认整机替换」通道：`acknowledge` 逐字等于包外层 `created_at`，由 `SiteTargetNotEmptyError.data` 明示契约。

---

## 5. 安全

### 5.1 结论

沿用仓库既有四道纪律：**鉴权挂 `require_session` + `require_bootstrap_done`、写方法过 Origin 校验、审计留痕只记计数、凭据零泄漏（S3/S4/S5/S6）**。新增两个危险审计动作，须同步 `docs/代码审查规范.md` §3.1 S6 清单与 `AGENTS.md` 红线 5 索引（**v1.5 更正、W1 已落地为 30 项**：`docs/代码审查规范.md` §3.1 S6 与 `AGENTS.md` 红线 5 现均为 **30 项**——v1.17 的 `rclone.conf_encrypt/rekey/decrypt` + v1.19 的 `rclone.conf_unlock` + **v1.20 本方案新增的 `site.export` / `site.import`**；v1.4 写的「24 项」是 v1.17 之前的计数，W0 校准时的 28 项是 v1.20 之前的计数）。

### 5.2 执行权限

```python
_PROTECTED = [Depends(require_session), Depends(require_bootstrap_done)]
# 三个端点全部挂 _PROTECTED；写方法（全是 POST）由 CSRFOriginMiddleware 做同源校验
# （class CSRFOriginMiddleware 定义于 main.py:108，dispatch 在 :111-118，中间件注册在 :463；v1.4 引 :107-117 起点差 1 行且未标注册点）
```

- **未完成首启门不得导入**：否则可绕过 `must_change` 直接接管实例（S4/S5）。
- **导入即「整站接管」**：清空 `sessions` 是刻意的——旧机所有会话作废；前端须提示「导入后需重新登录」。
- **不接受 GET 触发的导出**：导出无副作用但产物是万能钥匙，必须 POST + Origin 校验 + 审计。

### 5.3 敏感配置处理

| 敏感面 | 处理 |
|---|---|
| **restic 仓库密码**（包内） | 只存在于加密载荷；明文仅在解密后的内存 dict 中，落盘即 `write_passfile`（0600 + 原子 rename，`utils/passfile.py:66-81`） |
| **`cred.*` / 敏感 `notify.*` / `dump.password` / `metrics.token`** | **解密后的载荷内**为明文（载荷本身经 AES-256-GCM 加密，见 §2.1）；导入时经 `ConfigRepo` 写侧加密（`config_repo.py:239-245`）；API 只回 `has_value` + `source`（`config_repo.py:382-401`） |
| **`rclone.conf`**（D1） | **内容 `conf_b64` 在 `payload` 内，随载荷整体经 AES-256-GCM 加密**（**〔A 级 W1 校准〕** 明文头 v1 为 4 个字段、现行 v2 为七键含 `partial` / `sections`，见 §2.1–§2.3）；导入只写回 `resolve_conf_path(settings)` 解析出的路径（**不新增路径字面量**，S1），**落盘权限 `0600`**（§4.5 第 4 步）；含 OAuth refresh_token，UI 勾选项旁明写「含网盘授权令牌，**包 + 口令**同时泄露 = 盘被读」 |
| 导出/导入口令 | 只在请求体内；**不进日志、审计、SSE、异常**；解密后立即离开作用域，不写 `app.state` |
| 审计 detail | 只含 `{repos, tasks, config_keys, passfiles, rclone_conf, rclone_pass}` 计数/布尔 + `mode` / `rollback_dir` + **〔A 级 W2 校准〕`partial` / `sections`**（Q14，S3 最小口径：只含段名 / 布尔，不记条目 ID / key 名 / 凭据值；规范《代码审查规范》v1.22 / AGENTS.md 红线 5 / `verify_redlines.sh` Q14 锚点已同步）；`rclone_pass` 是「包内是否含 conf 加密口令」的**布尔**（Q2 段随包与否必须可审计），不是口令内容 |
| 错误消息 | 统一走 `app/errors.py` + `ERROR_STATUS`（真源 `constants.py::ERROR_STATUS`，当前 **34 条**——**W1 已落地**；`errors.py` 只引用不定义）。本方案**新增 4 个**错误码（`SITE_PACK_INVALID` / `SITE_SCHEMA_UNSUPPORTED` / `SITE_TARGET_NOT_EMPTY` / `SITE_PASSFILE_INCOMPLETE`），**复用已有** `PASSWORD_WRONG`（`constants.py:107`，401）——v1.4 写的「新增 5 个」把复用项算成了新增。登记依据：`docs/代码审查规范.md` §3.2「错误码登记」（`:162`）+ `docs/文档管理规范.md` §7 第 3 条连带同步（`:213`）；v1.4 引的「规范 §7.3」**不存在**（代码审查规范 §7 是「与 CI 的分工边界」）。**前置欠账（Q7=B，已随架构文档 v1.17 补齐，2026-11-06）**：核对时 `docs/架构设计文档.md` §5.0 覆盖 25 / 30，缺 `DUMP_FAILED` / `RCLONE_UNAVAILABLE` / `COPY_SAME_REPO` / `COPY_NO_SNAPSHOT` / `COPY_TARGET_UNUSABLE` 5 个；该 5 行已独立提交补入 §5.0（当时 30 / 30）。因此本方案 4 个码是**在满覆盖基线上 +4**（30 → 34），不再有历史缺口叠加——**W1 已落地**：`constants.py::ERROR_STATUS` 34 条、`docs/架构设计文档.md` §5.0 同步 4 行，覆盖 34 / 34 |
| 回滚点 | 内含**旧密码文件明文** → 目录权限 `0700`、文件 `0600`；不进 API 响应正文（只回文件名）；`<=0` 可不保留 |

### 5.4 危险操作登记

```python
AUDIT_SITE_EXPORT = "site.export"   # 导出全站包（含仓库密码 + rclone conf，文件出系统边界）
AUDIT_SITE_IMPORT = "site.import"   # 全站替换 / 部分恢复（按段清插 + 覆写密码文件与 conf）
```

按「权威优先改」（依据在 `docs/文档管理规范.md` §7 第 2 条，`:212`；v1.4 引的「规范 §7.2」**不存在**）：**`docs/代码审查规范.md` §3.1 S6（**28 → 30 项**，非 v1.4 写的 24 → 26）→ `AGENTS.md` 红线 5 索引 → `scripts/verify_redlines.sh` S6 段断言 → `constants.py`**——**W1 已按此序全部落地**（规范 v1.20 / AGENTS 30 项 / 脚本新增 `AUDIT_SITE_EXPORT|AUDIT_SITE_IMPORT` 锚点、19/19 通过；审计常量在 `constants.py::AUDIT_SITE_EXPORT|AUDIT_SITE_IMPORT`）。该脚本另有一条「rclone conf 写入 CLI 只允许出现在 `services/rclone_config.py`」断言——W3 新增写回点须复核不触发它。

### 5.5 威胁提示（必须写进 UI 与部署文档）

> **〔2026-11-10 已被 §10.9.8 的两句话取代；照抄本节会造成虚假安全感，勿用于 UI / 部署指南〕** 信封模型下「只有包」与「包 + 口令」必须分开表述。

> **本包是强制加密的**：除 `format / version / created_at / partial / sections / encryption / payload` 七个外层字段外，全部内容经 **PBKDF2-HMAC-SHA256（600k 迭代）派生密钥 + AES-256-GCM** 加密，且头部（含 `partial` / `sections`）作 AAD 绑定（§2.1–§2.2，**〔A 级 W1 校准〕** v1 时曾为「四个头字段」）。**不提供「无口令导出」**；口令下限 10 位。
>
> 真正的威胁模型是「**包 + 导出口令**」同时到手：那一刻 = restic 仓库密码 + 全部云凭据 + rclone 网盘授权 + 管理员口令哈希全部泄露 ≈ 仓库钥匙泄露。**单拿到包、没有口令**，只是拿到一段不可读密文（GCM 无后门）；**单丢了口令**，包即作废，只能回旧机重新导出。
>
> **v1.5 追加（Q2）：包内多了一层口令。** 源机 conf 处于 rclone 自身加密态时，包内 `rclone.pass` 携带 32 位 **conf 解密口令**（§1.2-8）。它与导出口令处在**不同的层**、但同样在包内：拿到包 + 导出口令 → 解出载荷 → 得到 conf 密文 + conf 口令 → 解出该机器的 rclone conf → **所有 `rclone:` 远端的 OAuth token / obscured 密码**。故 Q2 不改变威胁模型的上限（本来 conf 就在包内、本来就是等价凭据，见 §1.2-6），只是把「conf 加密」这一层在备份链上抹平——**它保护的是宿主磁盘上的 conf，不是包**。UI 与部署指南须明写这半句，避免用户以为「conf 已加密所以包里的是安全的」。
>
> **操作纪律（须写进 UI 与部署指南）**：① 包与口令**分开保管**（口令进密码管理器，包进离线介质），不要一起留在浏览器下载目录；② 包本身仍按敏感物对待，不贴聊天/工单/公开仓库；③ 口令遗忘无任何找回途径。
>
> **落实状态（2026-11-08，W5 之后审查修复，非版本变更）**：§5.5 半句「**它保护的是宿主磁盘上的 conf，不是包**」已在设置卡 UI 以 `settings.siteBackup.securityConfNote`（中英各 1 键）常驻展示，并在《部署指南》§4.2「conf 加密」段落补中文提示；本轮只补落实登记，不改上文设计结论与 Q1–Q7 裁决。

---

## 6. 实现

### 6.1 文件落点（新增 / 改动）

| 类型 | 路径 | 内容 |
|---|---|---|
| 新增 | `backend/app/services/pack_crypto.py` | **W1 已落地**：从 `config_transfer._seal_secrets/_open_secrets` **抽取** PBKDF2 + AES-GCM 原语（`derive_key` / `seal` / `open_sealed`）+ 常量 `PASSWORD_MIN_LENGTH` / `PBKDF2_ITERATIONS`，带 `aad` 参数（既有调用方传 `None`，行为不变）——避免第二份加解密实现（DRY / 单一真源） |
| 新增 | `backend/app/services/site_backup.py` | **W3 已落地**：`collect_state()` / `build_site_pack()` / `parse_site_pack()` / `apply_state()`（编排 §4.5 七步）+ `describe_target()` / `assert_target_ready()` / `target_blockers()`；**W4 追加** `summarize_pack()` / `target_summary_dict()` / `find_unfinished_restores()`（崩溃窗口扫描）/ `rollback_root()`（回滚点路径公开派生点，S1） |
| 新增 | `backend/app/db/repositories/site_repo.py` | **W2 已落地**：`dump_state()` / `replace_all(tx, state)` / `counts()`（A1 唯一 SQL 出口） |
| 复用 | `backend/app/services/rclone_crypto.py` | **不新增 conf 加密实现**：口令读取/写回/env 重建复用 `resolve_pass_path`、`_write_pass`，以及 **C3 新增的模块级公开包装** `set_password_command_env` / `clear_password_command_env`（`RcloneCryptoService` 的私有同名方法改为委托，见 §4.6）；conf 加密态判定复用 `services/rclone.py::conf_encrypted`。本方案只搬运字节，不做加解密转换 |
| 新增 | `backend/app/routers/site_backup.py` | **W4 已落地**：`export / inspect / import` 三端点（E69–E71），全挂 `_PROTECTED`，导出埋 `site.export`、导入埋 `site.import`；响应模型 `PackSummary` / `SiteTargetSummary` / `SiteInspectReport` / `SiteImportReport` 在 `schemas/api_schemas.py` |
| 改动 | `backend/app/db/repositories/config_repo.py` | `encode_for_storage(key, value)`（公开薄封装，转发私有 `_maybe_encrypt`；**W1 已落地**；见 §4.4 与 §9.3-G7）。~~`set/_upsert` 加可选 `tx`~~（W2 裁定不做：导入在 `site_repo.replace_all` 内自建单条 INSERT，改 `set/_upsert` 只会多一条无人走的路径） |
| 改动 | `backend/app/settings.py` | **W1 已落地**：+`site_restore_keep_count: int = 3`（D4，可调阈值；默认值 `constants.py::SITE_RESTORE_KEEP_COUNT`；已按既有两项阈值的登记口径补三处：`verify_redlines.sh` 可调阈值断言、`AGENTS.md` 阈值表、《架构设计文档》阈值约定段 + `docker/docker-compose.yml` 注释行） |
| 改动 | `backend/app/constants.py` | **W1 已落地**：+`AUDIT_SITE_EXPORT/IMPORT`、**+4 个错误码**与 `ERROR_STATUS` 条目（`SITE_PACK_INVALID` / `SITE_SCHEMA_UNSUPPORTED` / `SITE_TARGET_NOT_EMPTY` / `SITE_PASSFILE_INCOMPLETE`；`PASSWORD_WRONG` 已存在、直接复用，不计新增）、+`SITE_RESTORE_KEEP_COUNT` 默认 |
| 改动 | `backend/app/main.py` | **W4 已落地**：挂路由（`protected`）+ lifespan 在 `scheduler.start()` 后检测 `site-restore/*/state.json` 非 `committed` 的遗留目录并 error 告警（点名目录 + 指路，**不自动修复**） |
| 新增 | `frontend/src/api/siteBackup.ts` | 三接口 |
| 改动 | `frontend/src/pages/settings/index.vue` | 「全站备份 / 恢复」卡：导出（口令 + rclone 勾选）/ 导入向导（选文件 → inspect 预览 → 口令 → `ConfirmGate` → 报告 → 跳登录） |
| 新增 | `backend/tests/test_site_backup.py` | **W3 已落地** 28 条（§6.5 服务层面）；**W4 追加** `backend/tests/test_api/test_site_backup_api.py` 15 条（路由面：鉴权 / CSRF / inspect 零写入 / 409 两门 / 旧包 422 / 审计只增 / 崩溃窗口告警） |

### 6.2 关键代码（骨架）

```python
# services/site_backup.py
# 〔A 级 W1 校准〕现行 PACK_VERSION = 2、_SUPPORTED_VERSIONS = frozenset({2})；
# 下方 v1 骨架保留作对照，AAD 键集扩为五键（format/version/created_at/partial/sections）。
PACK_FORMAT, PACK_VERSION = "restic-web-site-backup", 1
_SUPPORTED_VERSIONS = frozenset({1})

async def collect_state(app, *, include_rclone: bool) -> dict:
    """事务内取 DB 快照（纯 SQL），事务外读密码文件与 rclone.conf。"""
    # 〔A 级 W2–W3 校准〕现行签名另有 sections=None 参数（按段采集、未勾段空壳化）；
    # 段判定唯一实现点 app/utils/sections.py，服务层与仓储层共用（甲）。
    state: dict = {}
    async with app.state.db.transaction() as tx:          # BEGIN IMMEDIATE，毫秒级
        state["config"] = [dict(r) for r in await app.state.db.fetch_all(
            "SELECT key, value, source FROM config ORDER BY key")]
        state["repos"] = [dict(r) for r in await app.state.db.fetch_all(
            "SELECT id,name,url,host_tag,url_source,host_tag_source,created_at,deleted_at "
            "FROM repos ORDER BY id")]
        state["tasks"] = [dict(r) for r in await app.state.db.fetch_all(
            "SELECT * FROM backup_tasks ORDER BY id")]
        admin = await app.state.db.fetch_one(
            "SELECT password_hash, must_change FROM admin_account WHERE id=1")
    state["schema_version"] = await app.state.db.user_version()
    state["admin"] = dict(admin) if admin else None
    state["passfiles"] = [...]                            # settings.passfile_path(r["id"])
    state["rclone"] = await _collect_rclone(app, include_rclone)
    state["config"] = _normalize_env_source(state["config"], state.setdefault("warnings", []))
    return state

async def apply_state(app, state: dict) -> SiteImportReport:
    rollback = await _snapshot_files(app.state.settings)              # 第 3 步（D4）
    try:
        _write_passfiles(app.state.settings, state["passfiles"])      # 第 4 步（三文件成组切换）
        _write_rclone_conf(app.state.settings, state["rclone"])       # 原样字节，不转换加密态
        _write_rclone_pass(app.state.settings, state["rclone"]["pass"])  # v1.5：Q2
    except OSError as exc:
        await _restore_files(rollback); raise ValidationError(...) from exc
    prepared = {**state, "config": [
        {"key": c["key"], "value": await app.state.config_repo.encode_for_storage(c["key"], c["value"]),
         "source": "ui"} for c in state["config"]]}
    try:
        async with app.state.db.transaction() as tx:                  # 第 5 步
            counts = await SiteRepo(app.state.db).replace_all(tx, prepared)
    except BaseException:
        await _restore_files(rollback)                                # 回滚文件
        raise
    _reload_rclone_password_env(app.state.settings, state["rclone"])  # v1.5：Q6，必须做
    await _mark_committed(rollback)
    await _prune_rollback_dirs(app.state.settings.site_restore_keep_count)
    await _hot_reload(app)                                            # 第 6 步（§4.6）
    return SiteImportReport(...)
```

```python
# routers/site_backup.py
@router.post("/site-backup/import", response_model=SiteImportReport, dependencies=_PROTECTED)
async def import_site_backup(payload: SiteImportRequest, request: Request,
                             session: SessionContext = Depends(require_session)) -> SiteImportReport:
    state = parse_site_pack(payload.pack, payload.password)           # §4.3 1–5
    _assert_acknowledged(state, payload.acknowledge)                  # 二次确认
    _assert_target_ready(request.app.state)                           # §4.3 6–8（含无活跃作业）
    report = await apply_state(request.app, state)
    await request.app.state.audit.record(AUDIT_SITE_IMPORT, target="site",
        detail={"repos": report.applied["repos"], "tasks": report.applied["tasks"],
                "config_keys": report.applied["config"], "passfiles": report.applied["passfiles"],
                "rclone_conf": report.applied["rclone_conf"]}, result="ok")
    return report
```

```ts
// frontend/src/api/siteBackup.ts
export function exportSiteBackup(body: SiteExportRequest): Promise<Blob> { /* 下载 */ }
export function inspectSiteBackup(body: SiteInspectRequest): Promise<SiteInspectReport> {
  return request('/api/site-backup/inspect', { method: 'POST', body })
}
export function importSiteBackup(body: SiteImportRequest): Promise<SiteImportReport> {
  return request('/api/site-backup/import', { method: 'POST', body })  // 成功后强制跳登录
}
```

### 6.3 红线自查（新增代码必须过）

| 红线 | 本方案落点 |
|---|---|
| S1 路径只经 `PathMapper` | 不新增路径字面量：密码文件走 `settings.passfile_path()`、conf 走 `resolve_conf_path()`、回滚点走 `settings.data_dir` 派生；API 只回文件名 |
| S2 restic 参数只在 `ResticCmd.build` | 本功能不拼任何 restic 参数 |
| S3 凭据零泄漏 | 口令/明文只走内存；审计只计数；错误消息不含键值；回滚点 0600。**v1.5**：`rclone.pass` 内容（32 位明文 conf 加密口令）与导出口令同级对待——只进载荷、不进审计 detail、不进日志、不进异常消息；其路径可出现在 message（用户需要知道去哪恢复），**内容绝不** |
| S4/S5 鉴权与首启门 | 全部 `_PROTECTED`；写方法过 Origin 校验 |
| S6 审计只增不改 | 新增两条 `AUDIT_*` 并登记清单；不碰 `audit_logs` 的 UPDATE/DELETE |
| S7 覆盖语义 | **不涉及**：全站导入是「配置替换」，不写用户文件、不含 `--overwrite`（与恢复向导是两条路） |
| A1 DB 只在 repositories | 新增 `SiteRepo`；路由/服务不拼 SQL |
| A3 内置排除集 | 排除清单写在本文 §1.3，代码里只保留「纳入表白名单」；不复制 `ExclusionRules` |
| A5 单写连接 | 全部替换走 `Database.transaction()`；仓储方法接受 `tx`；事务内无 IO |
| C8 时间语义 | `created_at` 用 `utils/time.utc_iso()` |
| 可调阈值 | `site_restore_keep_count` 走 `settings`（默认常量在 `constants.py`），不裸写 `3` |

### 6.4 验收自检清单

> **〔2026-11-10 已被 §10.9 的七条等价改写取代〕** 现行断言见 `docs/adr/0004-恢复单元与包格式v3.md`「验收」表，以及 `docs/Web版PRD.md` 旅程 J 的验收标准列 / R-028-* 的「验收：」段；本节七条保留作历史。

1. **不含 restic 数据**：单测断言解密后载荷键集 `== {schema_version, app_version, created_at, source, admin, repos, tasks, config, passfiles, rclone, warnings}`（`rclone` 内含 `pass` 子键，不新增顶层键），且 `jobs`/`audit_logs`/`sessions`/`policies`/`repo_tombstones`/`rclone_config_archives` 均不在列；包内无 `/repo`、无快照 id、无 `-wal` 内容。**〔A 级 W1–W4 校准〕** 本条**保持不动**——Q22 不拆段、不新增第 12 个顶层键，段清单只落在外层头；`set(parsed)==_PAYLOAD_KEYS` 与「无第 12 键」两条测试断言在 W4 特意原样保留（见共识清单第六节）。
2. **干净环境可运行**：E2E —— A 机导出 → 新建空 `/data` 起容器 → 完成首启 → 导入 → 断言 `GET /api/repos`、`GET /api/backup-tasks`、`GET /api/config` 与 A 机一致，且 `GET /api/repos/{id}/status` **能连上原仓库**（证明密码文件已就位）、`rclone listremotes` 段齐全（证明 conf 已就位）。
3. **导入失败不破坏**：单测注入「事务中途抛异常」→ 断言纳入表行数/内容与导入前逐行一致 + 密码文件 sha256 未变 + conf sha256 未变。
4. **四类异常有明确提示**：单测覆盖 §4.7 全部行（尤其 `JOB_CONFLICT` 与 `SITE_TARGET_NOT_EMPTY`）；**旧格式包必被 422 拒绝**（D6）。
5. **回滚点份数**：连导 4 次 → `site-restore/` 下恰好 3 个目录，且最早一个被删。
6. **conf 加密态端到端**（v1.5，Q2/Q6）：源机启用 conf 加密 → 导出 → 断言 `rclone.pass.included == true` 且内容与源机文件逐字节一致；干净目标机（同样为加密态）导入 → 断言 `os.environ['RCLONE_PASSWORD_COMMAND']` 已重建、`rclone listremotes` 与 `rclone lsd <remote>:` **均成功**（证明 conf 与口令配对可用）。反例：目标机明文态 → 断言 422 且 `blockers` 含加密态不一致；源机加密但删掉 `rclone.pass` → 断言导出被 422 拒绝（fail-closed）。
7. **`conf-backup.conf` 不在包内**（Q5）：源机存在该文件时导出 → 断言载荷全文（解密后 JSON 序列化）零命中 `conf-backup`。

### 6.5 测试清单（`backend/tests/test_site_backup.py` + `backend/tests/test_api/test_site_backup_api.py`）

> **W4 落地补记（2026-11-07）**：路由面用例独立成 `backend/tests/test_api/test_site_backup_api.py`（15 条），与下表服务面 28 条互补——服务面锁协议与落地，路由面锁**鉴权 / CSRF / 零写入 / 409 两门 / 审计只增 / 崩溃窗口告警**。路由面实际用例名：`test_all_endpoints_require_session`、`test_write_endpoints_reject_cross_site_origin`、`test_export_returns_encrypted_attachment_and_audit`、`test_export_refuses_when_passfile_missing`、`test_export_password_too_short_422`、`test_inspect_is_read_only`、`test_inspect_rejects_legacy_config_pack`、`test_inspect_wrong_password_401`、`test_inspect_reports_conf_encryption_mismatch`、`test_import_blocked_by_active_job`、`test_import_requires_acknowledge_on_non_empty_target`、`test_import_replaces_site_and_audits`、`test_import_mode_is_mandatory`、`test_lifespan_warns_on_unfinished_restore`、`test_no_warning_when_restore_committed`。

`test_export_contains_all_sections` / `test_roundtrip_restores_config_and_passfiles` / `test_rclone_conf_and_forms_roundtrip` / `test_rclone_pass_roundtrip_and_env_rebuild` / `test_export_refuses_when_conf_encrypted_but_pass_missing` / `test_import_rejects_encryption_state_mismatch` / `test_conf_backup_conf_excluded` / `test_rclone_conf_absent_is_warning_not_error` / `test_wrong_password_rejected` / `test_tampered_header_rejected_by_aad` / `test_unsupported_pack_version` / `test_schema_newer_than_app_rejected` / `test_replace_rolls_back_db_and_files_on_failure` / `test_env_source_normalized_to_ui` / `test_task_ids_and_tags_preserved` / `test_export_refuses_when_passfile_missing` / `test_import_blocked_when_active_job` / `test_sessions_cleared_after_import` / `test_rollback_dirs_keep_only_three` / `test_legacy_config_pack_rejected`（D6）。

---

## 7. 取代既有「配置迁移」与退役清单

### 7.1 裁决（owner 2026-11-04，D5 + D6）

- **D5**：原「配置迁移（导入 / 导出）」功能由本方案取代，不是并存。
- **D6**：**不兼容旧包**（owner 确认无存量旧包）、**阶段 ② 上线即删**——不设迁移窗口、不保留 deprecated 端点、不实现兼容适配器。

因此退役从三段收敛为**两段**：

| 阶段 | 动作 | 前置条件 |
|---|---|---|
| ① 实现 | 实现本方案（`site-backup` 三端点 + 前端卡），跑通 §6.4 验收；**旧配置迁移代码保持不动** | — |
| ② 上线即删 | **同一批次**上线新功能 + 删除 §7.3 全部旧代码 + 退役文档 + 同步引用面 | ① 真机验收通过 + owner 确认 |

> 「先立后破」仍然成立，但**破与立在同一批次**：旧代码的存在只是为了在开发期让应用可跑，不作为对外能力保留。上线那一刻起，`POST /api/config/export|import` 与「配置迁移」卡同时消失。

### 7.2 旧格式包：明确拒绝（不做兼容）

新旧 `format` 不同：新包 `restic-web-site-backup`，旧包 `restic-web-config-export` v1/v2（`config_transfer.py:45-48`）。

**新导入端不认旧包**：`parse_site_pack` 在校验 `format` 时，若命中 `restic-web-config-export` 直接 422 `SITE_PACK_INVALID`，message 为可操作提示：

> 「这是旧版配置迁移文件，已停止支持；请在原机用本功能重新导出全站备份包」

- 不解密、不写库、不落任何文件（§4.3 第 1 步即拦下）。
- **不实现** `replace_existing` 语义转换、旧 `degraded` 映射翻译等任何适配逻辑。
- > **v1.5 澄清（Q3）**：v1.4 此处写的「不实现 `kind=backup-task` 单任务包兼容」指的是**本方案的新导入端 `POST /api/site-backup/import` 不认单任务包**——这一点不变（单任务包只走 §7.3 保留的 `POST /api/config/import`）。两处 `format` 不同：单任务包仍是 `restic-web-config-export`，新全站包是 `restic-web-site-backup`，互不入对方的解析器。
- 单测补一条 `test_legacy_config_pack_rejected`。

> 已确认无存量旧包，故不存在「已导出文件作废」的用户损失；若日后出现，回原机重新导出即可（原机在阶段 ② 前仍可用）。

### 7.3 拆除清单（阶段 ② 同批执行）

> **时态说明（2026-11-08 阶段 ② 执行后补注，非版本变更）**：本表是 **v1.5 定稿时的计划态文字**，其中两行（「后端·常量」写 `AUDIT_CONFIG_IMPORT` 删除、「后端·schemas」写 `ConfigImportRequest` / `ConfigImportReport` 删除）与 **Q3 收窄裁决及代码现实不一致**——实际处置一律以 §10.3「逐行拆除明细」为准：两者**均保留**（前者收窄后端点仍写审计，后者只去掉 `replace_existing` / `notify_updated` 等字段）。照本表字面删除会违反 Q3 与 `AGENTS.md` 红线 5「两条动作名不得随端点删除而摘掉」。保留本表原貌仅作过程留痕（《文档管理规范》§7.4），**切勿据本表实施**。

**⚠️ 关键：`services/config_transfer.py` 不能整文件删**——它同时是 **E36b 单任务配置导出**（端点 `routers/backup_tasks.py::export_task`，`@router.post("/{task_id}/export", response_class=Response, dependencies=_PROTECTED)` 在 `:320-325`、函数 `:326`；v1.4 引的 `:374` 只是 `build_export_pack(...)` 调用行；架构文档正文在 `docs/架构设计文档.md:965`，v1.4 引的 `:944` 是 R-026 任务卡 JSON 的注释行）的唯一打包管线。删掉会让仪表盘「Export」菜单整条失效。正确做法：把 `config_transfer.py` 拆成「加解密/包结构原语」（保留给 E36b 与 `pack_crypto.py` 共用）+「全量导入导出编排」（删除）。

| 类别 | 具体位置 | 处置 |
|---|---|---|
| 后端 · 全量导出端点 | `routers/ops.py:503-560` `POST /api/config/export` | 删除 |
| 后端 · 全量导入端点 | `routers/ops.py::import_config`（`POST /api/config/import`，`:563-697`） | **收窄，不删**（**v1.5 Q3 裁决**）：该端点做 kind 分流，`kind=backup-task` 的单任务包导入与全量包导入共用它（`:575` docstring、`:588` `parse_export_pack`、`:589-590` `is_task_pack`、`:652` `task_values_from_pack`），而 `routers/backup_tasks.py` 只有 export 无 import —— 整段删除会把 E36b 变成「只能导出不能导入」。改为：**只接受 `kind=backup-task`，`kind=full` / 无 kind 的旧包一律 422 拒绝并指路新功能**；随之删除的是「全量支路」（`_set_config_pairs` 的 notify/behavior 写入、`replace_existing` 的全量覆盖语义、`creds_to_import` 的全量凭据导入） |
| 后端 · 辅助函数 | `ops.py::_set_config_pairs`（`:488`） | **保留**（v1.5 修正：收窄后的单任务包导入仍需写 `cred.*`；v1.4 的「仅被两端点用 ⇒ 可删」在 Q3 收窄后不成立）。调用点 `:626`、`:674`，收窄后只保留 `:626` 那条 |
| 后端 · 编排部分 | `services/config_transfer.py` 的 `ImportReport`(`:80`) / `task_values_from_pack`(`:320`) / `mirror_ids_for_import`(`:293`) / `creds_to_import`(`:342`) / `notify_pairs_to_import`(`:348`) / `parse_export_pack`(`:239`) 中**「全量导入」支路** | **只删全量支路**（v1.5 Q3 修正）：`parse_export_pack` 保留（单任务包也要解析），`task_values_from_pack` / `mirror_ids_for_import` / `creds_to_import` 保留（单任务包按任务维度落地仍需要）；**`notify_pairs_to_import` 删除**（它只服务全量包的 notify 段，单任务包语义上不写全局 notify）；`ImportReport` 保留（收窄后的报告仍用它）。`build_export_pack` / `PACK_KIND_TASK` / 加密原语**保留给 E36b** |
| 后端 · schemas | `schemas/api_schemas.py` 的 `ConfigExportRequest`（`:1449`）/ `ConfigImportRequest`（`:1455`）/ `ConfigImportReport`（`:1463`）；v1.4 引的 `:1389-1410` 已漂移 +60 行 | `ConfigExportRequest` **保留**（E36b 复用）；另两个删除 |
| 后端 · 常量 | `constants.py` 的 `AUDIT_CONFIG_EXPORT`（`:219`）/ `AUDIT_CONFIG_IMPORT`（`:220`）；v1.4 引的 `:216-217` 已漂移 | `AUDIT_CONFIG_EXPORT` **保留**（E36b 埋它）；`AUDIT_CONFIG_IMPORT` 删除 + S6 清单与 AGENTS.md 红线 5 索引同步 |
| 后端 · 测试 | `tests/test_config_transfer.py`、`tests/test_api/test_task_export.py:215`（`config.import` 断言） | 前者改测新方案；后者删 `config.import` 断言、保留 `config.export` |
| 前端 · 数据层 | `src/api/configTransfer.ts` | 删除（`src/api/backupTasks.ts:75` 的 `exportBackupTask` 走自己的路径，不受影响） |
| 前端 · 设置页卡 | `src/pages/settings/sections/SectionTransfer.vue`、`settings/index.vue:33,109-113` 的引用 | 删除；由新「全站备份 / 恢复」卡替代 |
| 前端 · 类型 | `src/api/types.ts` 的 `ConfigImportRequest/ConfigImportReport/ConfigExportPack` | `ConfigExportPack` **保留**（E36b 用）；另两个删除 |
| 前端 · i18n | `src/i18n/locales/zh-CN.ts` 的 `settings.transfer` 块（`:1616-1649`；v1.4 引 `:1577` 已漂移 +39 行）、`en-US.ts`（`:1641`）同段 | 删除 `transfer` 段中**只服务全量包**的文案（导出/覆盖导入/报告全量项）；新卡新增 `settings.siteBackup.*`。**v1.5**：单任务包的导入文案（若有前端入口）改挂 `tasks.*` 或 `dashboard.*`，不再从 `settings.transfer` 取 |
| 前端 · 测试 | `src/**/__tests__/settings-timezone.spec.ts:54`（mock `@/api/configTransfer`）、`settings-scoped-styles.spec.ts:31`（`SectionTransfer.vue`） | 同步改/删 |
| 前端 · 生成契约 | `src/api/schema.d.ts`、`src/api/openapi.json` 中 `/api/config/export|import` 与 `ConfigImport*` | 重新生成（`pnpm` 侧 API 契约同步） |
| 前端 · 共用组件 | `SecretReveal.vue:15`、`PasswordInput.vue:12,63` 的「配置迁移导出口令」注释 | **只改注释**（组件本身是全站共用的单一形态，不删） |
| 文档 · 退役 | `docs/配置迁移导入导出说明-2026-10-22.md` | **已执行（2026-11-08，owner 确认「可以归档」）**：`git mv` 入 `docs/archive/` + 文首加「📦 已归档（2026-11-08，owner 确认）：被《全站数据备份与恢复设计方案》取代」；`docs/文档管理规范.md` §6 登记行已改归档行（v1.98） |
| 文档 · 引用面 | `docs/部署指南.md` 的「配置迁移（批次 E）」段（**v1.5 更正：实际在 `:806-812`**，v1.4 引 `:639-645` 已漂移）；`docs/架构设计文档.md` 的 `:267`（SectionTransfer 落点）与 **`:965`**（E36b 正文；v1.4 引 `:944` 是 R-026 任务卡 JSON 注释行），另 §5.1 端点表删 `/api/config/export`、`/api/config/import` 两行**改为只留 import（收窄后仍存在）**；`docs/UI全量改造方案.md:255`、`docs/rclone配置生成工具设计方案.md:362` 的措辞 | **已逐处同步（2026-11-08，架构 v1.19 / 部署指南 §7 / 代码审查规范 v1.21 / UI 方案 §4.5.3·§4.8.5 / rclone 方案 §7）**（依据 `docs/文档管理规范.md` §7 第 3 条连带同步，`:213`；v1.4 引的「规范 §7.3」不存在）。**架构 §5.1 的核对结论**：端点表本就没有 `/api/config/export` 行，只有 E36b；本次把 `POST /api/config/import` **补登为 E72**（此前从未进表），故不是「删行」而是「补一行 + 收窄措辞」 |
| 文档 · 归档区 | `docs/archive/Duplicati功能对齐分析与改造计划-2026-10-17.md` 等已归档文档中的「批次 E」表述 | **不改**（规范 §7.4：过程留痕不动） |

### 7.4 文档退役条件（阶段 ② 才满足）

D6 不推翻「现在不退役」的结论——只是把触发点从「三阶段结束」提前到「**阶段 ② 上线同一批次**」：

1. **代码还在**（阶段 ① 当时）：`docs/配置迁移导入导出说明-2026-10-22.md` 当时描述的是线上行为（全量导出/导入端点与设置页「配置迁移」卡仍在）。**阶段 ② 已同批删除这些代码**，故该条不再成立 → 归档条件具备。
2. **owner 2026-10-30 已有裁决**：`docs/文档管理规范.md:177` 登记行写明「维持 `docs/` 原位，不归档」。D5 是新的取代裁决，但**归档动作本身仍须 owner 确认**（规范 §3，AI 不自行执行 `git mv`）。
3. **退役 = 结论吸收 + 引用面迁移**：阶段 ② 同批完成 §7.3 全部引用面同步后，条件即满足 → 立即归档，不能留两份并存的使用说明（规范 §1 硬规则 3）。

> 上线公告需写明一句：`POST /api/config/export` 已移除、`POST /api/config/import` 已收窄为只接受 `kind=backup-task` 单任务包，旧版配置迁移包（全量包）不再支持导入，整机搬迁请使用新的「全站备份 / 恢复」。（公告文案口径，非本仓库内的独立产物；Q3 要求 import 收窄不删，故不得写成「import 已移除」。）

---

## 8. 取代后的能力对照（供拆除验收）

| 能力 | 旧「配置迁移」 | 新「全站备份 / 恢复」 |
|---|---|---|
| 导出全量配置 | ✅（三族键） | ✅（config 全表） |
| 导出仓库密码文件 | ❌ | ✅ |
| 导出 rclone.conf / forms | ❌ | ✅（可选） |
| 导出 admin 账号 | ❌ | ✅ |
| 导入语义 | merge（跳过/覆盖） | **replace**（整机替换） |
| 失败回滚 | 无（逐键写入，部分成功即留痕） | **文件 + DB 双回滚** |
| 目标已有数据 | 报告逐项跳过 | 409 + 显式确认 |
| 活跃作业冲突 | 不检查 | **409 拒绝** |
| 导出 rclone conf 加密口令 | ❌ | ✅（Q2，仅 conf 为加密态时） |
| 单任务导出（E36b） | 复用其打包管线 | **保留**（不属本功能，见 §7.3） |
| 单任务包导入 | 走 `POST /api/config/import` 的 kind 分流 | **保留**（Q3：端点收窄为只接受 `kind=backup-task`，全量支路删除） |

**验收断言（v1.5 提出 / 2026-11-08 阶段 ② 执行后校准）**：原 v1.5 写的「grep 四个旧词应只命中三类」是**过宽的措辞**——阶段 ② 后 `POST /api/config/import` 按 Q3 收窄保留（端点本身带 `config/import` 字样），且代码注释 / i18n 提示 / 生成契约 docstring 必然以「旧配置迁移已取代」的措辞提及旧名字，实测 app/src 有 30+ 合法命中，故**该 grep 断言不再作为门禁**。现行有效断言是下列四条**功能断言**（2026-11-08 逐条实测通过）：① `/api/config/export` 在 `backend/app` 零残留；② `kind=full` 全量导入支路与 `replace_existing` 覆盖语义零残留；③ `POST /api/repos/{repo_id}/backup-tasks/{id}/export`（E36b）与收窄后的 `POST /api/config/import` 仍可用、`configimport/export` 相关契约 `openapi.json` paths 76 → 75；④ **旧格式包必被 422 拒绝**且提示指路「全站备份 / 恢复」。「只命中三类」仅适用于 `docs/` 内**指向活跃文档的引用**：旧说明已 `git mv` 入 `docs/archive/`，指向 `docs/配置迁移导入导出说明-2026-10-22.md` 的活跃引用为零（历史修订记录与本文自指除外）。
---

## 9. v1.5 核对结论（对 2026-11-05/06 代码现实的逐条比对）

### 9.1 方法与口径

三路只读核查（① 数据面：迁移/表全集/FK/仓储 API；② 凭据密钥面：密码文件、`enc:v2`、rclone conf 与口令；③ 接口/前端/退役面：路由、鉴权、审计、误差码、拆除面）+ 本文件作者的抽查复验。判定只用四类：**相符 / 过时 / 缺失 / 存疑**。

**总结论**：v1.4 的设计裁决 D1–D6 **全部仍立**；但 **D1 的前提被 v1.17 改写**（conf 不再恒为明文）→ 由 Q2 补上「口令随包 + 加密态一致性硬校验」；事实面发现 **20 项过时**（均为引用漂移或计数口径，无一条推翻设计）与 **8 项实质缺口**（4 项属 D1 前提变化引出、4 项属实现落点写错）。

### 9.2 事实校准 20 项（均已改入正文）

| # | 文档位置 | v1.4 原写 | 代码现实 | 处置 |
|---|---|---|---|---|
| 1 | §1.2-5 | 密码文件默认 `/data/repos/<repo_id>/password` | **代码默认** `/data/repos`（`settings.py` 的 `passfile_root` 字段）；**容器默认** `/repos`（`docker/docker-compose.yml` 的 `PASSFILE_ROOT`，v1.17 起为默认布局，另挂 `./repos:/repos:rw`） | 改双层口径 + 「生效值一律经 `settings.passfile_path()`」 |
| 2 | §1.2-6 | 引 `docker/docker-compose.yml:42,83` | `:42` 是 `RCLONE_CONFIG`；conf 挂载在 **`:92`**（`./rclone:/etc/rclone:rw`）；v1.4 引的 `:83` 是注释行 | 改 `:42` 与 `:92` |
| 3 | §1.2-7 | `0008` 建表引 `:10-13` | 表定义在 **`:22-29`**（值哈希列 `value_sha256` 在 `:26`）；`:10-13` 是文件头注释 | 改 `:22-29` |
| 4 | §1.2-3 | 扩列记 `0002/0004/0006/0007` | 漏了 `0005_task_retry.sql`（`retry_count`） | 补 `0005` |
| 5 | §2.4 / §4.4 | `TaskRepo._SEED_DEFAULTS` | 是**模块级常量** `task_repo._SEED_DEFAULTS`（`task_repo.py:43`），非类属性 | 改符号名 |
| 6 | §4.4 | `TaskRepo._assert_columns` | 是**模块级函数** `task_repo._assert_columns`（`task_repo.py:308`） | 改符号名 |
| 7 | §5.1 / §5.4 | S6「现为 24 项」；「24 → 26 项」 | 核对当时为 **27 项**（v1.17 的 `rclone.conf_encrypt/rekey/decrypt`）；W0 复核时规范已升至 **28 项**（v1.19 增 `rclone.conf_unlock`，`constants.py::AUDIT_RCLONE_CONF_UNLOCK`） | 改「27 项」与「27 → 29」；**W0 校准为「28 项」与「28 → 30 项」，W1 落地后为「30 项」** |
| 8 | 文首 / :87 / §1.3 / §4.6 | `main.py:540-555` 恒纯 HTTP | 该区间实为 `_register_exception_handlers`；纯 HTTP 证据在 `def main()` 段（docstring「以纯 HTTP 启动，HTTPS 由反向代理终结」、`logger.info`、`uvicorn.run`，且 `uvicorn_kwargs` 无 `ssl_*`） | 锚点改为 `main.py` 的 `def main()` |
| 9 | §3.3-1 | 「顺序 `fetch_all` 六张表」 | 实际是**五张表 + `user_version`**（`PRAGMA user_version` 是标量，非表；`database.py::Database.user_version`） | 改「五张 + user_version」并加注 |
| 10 | §2.4 | 引 `config_transfer.py:46-48` | 常量在 **`:48`**（`frozenset({1, 2})`），且它管的是**旧配置迁移包**的 `version`，与本方案无关 | 改 `:48` + 补「两者不共享」 |
| 11 | §7.3 | `api_schemas.py:1389-1410` 三 `Config*` 类 | `ConfigExportRequest` `:1449` / `ConfigImportRequest` `:1455` / `ConfigImportReport` `:1463` | 改行号 |
| 12 | §7.3 | `constants.py:216-217` 两审计常量 | `AUDIT_CONFIG_EXPORT` `:219` / `AUDIT_CONFIG_IMPORT` `:220` | 改行号 |
| 13 | §7.3 | `zh-CN.ts:1577` 的 `settings.transfer` | 块在 **`:1616-1649`**（`en-US.ts:1641`） | 改行号 |
| 14 | §7.3 | `docs/部署指南.md:639-645` | 「配置迁移（批次 E）」段实际在 **`:806-812`** | 改行号 |
| 15 | §7.3 | E36b = `routers/backup_tasks.py:374` | 端点是 `@router.post("/{task_id}/export", response_class=Response, dependencies=_PROTECTED)`（**`:320-325`**）、函数 `export_task`（**`:326`**）；`:374` 只是 `build_export_pack(...)` 调用行 | 改端点锚点 |
| 16 | §7.3 | 架构文档 E36b = `:944` | 正文在 **`:965`**；`:944` 是 R-026 任务卡 JSON 的注释行 | 改 `:965` |
| 17 | §5.3 | 「新增 **5** 个错误码」 | `PASSWORD_WRONG` **已存在**（`constants.py:107`，401）；其余四个在 `backend/app` 零命中 → **4 新增 + 1 复用**；`ERROR_STATUS` 真源是 `constants.py::ERROR_STATUS`（核对当时 30 条，W1 落地 4 码后为 34 条），`errors.py` 只引用不定义 | 改「4 新增 + 复用」；**W1 已落地 34 条** |
| 18 | §5.2 | `CSRFOriginMiddleware`（`main.py:107-117`） | 类定义 **`:108`**、`dispatch` **`:111-118`**、注册 `app.add_middleware(...)` **`:463`** | 三处都给 |
| 19 | §5.3 / §5.4 | 「（规范 §7.3）」「规范 §7.2 权威优先改」 | `docs/代码审查规范.md` 的 §7 是「与 CI 的分工边界」，**无 §7.2/§7.3**；错误码登记规则在 §3.2（`:162`）；权威优先改 / 连带同步在 `docs/文档管理规范.md` §7 第 2、3 条（`:212` / `:213`） | 改引正确位置 |
| 20 | §8 | 验收 grep「只命中 `docs/archive/` 与 `文档管理规范.md`」 | 漏了**本文自指**（实测同 pattern 当前 76 命中，其中 26 条来自本文件）；且 Q3 后 `config/import` 与 `configTransfer.ts` 的命中**不再为零** | 加 `grep -v 全站数据备份与恢复设计方案.md` + 改断言口径 |

### 9.3 实质缺口 8 项（含处置）

| # | 缺口 | 为什么是缺口（不是措辞） | 处置 |
|---|---|---|---|
| G1 | `rclone.pass`（conf 加密口令）完全不在采集面 | 源机 conf 加密时，目标机拿到密文 conf 却无口令 → **全部 `rclone:` 远端静默不可达，且导入不报错** | Q2：§1.2-8 纳入 + §2.3 载荷 `rclone.pass` + §4.5 写回 + §4.6 重建 env |
| G2 | `conf-backup.conf`（明文滚动备份）未被定位 | 既未纳入也未排除 = 实现时无从判断；它还是「口令彻底丢失时唯一的恢复路径」 | Q5：§1.3 显式排除 + 明示代价 |
| G3 | §4.3 第 6 步「目标能力检查」无加密态一致性 | 目标机明文而包内加密（或反之）时，写回结果是 `conf_encrypted()` 判 False 而 env 仍指 `rclone.pass`，代码无此分支 | §4.3 第 6 步新增第 ④ 项硬校验（422） |
| G4 | §4.5 第 3 步回滚点只收 `password` 与 `conf` | 覆写 conf 后无法把加密态退回——回滚点不完整就不是回滚点 | §4.5 第 3 步补收 `rclone.pass` |
| G5 | §4.6「conf 行 → 无需重启」的依据不成立 | `RCLONE_PASSWORD_COMMAND` 只在 `main.py` 启动自检里赋值，导入改变加密态后 env 不更新 | Q6：§4.6 新增该行 + 结论依据改为「重建 env + 子进程重读 conf」，重建是**必做项** |
| G6 | §4.5 第 4 步「落盘恢复为 rclone 原生格式 + `0600`」 | `services/rclone_config.py` 里 `write_bytes` / `write_text` / `os.replace` / `chmod` **零命中**——它是全走 rclone CLI 的，没有「落盘为原生格式」的实现点 | §4.5 第 4 步改为「按包内字节原样写回 + `0600` 由本方案自己实现」，并注明「不做解密/重加密」 |
| G7 | §4.4/§6.2 依赖 `ConfigRepo.encode_for_storage` | 该函数在 `backend/` **零命中**，实现体是私有的 `config_repo.py:239-245` `_maybe_encrypt`——文档把「待新增」写成了「已存在」 | **W1 已落地**：新增公开薄封装 `ConfigRepo.encode_for_storage`（转发 `_maybe_encrypt`，加密实现仍只一份） |
| G8 | §7.3「删 `POST /api/config/import`」会连带删掉单任务包导入 | 单任务包导入也走该端点的 kind 分流（`:575` docstring、`:588` `parse_export_pack`、`:589-590` `is_task_pack`、`:652` `task_values_from_pack`），而 `routers/backup_tasks.py` **只有 export 无 import** → 整段删 = E36b 只能导出 | Q3：收窄为只接 `kind=backup-task`，只删全量支路 |

**连带欠账（Q7=B，**已完成**，2026-11-06，独立于本方案提交）**：核实发现 `docs/架构设计文档.md` §5.0 的登记面只覆盖 25 / 30，缺 5 个——`DUMP_FAILED` / `RCLONE_UNAVAILABLE` / `COPY_SAME_REPO` / `COPY_NO_SNAPSHOT` / `COPY_TARGET_UNUSABLE`（前两者只在正文描述里提过、无表行，后三者只在 `constants.py` 与端点 docstring 里）；`docs/代码审查规范.md` 的「20 条 / 仅列 14 条」亦是估算。**处置**：架构文档升 v1.17 补齐 5 行（现覆盖 30 / 30），代码审查规范升 v1.18 把计数改为实测值并记「估算会漂移」的取证，《文档管理规范》v1.87 与 `CHANGELOG.md` 两段修订史同步。故本方案实施时新增 4 个码是在满覆盖基线上 +4。

### 9.4 存疑 3 项（未据此改文档）

| # | 存疑点 | 现状 | 处理 |
|---|---|---|---|
| S1 | 实库 `user_version` 真值 | 只读核查无运行期 DB 访问，值为按迁移脚本推导的 **10**（`0010_drop_dead_task_columns.sql:21`）；若实库落后于脚本，`schema_version` 目标值须相应下调 | 实现时用 `Database.user_version()` 现读现比，不硬编码 |
| S2 | 架构文档 §5.1 端点表是否以其他写法登记了 `/api/config/*` | grep `/api/config` 只命中键表与 E06/E07 说明，未见表中的端点行，但无法排除表格内另有写法 | ✅ **已收口（2026-11-08）**：逐行核过——§5.1 端点表**没有** `/api/config/export` 行（该端点已删，无需删行），也没有 `/api/config/import` 行（此前从未登记）。本次把收窄后的 `POST /api/config/import` **补登为 E72**，故 §7.3 的「删该行」动作**不适用**，改为「补一行」 |
| S3 | `docs/UI全量改造方案.md:255` 与 `docs/rclone配置生成工具设计方案.md:362` 的措辞同步点 | 只确认两文件内存在「配置迁移」相关命中，未逐行核 | ✅ **已收口（2026-11-08；审查后补做全量同步）**：三处逐行核并同步完成——《UI全量改造方案》§4.5.3 ④（改注「2026-11-08 阶段 ② 该管线只服务单任务包」）、§4.8.5 表内旧深链 `#sec-transfer` → `#sec-siteBackup`、§4.10.2/§4.10.3 与修订史 v1.19 行的 `SectionTransfer` /「配置迁移导出口令」活跃表述补注「已随阶段 ② 删除」；`docs/rclone配置生成工具设计方案.md` §7 生成场景表（「配置迁移导出口令」→「全站备份 / 恢复导出口令」） |

### 9.5 被否决的候选（记录取舍，防回归）

| 候选 | 否决策略 | 否决理由 |
|---|---|---|
| 不迁 `rclone.pass`，遇到加密态就 422 拒绝导入 | Q2 备选 B | 用户会觉得「为什么我的包不能导」，而手工补口令是可行且可自动化的 |
| 包内存明文 conf（导出时先解密） | Q2 备选 C | 破坏 §2.1「除四个头字段外全部加密」，且在链路上多一次明文 conf 落地 |
| 一并下架单任务包导入 | Q3 备选 C | E36b 本来就只能导出，再砍导入等于把一个既有能力砍成半个；且前端当前**无任何地方**导入单任务包，收窄成本为零 |
| 全文去行号 | Q4 备选 B | 行号对实现阶段的定位价值真实存在，且本文是实施文档不是规范 |
| 维持 v1.4 行号、逐条手工更新 | Q4 备选 C | 这份文档已经因此漂移过一次（v1.4 → v1.5 有 14 处），第二次不做同样的赌 |

---


---

## 10. （A 级实施阶段计划——历史记录）

> **〔归档说明〕以下 §10.1–§10.8 是 A 级（段级 + 条目级）时期的实施阶段计划与波次记录，含 D7/D8 裁决与 W0–W6 落地证据；B 级 W-B1–W-B3 从未实施（已在 v2 立项时作废）。** 它们是**历史记录**，不是现行实施计划——现行 v2 波次表见 `docs/adr/0004-恢复单元与包格式v3.md` 与 v2.0 的 §9。

---


> **本节只排期（WHEN / 顺序 / 门禁），不改 §0–§9 的任何设计结论与裁决**（D1–D6、Q1–Q7 全部照旧）；引用锚点沿用文首「符号名为主、行号为辅」。
> 触发：owner「先把阶段实施计划写入文档，让我看了后再动手实施」。
> 状态：**计划已通过（m01189）、W0–W4 完成（2026-11-07）、W5 完成（2026-11-08）**——W1 底座（`pack_crypto` / `encode_for_storage` / 常量 / 错误类 / settings）、W2 数据层（`SiteRepo`）、W3 服务层（`services/site_backup.py`）、W4 路由层（`routers/site_backup.py` E69–E71 + 契约重生）、W5 前端（`api/siteBackup.ts` + 设置页「全站备份 / 恢复」卡 + 真机验收并修复 401 竞态）已落地；W6 测试与验收门的技术侧（§6.4 七条含容器形态 + 全量 pytest + 红线 19/19）同日达成，**G1 仅剩 owner 确认**（见 §10.7.4）。
> W0 校准内容 = §10.1 的 C1/C2/C3 三行（均为 ✅），落在 §5.1 / §5.4 / §6.1 / §9.2-7 / §4.6，另含文首附记二；W1 落地内容与验证见文首附记三与 §10.2 末行。
> 与 §7.1 对齐：把「阶段 ① 实现」细化为 W0 校准 + W1–W6 六波；「阶段 ② 上线即删」收在 G1 门禁之后（拆除动作见 §7.3、验收见 §8）。
### 10.1 可实施性判定

**结论：可实施。**

| 维度 | 依据 | 状态 |
|---|---|---|
| 裁决 | §0.2 D1–D6 + §0.3 Q1–Q7 全部收敛，文首「开工前无需再裁决」 | ✅ |
| 范围 / 格式 / 流程 | §1.2 纳入清单（含 `rclone.pass`）+ §1.3 排除（含 `conf-backup.conf`）、§2 强制加密 + AAD、§3 导出、§4 导入七步 + 八步校验均已定稿 | ✅ |
| 安全 / 红线 | §5 `_PROTECTED` + CSRF + 两审计动作 + 错误码口径；§6.3 红线自查 | ✅ |
| 落点 / 验收 / 测试 | §6.1 文件落点、§6.4 验收 7 条、§6.5 测试 20 用例（可直接落成 test 名） | ✅ |
| 退役 | §7.1 两阶段、§7.3 拆除清单、§7.4 退役条件、§8 验收 grep | ✅ |
| 存疑 | §9.4 S1/S2/S3 均**不阻塞**阶段 ①（S1 现读 `Database.user_version()`、S2/S3 归入阶段 ② 待确认动作） | ✅ |
| 代码现实 | 判定时**零代码**；**W1 已落地**加解密原语与登记面（`services/pack_crypto.py`、`ConfigRepo.encode_for_storage`、`SITE_*` 常量与错误类、`settings.site_restore_keep_count`），`site_backup` / `siteBackup.ts` 仍待 W2–W5；§9.3 G1–G8 处置已全部写进正文 | ✅ |

**开工前 3 项校准已完成（W0）**——它们是 v1.5 定稿后规范 / 代码又推进造成的**文档漂移**（非设计缺口；照抄会把错值写进实现），处置与落点见下表 ✅ 列：

| # | 漂移点 | v1.5 原写 | 现实（2026-11-06/07 复核） | 校准动作 |
|---|---|---|---|---|
| C1 | S6 项数 | §5.1「现为 27 项」、§5.4「27 → 29 项」、§9.2-7（**已改**） | `docs/代码审查规范.md` v1.19 / `AGENTS.md` 红线 5 均为 **28 项**（新增 `rclone.conf_unlock`，`constants.py::AUDIT_RCLONE_CONF_UNLOCK`）；`scripts/verify_redlines.sh` 锚点同步 | ✅ **W0 已改**：§5.1「28 项」、§5.4 / §9.2-7「**28 → 30 项**」（+`site.export` / `site.import`），文首清单同步 |
| C2 | 错误码计数 | §5.3「**4 新增** + 复用 `PASSWORD_WRONG`」正确，但 §6.1 文件落点表仍写「+5 个错误码」 | `constants.py::ERROR_STATUS` 现 30 条、`PASSWORD_WRONG: 401` 已存在 → 确为 4 新增 | ✅ **W0 已改**：§6.1 改为「+4 个错误码与 `ERROR_STATUS` 条目（另复用 `PASSWORD_WRONG`）」并列出四个码名 |
| C3 | env 重建接入形态 | §4.6 写「纯 `os.environ[...] = password_command_for(pass_path)`，无隐藏状态」 | `rclone_crypto.py::password_command_for(pass_path, tag=None)` 已带 `tag`、另有 pid 级 `_write_password_script`；`_set_password_command_env` 是**实例私有方法** | ✅ **W0 已选定选项②（模块级公开包装）**并写入 §4.6：新增 `set_password_command_env(pass_path)` / `clear_password_command_env()`，内部仍走唯一 `password_command_for()`；`RcloneCryptoService` 的私有同名方法改为一行委托。否决选项①（跨模块调私有成员，私有非契约） |

> C1/C2 是无取舍的事实校准，C3 是实现接缝选择。**三项已按 W0 就地校准**（见上方三行 ✅ 与 §4.6）：C1/C2 只改数字与码数口径，C3 记录选型与否决理由；§0–§9 的设计结论、接口、流程未动。

### 10.2 阶段 ① —— 校准与实现（W0 + W1–W6，旧配置迁移代码保持不动）

> 顺序按依赖：底座（加密原语 / 常量 / 配置键 / 规范登记）→ 数据层（唯一 SQL 出口）→ 服务层（七步编排）→ 路由层 → 前端 → 测试与验收。每波一个可独立验证的目标；**单波提交 ≤400 行 diff**（`AGENTS.md`），按特性拆分、不混无关改动。

| 波次 | 交付物（文件 / 符号） | 前置 | 验证（每波的门） | 主要红线 |
|---|---|---|---|---|
| W0 校准 ✅ 2026-11-07 完成 | 仅文档：C1/C2 改数 + §4.6 记 C3 选型（不改设计结论）——见 §10.1 三行 | owner 审阅通过（m01189） | `bash scripts/verify_redlines.sh` 仍 19/19 ✅；「27 → 29」「+5 个错误码」在正文零残留（仅存于 §9.2-7 / §10.1 的历史对照列） | 文档管理规范 §7 过程留痕 |
| W1 底座与权威登记 ✅ 2026-11-07 完成 | `services/pack_crypto.py`（从 `config_transfer._seal_secrets/_open_secrets` 抽 PBKDF2+AES-GCM 原语，加 `aad`，旧调用传 `None` 行为不变）；`config_repo.encode_for_storage`（`_maybe_encrypt` 的公开薄封装，§9.3-G7）；`constants.py`（`AUDIT_SITE_EXPORT/IMPORT` + 4 错误码 + `ERROR_STATUS` + `SITE_RESTORE_KEEP_COUNT`）；`settings.py`（`site_restore_keep_count = 3`）；**先改** `docs/代码审查规范.md` §3.1 S6（28 → 30）→ `AGENTS.md` 红线 5 → `scripts/verify_redlines.sh`，连带 `docs/架构设计文档.md` §5.0（30 → 34）、规范 §3.2 计数、`docs/文档管理规范.md` 登记行 | W0 | ① 旧配置迁移包 round-trip 用例全绿（抽原语没破坏 E36b / 旧包）；② `uv run ruff check app tests`；③ `verify_redlines.sh` 19/19；④ 4 码在 `ERROR_STATUS`、`errors.py` 只引用 | S6 权威优先改、S3、DRY 单一真源 |
| → W1 实际验证 | 改动 14 个文件（代码 7 / 权威文档与脚本 6 / `docker-compose.yml` 1） | — | ✅ `ruff check app` 全绿；✅ `test_config_transfer.py` **18 passed**；✅ `test_api/test_task_export.py` + `test_migrations.py` + `test_redline_assertions.py` **58 passed**；✅ `verify_redlines.sh` **19/19**；✅ `ERROR_STATUS` 34 条、`site_restore_keep_count == 3` | 全部通过，未提交（owner 审查） |
| W2 数据层 ✅ 2026-11-07 完成 | `db/repositories/site_repo.py`：`dump_state()` / `replace_all(tx, state)`——§4.4 清表顺序（jobs → backup_tasks → repos → config → sessions → forms）、FK 安全、`admin_account` 八列 UPDATE、config 值经 `encode_for_storage`（存储形态由服务层在事务外算好）；列清单一律取自 `task_repo._COLUMNS` / `_SEED_DEFAULTS`，不复制第二份；导入强制覆盖 `dry_run_pending=0` / `last_run_at=NULL` | W1 | 单测：清表顺序不触 FK（`database.py::foreign_keys=ON`）、`enc:v2` 值写回不重复加密、`admin_account` 列齐全 | A1 唯一 SQL 出口、A5 单写连接 |
| → W2 实际验证 | 改动 2 个文件（新增 `site_repo.py` 227 行 + `tests/test_site_repo.py` 283 行）；`config_repo.set/_upsert` 加 `tx` 的预案**裁定不做**（§6.1 已记因由） | — | ✅ `ruff check app tests` 全绿；✅ `test_site_repo.py` **8 passed**；✅ 连同 `test_db_transaction.py` / `test_repos.py` / `test_migrations.py` **39 passed**；✅ `verify_redlines.sh` **19/19** | 交接备忘：`repos.default` 由 0002 迁移预置，测试造「目标机已有数据」只能 `UPDATE` 不能 `INSERT`（否则 `UNIQUE constraint failed: repos.id`） |
| W3 服务层 ✅ 2026-11-07 完成 | `services/site_backup.py`：`collect_state` / `build_site_pack` / `parse_site_pack` / `apply_state`——§4.3 八步校验（含第 6 步 ④ 加密态硬校验，复用 `rclone.py::conf_encrypted`）、§4.5 七步（回滚点纳入 `rclone.pass`、三文件 0600 原子写、崩溃窗口 `state.json`）、§4.6 **按 C3 选型**重建 `RCLONE_PASSWORD_COMMAND`、D4 裁剪 `site_restore_keep_count`；施工中另出 `describe_target`（只读预检）/ `assert_target_ready`（§4.3 第 6–8 步）/ `SiteRepo.counts()`，使 W4 的 `inspect` 与 `import` 共用同一套判定（避免「预览说能导、导却被拒」） | W1 W2 | 单测：AAD 篡改头、口令错 401、加密态不匹配 422、`conf-backup.conf` 不在包、`rclone.pass` 逐字节一致、连导 4 次恰 3 个回滚点（`tests/test_site_backup.py` 28 条，全绿） | §2.1 全加密、S3 口令不入日志 / 审计、§1.6 fail-closed |
| W4 路由层 ✅ 2026-11-07 完成 | `routers/site_backup.py`：`export / inspect / import` 三端点（E69–E71）全挂 `_PROTECTED` + `audit.record(AUDIT_SITE_*)`；`schemas/api_schemas.py`：`SiteExportRequest` / `SiteInspectRequest` / `SiteImportRequest`（**〔A 级 W1 校准〕** `mode` 原 `Literal["replace"]` 必填、现行 `Literal["replace","partial"]`；`acknowledge` 缺省空串）+ `PackSummary` / `SiteTargetSummary` / `SiteInspectReport` / `SiteImportReport`；服务层补 `summarize_pack`（包摘要）/ `target_summary_dict` / `find_unfinished_restores`（崩溃窗口扫描）/ `rollback_root`（回滚点路径**公开派生点**，S1）；`main.py`：挂路由（`protected`）+ lifespan 检测 `site-restore/*/state.json` 非 `committed` 即 error 告警并指路（**不自动修复**，§4.5 兜底） | W3 | `tests/test_api/test_site_backup_api.py` **15 条全绿**：三端点未登录 401、跨站 Origin 403 `CSRF_ORIGIN`、`inspect` 零写入（DB 行数 + 密码文件 + conf 字节调前调后逐项相等、且不写审计）、无活跃作业 409 `JOB_CONFLICT`、目标非空 409 `SITE_TARGET_NOT_EMPTY`（data 明示 `acknowledge` 契约）、旧包 422 带「旧版配置迁移文件」提示、错口令与篡改同落 401 `PASSWORD_WRONG`、conf 加密态不一致进 `blockers`、导出包明文头恰四键（**〔A 级 W1 校准〕** v1 时期断言；现行 v2 为七键，W4 已改写该断言）且响应体无仓库密码明文（S3）、`site.export` / `site.import` 审计 detail 只含计数与 `rollback_dir` 且旧审计行逐字不变（S6）、导入后 `sessions` 清空下一请求 401、`mode` 缺失 422；lifespan 两条（prepared 告警点名目录 / committed 不告警） | S4/S5/S8、S6、CSRF、S1 |
| W5 前端 ✅ 2026-11-08 完成 | `frontend/src/api/siteBackup.ts`（三接口，走 `http.ts::request` 唯一出口）；设置页「全站备份 / 恢复」卡（`pages/settings/sections/SectionSiteBackup.vue`）+ `pages/settings/index.vue` 接线；`types.ts` 契约（8 个类型）、i18n 文案挂 `settings.siteBackup.*`（中英各 72 键，键集严格一致）、复用 `ConfirmGate.vue`；契约重生 `schema.d.ts` / `openapi.json`——**重生后与 W4 入库版本字节一致（无 diff）**，即 W4 已把三端点生成进契约，本轮无需改动 | W4 | `pnpm run typecheck` + `pnpm run test`（**66 files / 622 tests**）+ `pnpm run build` 全绿；危险操作二次确认（关键词 `REPLACE` + `awaitResult`）；§5.5「包与口令分开保管」提示进 UI（常驻 `n-alert` + 正文，非可折叠说明）；**真机验收 39/41 通过并据其修复 1 个缺陷**（见 §10.7） | `src/api/` 单一出口、i18n 无硬编码中文、A0 零 `/host` 字面量 |
| W6 测试与验收门 ✅ 2026-11-08 完成（**G1 已达成**） | `backend/tests/test_site_backup.py`（§6.5 20 用例）+ `tests/test_api/test_site_backup_api.py`（15 条）已全落（W3/W4 交付）；§6.4 七条验收逐条过——**容器形态 E2E 亦已跑通**（源机容器 `:18001` → 目标机空 `/data` 容器 `:18002` → 首启 → 导入 → 断言 repos/tasks/config 一致 + `repos/{id}/status` 连得上 + 快照可见 + 密码文件 sha256 逐字节一致 + 文件 0600 + 回滚点恰 3 份 + 加密态端到端 + 容器内 UI 全链路）；另含 WSL 原生形态的同套验收（§10.7.2/§10.7.4） | W1–W5 | ✅ §6.4 **7/7**（含容器）；✅ `uv run pytest`（WSL）**1399 passed**；✅ `verify_redlines.sh` **19/19**；✅ 前端 `67 files / 630 tests`；✅ 真机 E2E 通过（原生 + 容器）；✅ **G1 达成**（owner 2026-11-08 确认「确认 G1 达成」） | 全红线；测试环境见 `docs/工作区与同步约定.md`（本机受限跑 pytest 会成批 ERROR，走 WSL） |

> **证据归属（2026-11-08，W5 之后审查修复补注）**：上表 W6 行的「§6.4 7/7、`uv run pytest`（WSL）1399 passed、`verify_redlines.sh` 19/19、前端 67 files / 630 tests、容器 E2E、G1 达成」均为**已实测属实的验收结论**，但其证据来自 W1–W5 代码波次的提交与 WSL / 容器仓外真机记录及 owner 签认，**不是本轮文档 diff 自带的代码证据**；本轮文档改动只更正登记偏差与补证据归属，不重新产出上述测试或真机结果。

> **G1 门禁**（= §7.1 阶段 ② 唯一前置）：**① 真机验收通过 + owner 确认**。未过 G1 不碰阶段 ② 任何拆除动作。
> **状态（2026-11-08）**：①真机验收通过（WSL 原生 + 容器双形态，见 §10.7.2 / §10.7.4）、②owner 明示「确认 G1 达成」→ **G1 已达成**。阶段 ② 本身仍须 owner 另行下指令才执行（§10.7.5）。

### 10.3 阶段 ② —— 上线即删（G1 已达成 → **2026-11-08 已执行**）

| 动作 | 依据 | 验证 | 执行状态（2026-11-08） |
|---|---|---|---|
| 删除 §7.3 全部旧代码 + 退役文档 + 同步引用面 | §7.1「破与立同批次」、§7.3 拆除清单、§7.4 退役条件 3 条 | §8 **现行功能断言**（2026-11-08 校准：旧「grep 只命中三类」措辞过宽，已不作门禁）：`backend/app` 与 `frontend/src` 中 `/api/config/export` 零残留、`kind=full` 全量支路零残留、旧包 422 指路 | ✅ 代码面已删（见下表逐行）、四条功能断言逐条实测通过 |
| `POST /api/config/import` **收窄不删**（只接 `kind=backup-task`） | §7.3 Q3、§9.3-G8（`ops.py::import_config` kind 分流） | 单任务包导入仍可用；全量包导入被拒 | ✅ 已收窄：`parse_export_pack` 对 `kind=full`/无 kind 一律 422 并指路；请求体去掉 `replace_existing`（`extra="forbid"` → 422） |
| 归档 `docs/配置迁移导入导出说明-2026-10-22.md`（`git mv` 入 `docs/archive/`） | §7.3 / §7.4-2（**须 owner 确认**，AI 不自行 `git mv`） | 登记行改归档行；公告口径见 §7.4（本仓库不含独立公告产物） | ✅ **已完成（2026-11-08，owner 确认「可以归档」）**：`git mv` 入 `docs/archive/`（git 记 `RM`）、文首改 📦 已归档标注 + 明写「不得据本文实施任何操作」、替代说明指向《部署指南》§7；《文档管理规范》§6 登记行已改归档行（v1.98） |
| 存疑收口 | §9.4 S2（架构 §5.1 端点表写法）、S3（UI 方案 / rclone 生成工具措辞） | 按 `docs/文档管理规范.md` §7 第 3 条逐处核 | ✅ **S3 三处逐行同步（2026-11-08 审查修复补做）**——《UI全量改造方案》§4.5.3 ④、§4.8.5 表内旧深链 `#sec-transfer` 改 `#sec-siteBackup`、§4.10.2/4.10.3 及修订史中 `SectionTransfer` /「配置迁移导出口令」活跃表述补注「已随阶段 ② 删除」，《rclone配置生成工具设计方案》§7 生成场景表；S2：架构 §5.1 端点表本就无 `/api/config/export` 行，本次把 `POST /api/config/import` **补登为 E72**（此前从未进表） |

**逐行拆除明细（2026-11-08 执行，对应 §7.3 表）**：

| §7.3 类别 | 落点 | 处置 |
|---|---|---|
| 后端 · 全量导出端点 | `routers/ops.py::export_config`（`POST /api/config/export`） | **删除**（连同 `build_export_pack`/`AUDIT_CONFIG_EXPORT`/`json`/`Response` 的专属引用清点） |
| 后端 · 全量导入支路 | `routers/ops.py::import_config` 的分流与覆盖语义 | **收窄**：删 `is_task_pack` 分支、`replace_existing` 覆盖语义、全量 notify 段；保留 `_set_config_pairs`（单任务包仍写 `cred.*`） |
| 后端 · 编排 | `services/config_transfer.py` | 删 `notify_pairs_to_import`；`ImportReport` 删 `repos_updated`/`tasks_updated`/`notify_updated`；`parse_export_pack` 只认 `kind=backup-task`。**保留** `build_export_pack` / `PACK_KIND_TASK` / 加密原语（E36b 复用） |
| 后端 · schemas | `schemas/api_schemas.py` | `ConfigExportRequest` **保留**（E36b）；`ConfigImportRequest` 删 `replace_existing`；`ConfigImportReport` 删 `notify_updated` |
| 后端 · 常量 | `constants.py` | `AUDIT_CONFIG_EXPORT` **保留**（E36b 埋点）；`AUDIT_CONFIG_IMPORT` **保留**（收窄后端点仍写审计，S6 计数不变） |
| 后端 · 测试 | `tests/test_config_transfer.py` / `tests/test_api/test_task_export.py` | 前者改为「单任务包管线 + 全量包被拒」；后者删 `config.import` 的全量断言、补「全量导出端点已删除」 |
| 前端 · 数据层 | `src/api/configTransfer.ts` | **删除**（`backupTasks.ts::exportBackupTask` 走自己的路径） |
| 前端 · 设置页卡 | `pages/settings/sections/SectionTransfer.vue` + `settings/index.vue` 接线 | **删除**；分区导航移除 `transfer` |
| 前端 · 类型 | `src/api/types.ts` | 删 `ConfigImportRequest` / `ConfigImportReport`；`ConfigExportPack` **保留**（E36b） |
| 前端 · i18n | `zh-CN.ts` / `en-US.ts` 的 `settings.transfer` | **删除**（中英各 **31 个叶子键**；审查前登记为「34 键」系把块首尾 `transfer: {` / `},` 与 2 行注释一并计入的删行数，非键数）；`settings.siteBackup.*` 已承接 |
| 前端 · 测试 | `settings-timezone.spec.ts`（mock configTransfer）/ `settings-scoped-styles.spec.ts`（SectionTransfer 护栏） | 同步删除对应行 |
| 前端 · 生成契约 | `src/api/openapi.json` / `schema.d.ts` | 重生：paths **76 → 75**、schemas 119 不变 |
| 前端 · 深链 | `pages/snapshots/index.vue::goSettingsSiteBackup` | 改指 `#sec-siteBackup`（旧 `#sec-transfer` 已无落点）；**2026-11-08 审查后**函数由 `goSettingsTransfer` 改名 `goSettingsSiteBackup`，名实相符 |
| 文档 · 引用面 | 架构文档（目录树 + E36b + v1.19 修订行）、部署指南 §7、代码审查规范 v1.21、`AGENTS.md` 红线 5、《UI全量改造方案》、《rclone配置生成工具设计方案》 | 逐处同步 |

**差异登记（≤400 行纪律，2026-11-08 审查后补记）**：阶段 ② 按特性拆为 3 个提交，非测试 diff 实测 `19a7975`=491 行 / `5de3fb2`=421 行 / `d998d06`=118 行，前两者超过 §10.4「单次合入 ≤400 行」（规范 §4.4 为建议）。按 owner 2026-11-06 对 W4/W5 超限的既有裁决口径 **「维持现状 + 差异登记」**，本轮不事后重写历史：**不拆理由**——① 契约重生（`openapi.json` / `schema.d.ts`）必须与后端 API 删除同批，否则 `test_api_contract_sync` 在中间态失败；② 前端删卡必须先于后端删端点，否则 `vue-tsc` 在中间态失败（`SectionTransfer.vue` 仍引用已删类型）；两个中间态均已实测可编译/契约一致。超限主体是**删除**（327 行整页组件、114 行端点、135 行生成契约），横切拆分会破坏同一提交的原子性。**登记落点**：本节 + `CHANGELOG.md` v1.19 +《文档管理规范》v1.98。

**残留说明（审查后裁决「维持现状 + 登记」）**：`services/config_transfer.py` 仍保留 `PACK_KIND_FULL`（在用：`_PACK_KINDS` 白名单与「识别无 kind 旧全量包并 422」的 `data.kind` 回落）、`_EXPORT_CONFIG_PREFIXES` / `notify_plain` / `data.notify` / `parsed["notify"]`（E36b 正常路径恒为空，但属 **v2 包结构契约**：`parse_export_pack` 结构校验要求 `data.notify` 为 dict，两条单测断言其为 `{}`；删除 = 改包格式、升 version、动存量包解析）。裁决：这些不是「旧全量功能复活」，而是单任务包格式的空字段与旧包识别锚点；删除收益仅为观感、代价是动 E36b 包契约，故**不删**，仅在此登记，避免后续审查重复报「死代码」。

### 10.3.1 追加裁决 D7（2026-11-09，分段选择共识 · 登记行）

| 项       | 内容                                                                                                                                                                                                                                                                                      |
| ------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 裁决      | **D7**：在 `replace` 之外新增并存的「部分恢复（partial）」——导出侧按段勾选、未勾段目标机原样保留；全站备份包 `PACK_VERSION` **1 → 2**，v1 全站包明确拒绝并指路重新导出，**不写兼容适配层 / 迁移窗口**；E36b 单任务配置包（`restic-web-config-export`）**不受影响**；载荷仍 **11 键**、不把 `cred.*` 独立成第 12 段                                                                    |
| 与 D6 关系 | **新增，不改写 D6 原文**。D6（2026-11-04）否决的是「旧**配置迁移**包的兼容窗口」；D7 作废的是「v1 **全站备份包**」——两者是不同包、不同端点，不构成推翻                                                                                                                                                                                           |
| 共识来源    | 2026-11-09 `/grill-with-docs` 会话 Q1–Q26（owner「达成共识」）；决策留痕 = `docs/archive/0001-全站备份分段选择.md`（已归档，标 `superseded by ADR 0002`；其粒度描述由 0002 取代，其余 A 级 26 条裁决继续有效）                                                                                                                                                             |
| 关键裁决摘录  | 四件套联动（仓库 / 备份任务 / 仓库密码文件 / 配置项）→ UI 收成 3 组开关；`rclone` 组不拆子项；未勾 = 保留；`admin` 未勾整行不动；`jobs`/`sessions` 清空与活跃作业 409 只由「① 数据四件套」是否勾选决定；`partial`/`sections` 纳入 AAD 并进审计 detail（连带 §3.1 S6 / `AGENTS.md` 红线 5 / `verify_redlines.sh` 三处同步）；`passfiles` 与 `repos` 段口径对齐（含归档仓库、缺失 fail-closed） |
| B 级     | **已立项（2026-11-09）**：`docs/adr/0002-条目级选择.md`（Status accepted）取代 0001 的粒度描述并归档 0001；见 §10.3.2 **D8** 登记行。讨论留痕见 `docs/讨论记录-B级关系拆段-2026-11-09.md`                                                                                                                                                                                    |
| 状态      | **A 级 W1–W6 全部完成（2026-11-09，owner「按甲从 W1 开始」逐波开工至「开工W6」）**：W1 契约与包格式 / W2 后端服务与 DB / W3 前端与 i18n / W4 测试与红线 / W5 文档校准 / W6 验收（WSL 全量门禁复核 + 真机 17/17 PASS）全部落地并经 WSL + 真机验证，逐波验证结论见 §10.8.5。D7 裁决原文不变；B 级 W-B1–W-B3 仍待排期。**〔2026-11-10 已被 §10.9 取代〕**AI 不自行提交 / push                                                                                                                                                                                   |
| 产物口径例外  | 两份专题材料（`docs/讨论记录-B级关系拆段-2026-11-09.md`、`docs/说明-E36b单任务配置包半成品-2026-11-09.md`）由 owner 2026-11-09 **明确授权**入 `docs/` 暂存，属 §10.4「产物一律落 `D:\agent\tmp`」纪律的一次性例外，登记备查；共识清单仍按纪律留在本机临时目录、未入库                                                                                                   |


### 10.3.2 追加裁决 D8（2026-11-09，B 级条目级选择共识 · 登记行）

| 项 | 内容 |
| --- | --- |
| 裁决 | **D8**：B 级条目级选择 = 「备份包内容的筛选器」，是 A 级 partial 的下钻——落在同一张卡、同一套三端点，`mode` 不新增第三取值，载荷仍 11 键；`sections` 扩成「段 → 条目」两级，敏感键按密钥源组聚合、原始 key 名不外显（S3）；`inspect` 纯展示包内容、不做两侧对比；审计只记每段选中条目数、不记 ID。可展开 `repos[]`/`tasks[]`/`config[]` 三类 |
| 与 D7 关系 | **新增，不改写 D7 原文**。D7 定 A 级段级；D8 定 B 级条目级并**校准** A 级 Q11「未勾段原样保留」为「在 A2 干净实例前提下 = 不写入、不构成合并语义」 |
| 与 ADR 0001 关系 | `docs/adr/0002-条目级选择.md`（accepted）**取代** 0001 的粒度描述；0001 标 `superseded by ADR 0002` 并归档至 `docs/archive/0001-全站备份分段选择.md`（正文不动，其余 A 级 26 条裁决继续有效） |
| 剪枝 / 推翻登记 | 剪掉 Q8′（逐条对比覆盖）、Q9′ 甲乙（冲突决策）、Q11（repos 冲突 422）、Q16（删除旧目录，owner 放弃）；Q10（0002 递进补充不取代）由 Q12=② 推翻并在共识清单登记；Q14 UI 文案三版重写、以第三版为准 |
| 共识来源 | 2026-11-09 `/grill-with-docs` 会话 B 级 Q1–Q16 + B-S1–B-S3（owner「达成共识」）；完整清单《B级-最终共识与裁决清单.md》按工作区约定暂存本机临时目录、未入库 |
| 状态 | **B 级共识已达成、实现待排期、代码尚未落地**（A 级 W1–W4 已实施，见 §10.3.1 D7 与 §10.8.5）。`_occupied`/`acknowledge` 代码一行不动（Q13 乙），仅 UI 文案按 Q14 第三版补写；按 `AGENTS.md` 工作流 §4.3 步骤 3，开工前须 owner 单独裁决生效；AI 不自行提交 / push。**〔2026-11-10 已被 §10.9 取代：条目级选择被「恢复单元」取代〕** |

### 10.4 全局纪律（贯穿 W1–②）

- **提交**：Conventional Commits，按特性拆分、**单次合入 ≤400 行 diff**（豁免 `tests/**`）；**AI 不自行提交、不自行 push**（`AGENTS.md`），每波完成后报改动清单由 owner 审查提交。`git add` 路径一律用仓库根口径 `web版/...`（相对 `web版/` 会按上级仓库根解析命中错文件）。
- **权威优先改**：红线 / 错误码 / 配置键 / 阈值变更，先改 `docs/代码审查规范.md` §3.1·§3.2 与 `docs/架构设计文档.md` §5.0·§4.3，再同步 `AGENTS.md`、`scripts/verify_redlines.sh`、`docs/文档管理规范.md` 登记行（§7 第 2、3 条）。
- **测试**：Windows 受限令牌下 `pytest` 的 `tmp_path` 夹具成批 ERROR（`WinError 5`），须按 `docs/工作区与同步约定.md` 走 WSL 或完全权限重跑再下结论。
- **产物**：AI 生成的中间产物 / 临时文件一律落 `D:\agent\tmp`，不散进工作区。
- **每波复核**：`bash scripts/verify_redlines.sh`；`schema.d.ts` / `openapi.json` 变更须与后端契约同批重生。**红线计数口径**：历史条目（W0–W5）记 `19/19`，是当时脚本含 G8 `.dockerignore` 一致性校验（需 python 解释器）可跑时的口径；**2026-11-08 阶段 ② 在 WSL 原生副本实测为 `18/18`**（G8 因该环境无 python 解释器显示 ○ 跳过，脚本静态 `ok()` 断言恰 18 项）。**〔A 级 W4 校准〕** 新增 Q14 反向锚点后脚本 `ok()` 断言 18 → **19 项**（不含条件性的 G8），故 2026-11-09 起 WSL 实测 `19/19`（G8 因无 python 显示 ○ 跳过）；Windows 有 python 时含 G8 为 **20/20**。W4 / W6 记录的 `19/19` 即 WSL 口径。各值均为「全部通过」，非通过率下降；引用时按各自环境口径，勿混用。

### 10.5 W4 审查后收口（2026-11-07，非版本变更）

双轴审查（Standards / Spec）后按「实现侧自发修复、不自行改设计结论」口径收口 **Standards 全部 7 项**：

1. **A1 分层**：路由层不再持有 `db` 句柄——`user_version()` 收进 `parse_site_pack_for_app`，`inspect` / `import` 共用一处取数；
2. **单波 ≤400 行**：§10.4「单次合入 ≤400 行」为**建议**（规范 §4.4 原文）；owner 2026-11-06 已裁决 8 个真超「维持现状 + 差异登记」（其中 `33a52fd` 即 `openapi.json` 363 行），但明示「**后续新提交仍按 ≤400 行在实现侧拆分**」。W4 已于 2026-11-07 提交（见下条）：按该裁决在实现侧拆为 W1 / W2 / W3 / W4 / 文档登记 5 个特性提交（另 1 个 `chore(gitignore)`），契约重生随 W4 同批；2 个提交的非测试 diff 仍 >400（W3 服务层单文件 1039 行、W4 生成契约合计 775 行），按 owner 2026-11-06 裁决口径「维持现状 + 差异登记」落痕于 `CHANGELOG.md` 2026-11-07 段，不事后重写历史。
3. **文档声称 = 代码现实**：架构 §5.0 的 `SITE_PACK_INVALID` 端点表述由「`/export` 与 `/import`」修正为「`/inspect` 与 `/import` 的包解析路径」（`export` 不解析包）；§5.1 E70 措辞按 §4.2 owner 裁决改为「不改动任何业务数据/业务文件；`create=True` 试建目录 + 临时探针即删属能力探测」。两处均为**措辞校准**，不改设计结论。
4. **Duplicated Code / Shotgun Surgery / Middle Man**：删去服务层 `TargetSummary` dataclass 与 `target_summary_dict` 转发层，`describe_target` 直接构造唯一真源 `SiteTargetSummary`；`summarize_pack` 直接返回 `PackSummary` 实例，路由层不再 `Model(**…)` 包一层；字段集一致性由 3 条新增单测锁死。
5. **Speculative Generality**：删除三端点冗余的 `session: SessionContext = Depends(require_session)` 与紧随的 `del session`（`_PROTECTED` 已挂鉴权）。
6. **Data Clumps / Primitive Obsession**：新增 `SiteCounts`（`repos/tasks/config_keys/passfiles/rclone_conf_included/rclone_pass_included`），export 审计、import 审计、导入报告 `applied` 三处统一经它派生，审计 detail 只经 `audit_detail()` 产出。
7. **Duplicated Code**：`inspect` / `import` 的「读 `user_version` + `parse_site_pack`」两行收敛到 `parse_site_pack_for_app`。

验证：`ruff check app tests` 全绿；`test_site_backup.py` + `test_api/test_site_backup_api.py` **65 passed**（含 3 条单一真源回归）；`verify_redlines.sh` **19/19**；WSL 全量 pytest **1391 passed**。

### 10.6 W4 审查后 Spec 轴收口（2026-11-07，非版本变更）

按规范 §4.3 步骤 3「文档超前 / 实现偏离一律提交 owner 裁决，裁决前不合并」，owner 指令「Spec 7 项修了」后分两类处置：

| # | 审查项 | 裁决 | 落点 |
|---|---|---|---|
| 1 | §4.7「返回目标现状摘要」缺失 | **改代码** | `SiteTargetNotEmptyError.data.target = summary.model_dump()`（只含计数/布尔/活跃作业清单，无凭据） |
| 2 | §1.5 活跃作业缺任务名/开始时间 | **改代码** | `describe_target` 经 `TaskRepo.get(job.task_id)` 取名，`started_at` 回落 `created_at`，格式 `任务名（类型，始于 时间）`；手动作业回退「作业 <id 前 8 位>」 |
| 3 | §2.4「前置拒绝：不解密」 | **改文档降级** | `schema_version` 位于加密载荷内（§2.3），不解密物理上读不到；§4.3 表序第 5 步本就在解密后。校准为「不写入；解密后、任何写入之前拒绝」，不改包格式、不把 schema 提到明文头 |
| 4 | §4.2 `SiteInspectRequest.password: str` 骨架简写 | **改文档降级** | 实现为 `Field(min_length=1, max_length=256)`，与 §3.2 导出口令同口径、空口令 422；属骨架省略的字段约束而非规格外能力，同步骨架 |
| 5 | §5.3 审计 detail 计数列表 | **改文档降级** | 原列 5 项，实现含 `rclone_pass` 布尔（Q2「是否含加密口令」可审计）+ `mode` / `rollback_dir`；S6 v1.20 权威口径即「各段计数、模式与回滚点目录名」，同步 §5.3 而不删字段 |
| 6 | §4.2/§4.7 `acknowledge` 比对载荷内 `created_at` | **改代码** | `assert_target_ready(expected_created_at=...)`，路由层从 `payload.pack["created_at"]` 传入；载荷内值仅作无包对象调用时的回落。新增「重封包（内层 ≠ 外层）」回归证明分流 |
| 7 | §4.5 第 6 步提交标记顺序 | **改代码** | `_mark_committed` 提到 DB 提交**之后**、`_reload_rclone_password_env` / `_hot_reload` **之前**；env 重建抛 `OSError` 时不再留 `phase=prepared`（避免启动期假「新密码文件 + 旧 DB」告警诱导人工误回滚） |

**新增回归 5 条**（`tests/test_api/test_site_backup_api.py`）：`test_target_not_empty_returns_target_summary`、`test_acknowledge_must_match_outer_created_at`、`test_acknowledge_uses_outer_even_when_payload_created_at_differs`、`test_active_job_report_has_name_type_and_start`、`test_env_rebuild_failure_does_not_leave_prepared_state`。

验证：`ruff check app tests` 全绿；`test_api/test_site_backup_api.py` **20 passed**、`test_site_backup.py` + `test_site_repo.py` **60 passed**；契约/字段名门禁 3 passed；`verify_redlines.sh` **19/19**；WSL 全量 pytest **1396 passed**。

### 10.7 W5 落地与真机验收（2026-11-08，非版本变更）

> 触发：owner「全站数据备份与恢复设计方案开始w5」→「做真机测试」→「第2条 不拆分」→「按建议修 401 缺陷」。本节只记**落地事实与处置**，不改 §0–§9 设计结论与 D1–D6 / Q1–Q7 裁决。

#### 10.7.1 W5 交付（前端）

| 类型 | 文件 | 内容 |
|---|---|---|
| 新增 | `frontend/src/api/siteBackup.ts`（55 行） | E69/E70/E71 三接口，全部走 `http.ts::request` 唯一出口；导出 `SITE_PACK_FORMAT` / `LEGACY_CONFIG_PACK_FORMAT` 两个字面量常量 |
| 新增 | `frontend/src/pages/settings/sections/SectionSiteBackup.vue`（580 行） | 「全站备份 / 恢复」卡：导出 / 预检 / 导入三段式；§5.5 两条提示为常驻 `n-alert` + 正文（非可折叠） |
| 新增 | `frontend/src/api/__tests__/siteBackup.spec.ts`（6 用例、160 行）/ `frontend/src/pages/settings/__tests__/site-backup-card.spec.ts`（9 用例、355 行） | 契约面与页面接线面分开看守；两 spec 共 515 行 |
| 改动 | `frontend/src/api/types.ts`（+107） | 8 个契约类型，字段名与后端 `api_schemas` 逐字段对齐 |
| 改动 | `frontend/src/i18n/locales/{zh-CN,en-US}.ts`（+88 / +85） | `settings.siteBackup.*` 各 72 键，双向差集为空 |
| 改动 | `frontend/src/pages/settings/index.vue`（+10/-3） | 分区导航项 `siteBackup`（位于 password 与 transfer 之间）+ 分区渲染 |
| 改动 | `frontend/src/__tests__/settings-scoped-styles.spec.ts`（+1） | 新分区纳入既有样式归属护栏 |

**契约重生无 diff**：`scripts/gen-openapi.py`（paths 76 / schemas 119）与 `pnpm run gen:api` 均与 W4 入库版本**字节一致**——W4 提交 `2cb663a` 已把三端点生成进 `openapi.json` / `schema.d.ts`，故 W5 的「重生」表现为「执行了但无改动」，这是契约已对齐的证据，不是漏做。

**差异登记（≤400 行）**：按 `git show --numstat 4963bb9` 实测，本波 13 个文件合计 **+1537 / −4（净 +1533）**；其中非测试文件 9 个 **+952 / −3（净 +949）**。行数以该提交为锚：`wc -l` 实测 `SectionSiteBackup.vue` **580 行**、`siteBackup.spec.ts` **160 行**、`site-backup-card.spec.ts` **355 行**（两 spec 共 **515 行**）；三个新增文件 580 + 515 + 55 = **1150 行**。owner 2026-11-08 明确「第2条 不拆分」，按规范 §4.4「维持现状 + 差异登记」落痕于本节与 `CHANGELOG.md`；记名事实：超限主体是 `SectionSiteBackup.vue`（单页三段式 + 报告区）与其测试，横切按「导出 / 预检 / 导入报告」拆提交会破坏同一文件的可回滚原子性。**口径（2026-11-08 更正）**：原记「568 行 / 两 spec 共 444 行 / 新增约 1067 行」系登记偏差，本表按 `4963bb9` 实测更正；W5 之后审查修复引入的 UI 提示与单测行数属后续改动，另见文首附记八，不回写本交付表。

#### 10.7.2 真机验收（WSL 独立实例，非容器）

方法：A 机 = owner 已起的 `:5173` + `:8000`（真实数据）；B 机 = WSL 内**独立 `DATA_DIR`** 的第二个后端实例（`:8001`）+ 静态代理（`:5174`），走完首启后导入；C 机 = 原生 ext4 实例，用于验证文件权限不受 9P 影响。临时产物全部落 `D:\agent\tmp`。

**断言 41 项：39 PASS / 2 FAIL**。通过的验收面（择要）：

- 包外层恰五键（`format`/`version`/`created_at`/`encryption`/`payload`）、载荷为密文串、`format = restic-web-site-backup`；全包无管理员明文口令、无 `conf-backup`（§6.4-7）。**〔D7 校准〕** 该断言在 v2 包格式下已不成立：外层改为 **七键**（新增 `partial` / `sections`，Q21 一并纳入 AAD），W1 起生效；本条保留为 v1 时期的历史断言。
- 旧配置迁移包：**就地拒绝 + 指路文案 + 零 `/site-backup/` 请求**（D6）。
- conf 加密态不一致 → 预检 `blockers` 非空 + 「执行整机替换」禁用（§6.4-6 反例）。
- 预检零写入、不留审计（`inspect` 前后 DB 行数 / 密码文件 / conf 字节相等）。
- ConfirmGate 三门：错词禁用、对词放行、终态按钮；`acknowledge` 逐字等于**包外层** `created_at`。
- 导入后 `repos` / `backup-tasks` / `config` 与 A 机**逐字段一致**；执行态字段按 §4.4 重置（`last_run_at = null`、`dry_run_pending = false`）；`sessions` 清空、旧会话 401、可用包内管理员口令重登。
- 仓库连通性 `GET /api/repos/{id}/status` → `connected: true`（密码文件已就位）；密码文件 sha256 与源机逐字节一致；原生 ext4 下权限 `0600`（9P 上显示 777 属挂载特性，非代码问题）。
- 连导 4 次 → `site-restore/` 恰保留 **3** 个（§6.4-5）。
- **§6.4-6 加密态端到端**：加密态包 → 加密态目标机 → 导入后 `rclone.conf` 与 `rclone.pass` 的 sha256 与源机逐字节一致，`rclone listremotes` 成功（证明 conf 与口令配对可用）。
- 审计 `site.import` detail 只含各段计数 / `mode` / `rollback_dir`，无任何凭据（S3/S6）。

**2 项 FAIL**：

1. **探针口径错**（非产品问题）：`B 导入前为干净目标机` 首轮因调试导入残留判 FAIL；彻底清空 B 后重跑 PASS（`repos=default`、`tasks=0`）。
2. **真实缺陷 · 导入报告被 401 跳转冲掉**（已修复，见 §10.7.3）。

#### 10.7.3 缺陷与修复：导入成功后报告被后台轮询 401 冲掉

**现象**（Playwright 稳定复现 3 次）：导入成功 → 报告区渲染出计数与回滚点目录 → **约 7.7 秒后**页面被踢到 `/login?redirect=/settings`。

**根因**：导入成功后服务端已清空 `sessions`（§4.6 设计如此），而顶栏两个 15s 轮询（`BasicLayout.vue` 的 `repoStatusQuery` / `activeJobsQuery`）继续发起请求；`http.ts` 的 `UNAUTHORIZED` 分支对所有 401 一视同仁地 `clearMe()` + `redirectOnce(onUnauthorized)`，没有「这次登出是我自己造成的」这一豁免。后果是**用户还没来得及记下 `回滚点目录名`**（误导入后唯一可回退依据）就被甩走，且快速复导时报告区会叠出多条「前往登录」。

**修复（方案 2 + 方案 1 组合，两处都改）**：

| 层 | 改动 | 作用 |
|---|---|---|
| 治本 | `BasicLayout.vue`：`const authReady = () => ui.me !== null`，两个轮询各加 `enabled: authReady` | 会话作废即停轮询——作废的会话没有可轮询的东西，继续问只会制造 401 噪音 |
| 保报告 | `stores/ui.ts`：新增 `suppressAuthRedirect`（默认 `false`）+ `setSuppressAuthRedirect()`；`api/http.ts` 的 401 分支在该位为真时**只 `clearMe()` 不跳转**；`SectionSiteBackup.vue` 导入成功且 `logged_out` 时置位，`goLogin()` 与 `onUnmounted()` 复位 | 报告留在屏上直到用户读完；界面状态仍诚实（不假装还登录着） |

**为何不吞 `clearMe()`**：缺陷实质是「报告被冲掉 + 用户被甩走」，不是「会话态没清」。抑制位只管「跳转」这一半，保证抑制期间 UI 状态仍然真实。

**三道复位（防全局污染）**：点「前往登录」先清再跳；组件卸载兜底清（用户切分区 / 关标签 / 改地址）；默认 `false` 使未导入过的场景零影响。

**新增回归 5 条**：`http.spec.ts` 2 条（标志置位 → 不跳转但仍 `clearMe`；未置位 → 行为与修复前一致，防把普通 401 也吞掉），`site-backup-card.spec.ts` 3 条（导入成功置位；点「前往登录」复位；卸载兜底复位）。五条均做过**反向验证**（把抑制分支改成 `if (false && ...)` 或用例删掉置位语句 → 对应用例 FAIL），非恒真断言。计数按 `4963bb9` 提交内 `grep -cE` 实测：`http.spec.ts` 7 条（其中新增 2 条）、`site-backup-card.spec.ts` 9 条（其中新增 3 条）。

**验证**：`vue-tsc` exit 0；前端全量 **66 files / 627 tests passed**（基线 622 → +5）；`vite build` ✓ 9.65s；**真机回归 10/10 PASS**——导入后停留 25s（跨过一个 15s 轮询周期）报告与回滚点目录仍在屏上、URL 停在 `/settings`，点「前往登录」正常离开，离开后未登录访问受保护页仍自动回登录页（抑制位已复位），`pageerror = 0`。

#### 10.7.4 容器形态补充验收（2026-11-08 当日续做，§6.4-2 容器部分）

**动机**：10.7.2 的 B 机是 WSL **原生进程**（`DEPLOY_MODE=host`），未覆盖 `DEPLOY_MODE=docker` + 卷挂载 + `PASSFILE_ROOT=/repos` 分离卷的真实形态，§6.4-2「新建空 `/data` 起容器」只到「空数据目录起独立实例」。本轮补做容器形态。

**方法（不重建整套镜像，原因见下）**：`node:22` 基础镜像本地缺失、拉取在网络受限环境下不可行（实测构建卡在 layer 下载 ~950s 仍未完成），故采用**分层镜像**——`FROM dolphin738/restic-web:1.0.0-restic0.19.1`（含 restic/rclone/已锁 Python 依赖），仅 `COPY` 本轮源码 `backend/app` 与 `frontend/dist`。这样验证的是**运行时行为**（路径白名单、卷挂载、文件权限、热生效），不验证镜像构建流水线本身——后者由 CI `scripts/ci-docker.sh` 负责，不是本方案验收项。

**环境**：A（源机）容器 `:18001`，`/data`、`/repos`、`/etc/rclone`、`/repo`、`/sources` 五个卷；真实数据 = 2 个本地仓库（`r1`/`r2`，`restic init` 成功）+ 2 个备份任务 + **各跑过一次真实备份（job `success`，各 1 个快照）** + `default` 仓密码文件。C（目标机）容器 `:18002`，独立空 `/data` 与空 `/repos`，但挂同一个 `/repo` 存储（§6.4-2 明写「请在目标机先把仓库挂好」）。

**结果（全部 PASS）**：

| 验收点 | 结果 |
|---|---|
| 干净容器首启 → 一次性随机密码可取 + 改密 + 登录 | PASS（`bootstrap=200`，改密 200） |
| 导入前目标机为干净态（仅 0002 预置 `default` 行、`passfile_status=missing`） | PASS |
| 预检 `blockers=[]`，包摘要 3 repos / 2 tasks / 3 passfiles / conf included | PASS |
| 导入 `applied` = repos 3 / tasks 2 / passfiles 3 / rclone_conf 1；`logged_out=true` | PASS |
| `GET /api/repos` 与 `GET /api/config` 与源机**逐字段一致** | PASS |
| 备份任务仅执行态字段不同（`last_run_at`/`last_result`/`status`/`prune_due`），配置字段全等；符合 §4.4「jobs 不随包迁移、导入强制重置」 | PASS |
| `GET /api/repos/{id}/status` → `r1`/`r2` 均 `connected:true`，`snaps=1`；`/api/snapshots` 能列出快照 | PASS（证明密码文件已就位、仓库真的连上） |
| 密码文件 sha256 与源机**逐字节一致**（`r1`/`r2`/`default` 三个） | PASS |
| 容器内文件权限 `-rw-------`（`0600`）×4（三个 password + conf） | PASS |
| 回滚点：连导 6 次后 `/data/site-restore` **恰 3 个** | PASS |
| 审计 `site.import` detail = `{config_keys, mode, passfiles, rclone_conf, rclone_pass, repos, rollback_dir, tasks}`，**无任何凭据** | PASS（S3/S6） |
| **§6.4-6 加密态端到端（容器）**：源机启用 conf 加密 → 导出 → 目标机启用加密态 → 预检 `blockers=[]` → 导入后 `rclone.conf` 与 `/repos/rclone.pass` sha256 与源机逐字节一致，容器内 `rclone listremotes` 成功 | PASS |
| 容器内 UI 全链路（镜像内 `/app/webroot` 提供 SPA）：登录 → 卡片 → 预检 → ConfirmGate → 导入 → 报告 | PASS（导入 244ms） |
| **401 修复在容器内同样生效**：导入后停留 25s 跨过一个 15s 轮询周期，报告与回滚点目录仍在屏上、URL 停 `/settings`，噪音 401 仅登录前 2 条 | PASS |

**结论**：§6.4-2 的容器部分**已补全**，§6.4 七条在容器形态下亦全部通过。

#### 10.7.5 仍未收口的边界

- **镜像构建流水线未在本轮验证**：分层镜像只验运行时（见上「方法」），完整 `docker build` 由 CI 负责；本轮 `docker build` 因 `node:22` 基础层拉取不可用而中止（非代码问题）。
- ~~方案 2 的 `enabled` 门无单测~~ → **已于 2026-11-08 补上**：`frontend/src/layouts/__tests__/BasicLayout.polling.spec.ts`（3 用例，业务代码零改动）。用 `vi.useFakeTimers` + `advanceTimersByTimeAsync(15_000)` 锁死三件事——①已登录推进 15s 两函数**严格增长**（证明轮询在跑，门不是一律关死）；②跑过一轮后 `clearMe()` 再推进 30s **次数完全不变**（缺陷现场最小复现）；③挂载即未登录则**一次都不调**。反向验证三种删法（仅删 `activeJobsQuery.enabled` / 仅删 `repoStatusQuery.enabled` / 两处全删）均使 ②③ FAIL，证明两处门被**独立覆盖**。前端全量由此 **67 files / 630 tests passed**（+1 file / +3 tests），Windows 与 WSL 两侧数字一致。
- ~~G1 仍待 owner 确认~~ → **G1 已达成（2026-11-08）**：①真机验收通过（WSL 原生 + 容器两种形态）②owner 明示确认「确认 G1 达成」。两要件齐备，**阶段 ②（上线即删）的前置条件已满足**，但拆除动作仍须 owner 另行下指令后才执行（遵守 §7.1「破与立同一批次」与工作流「AI 不自行决定合并时机」）。
- **证据归属（2026-11-08 补注）**：§10.2 W6 行与本节所记「§6.4 7/7、1399 pytest、630 vitest、19/19 红线、容器 E2E、G1」数字与结论均属实，证据分别归 W1–W5 代码提交、WSL / 容器仓外真机验收记录与 owner 签认；本轮文档 diff 不含新的代码或真机证据，不应读作「本次 diff 自带代码证据」。

---

### 10.8 D7 / D8 实施阶段计划（2026-11-09，owner「D7、D8 生效」· 待审阅）

> 触发：owner「D7、D8 生效，需要先把 A 级 W1–W6 → B 级 W-B1–W-B3 整理成文档吗」。按 §10 先例（附记：owner「先把阶段实施计划写入文档，让我看了后再动手实施」）与《文档管理规范》§1 硬规则 3，本节**只增排期层（WHEN / 顺序 / 门禁），不改 §0–§9 设计结论、不改写 D7 / D8 原文**；引用锚点沿用文首「符号名为主、行号为辅」。
> 状态：**owner 已裁决 D7 / D8 生效（2026-11-09）**；本节为**当时的排期层**，其「待 owner 审阅 / 审阅通过前不写实现代码 / A 级零落地」是 2026-11-09 排期定稿时的快照。**〔A 级 W5 校准〕** owner 已下「按甲从 W1 开始」并逐波开工，**A 级 W1–W4 已实施**、代码基线已由两次提交 + 工作区改动取代（现行 `mode: Literal["replace","partial"]`、`PACK_VERSION=2`、`sections` 已落地）；**现行状态以 §10.8.5 为准**，本引言保留作历史留痕。
> 权威链：A 级 26 条裁决 = `docs/archive/0001-全站备份分段选择.md`（已归档，标 `superseded by ADR 0002`，除粒度描述外继续有效）+ 《全站备份分段选择-共识与裁决清单.md》（暂存本机临时目录、未入库）；B 级 Q1–Q16 + B-S1–B-S3 = `docs/adr/0002-条目级选择.md`（现行，accepted）+ 《B级-最终共识与裁决清单.md》（暂存本机临时目录、未入库）。两处共识清单按工作区约定不入库，本节是其排期层的**唯一入库出口**。

#### 10.8.1 前置与顺序（不可颠倒）

1. **D7 / D8 生效** —— 两批均属「文档超前 / 实现偏离」（`AGENTS.md` 工作流 §4.3 步骤 3），owner 2026-11-09 已明示生效；此前 0001 / 0002、D7 / D8 三处「实现待排期」状态由本节的「待审阅」承接。**〔A 级 W5 校准〕** A 级已按甲逐波实施（W1–W4），B 级仍待排期；此处的「待审阅」只对应当时的排期层，不再约束现行实现。
2. **A 级 W1–W6 必须先于 B 级** —— 002 是「A 级 partial 的下钻」，`sections` / 审计 `partial` / `PACK_VERSION=2` / `passfiles` 与 `repos` 口径对齐全是 A 级 W1 / W2 的产物；在零落地基线上先做 B 级等于把 A 级重做一遍且两班改同一批文件。
3. **`replace` 既有行为一个字节不动**（A 级 Q3）：所有新增能力都是「并存 + 下钻」，不是取代；`_occupied` / `acknowledge` 409 分支一行不动（B 级 Q13 乙）。
4. **两波连续改 `replace_all` 的处置 = 甲（推荐，待 owner 确认）**：A 级 W2 把「全清全插」直接写成**按段参数驱动**的清 / 插（而非写死段级），B 级 W-B2 只在其上扩展「段内条目过滤」，不推翻 W2 结构；避免乙（A 级写死、B 级重构）的返工。

#### 10.8.2 A 级 W1–W6（先做 · 来自 A 级共识清单第四节）

> **〔A 级 W6 校准 · 完成状态〕** W1–W6 **全部完成**（逐波验证见 §10.8.5 与 `CHANGELOG.md`；W6 真机 17/17 PASS + WSL 全量门禁复核）。下表为**当时的排期内容**，不因实施完成而改写；其中 W3 的「`owner_of()` / `keys_of()` 只读展示分组」按 Q22 / S3 落地为组名 + 段名 + 密钥源联动说明（不列具体 key 名），B 级 W-B1 再扩成两级明细。

| 波次          | 内容                                                                                                                                                                                                                                                                                       | 验证（每波的门）                                            |
| ----------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------- |
| W1 契约与包格式   | `SiteExportRequest` / `SiteImportRequest` 加段选择字段；`mode` 扩 `Literal["replace","partial"]` + 包标签与 mode 一致性 422；`PACK_VERSION = 2`、`_SUPPORTED_VERSIONS = {2}`、AAD 覆盖键集纳入 `partial` / `sections`（Q21）；重生 `openapi.json` / `types.ts` / `schema.d.ts`                                        | 契约门禁 `test_api_contract_sync`；前端 `pnpm run gen:api` |
| W2 后端服务与 DB | `collect_state` 按段采集（**按甲写成参数驱动**）；`replace_all` 按段清 / 插；`passfiles` 与 `repos` 段口径对齐（Q17 + Q23：含归档仓库、缺失 fail-closed）；`jobs` / `sessions` 清空与活跃作业 409 按 Q24 精确规则（只由「① 数据四件套」是否勾选决定）；`_snapshot_files` 的 `state.json` 加 `sections`；`SiteCounts.audit_detail` 加 `partial` / `sections`（Q14） | `ruff check app tests`；WSL 全量 pytest                |
| W3 前端与 i18n | `SectionSiteBackup.vue` 改 3 组开关（Q18：① 数据四件套 ② rclone 配置 ③ 管理员账号）+ `owner_of()` / `keys_of()` 只读展示分组（Q22）；预检 / `ConfirmGate` 加段清单 + partial 警告（Q7 / Q26）；`acknowledge` 维持逐字等于外层 `created_at` 不动（Q26）；中英 locale 新键                                                                         | `vue-tsc --noEmit`；`vitest run`                     |
| W4 测试与红线    | 5 个测试文件断言改写：`test_site_backup.py` / `test_site_backup_api.py` / `test_site_repo.py` / `siteBackup.spec.ts` / `site-backup-card.spec.ts`；其中「无第 12 个顶层键」「`set(parsed)==_PAYLOAD_KEYS`」两条**保持不动**（Q22 不拆段）；§3.1 S6 / `AGENTS.md` 红线 5 / `scripts/verify_redlines.sh` 三处同步（Q14）              | `bash scripts/verify_redlines.sh`；WSL 全量 pytest     |
| W5 文档与裁决留痕  | 本节 D7 状态由「待排期」改「已实施」；§2.3 / §2.4 / §6.4-1 / `:1006`（「包外层恰五键」被 Q21 打破）/ §10 校准；`架构设计文档.md` §5.1 端点面、`文档管理规范.md` §6 登记行、`部署指南.md` §7、`CHANGELOG.md`                                                                                                                                        | 文档编号锚点一致性                                           |
| W6 验收       | WSL 全量测试 + 真机 `http://localhost:5173/` smoke（登录口令由 owner 提供）；`dev-scripts/dev.sh restart backend`（9P 上 `--reload --loop none` 可能不生效）                                                                                                                                                     | 逐条对照本节各波验证列                                         |

#### 10.8.3 B 级 W-B1–W-B3（A 级全绿后才动 · 002 实施主体）

> **表头口径（2026-11-10 补，ADR 0003）**：本节所说的「B 级」是**功能档位**——A 级 = 段级、B 级 = 条目级——**不是 RPO / RTO 质量等级**。引用时必须连同这半句一起引，否则会被读成「恢复点目标 / 恢复时间目标分级」，从而误开一整串与恢复点、时间一致性有关的伪议题（A5「restic 数据不进包」会让 RTO 级别在事实上不可定义）。
> **落地语义的权威在 `docs/adr/0003-B级落地原子与回滚粒度.md`（accepted，2026-11-10）**：落地原子 = 闭包单元（`owner` 域替换 + 非敏感 `config` add-only）、回滚以「抄集 = 写集」为不变量、导出段级 / 导入条目级（导入 ⊆ 导出，越界 422）。**本节只承载排期（WHEN / 顺序 / 门禁），不因该裁决改写内容列**；两者的落地设计正文将在实现设计定稿后并入本方案新章（§10.9），届时统一措辞。**〔2026-11-10 已兑现〕** §10.9 已出；本节三行（W-B1–W-B3）**转为历史、不实施**。

| 波次                   | 内容（严格按 B-S1 / B-S2 / B-S3）                                                                                                                                                                                                                                                                                                                                                                                                   | 落点 / 验证                                                                                                                                                                                                                         |
| -------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| W-B1 契约与 `inspect`   | 把 A 级 W1 的 `sections`（段名列表）**扩成「段 → 条目」两级**：条目标识 = `repos[].id` / `tasks[].id` / `config[]` 非敏感 key；**敏感键不进明细**，新增 `cred_groups: ["repo1"]` 按密钥源组（B-S1）。`inspect` 改回「纯展示包里有什么」：按段列条目数 + 可勾选清单（repos/tasks 显示 name、config 非敏感显示 key、敏感键显示「repo1 的凭据组：N 项」聚合行），**不回任何值、不回目标机现状、不做两侧对比**（B-S2）。`SiteImportRequest` 显式加字段（`_Base` 的 `extra="forbid"` 须显式声明）                                                                      | `api_schemas.py` 的 `SiteExportRequest` / `SiteImportRequest` / `PackSummary` / `SiteInspectReport`；`site_backup.py` 的 `summarize_pack`；`routers/site_backup.py`；重生 `openapi.json` / `schema.d.ts` / `types.ts`；契约门禁 + `gen:api` |
| W-B2 落地语义            | 在 A 级 W2 的参数驱动结构上，把 `replace_all` 从「按段清 / 插」收成「**INSERT 选中条目、不删其余**」；目标机空库无冲突面、不做 upsert 冲突分支（A 级 Q7「upsert」措辞据此简化）；敏感键组由服务端 `crypto.keys_of()` / `owner_of()` 展开成具体 key 再写，**UI 不传原始 key 名**；`_prepare_config_rows` 预加密仍在事务外（A5 / C4）                                                                                                                                                                                       | `backend/app/db/repositories/site_repo.py:193-201`；`backend/app/services/site_backup.py:955`；`ruff` + WSL 全量 pytest                                                                                                             |
| W-B3 审计 / 回滚 / UI 文案 | 审计 detail 在 A 级 `partial` + `sections` 之外**只加「每段选中条目数」计数，不记任何条目 ID / key 名**（B-S3，S3 最小口径），连带 §3.1 S6 / `AGENTS.md` 红线 5 / `verify_redlines.sh` 三处同步；回滚点 `state.json` 的 `sections` 同口径只记段名 + 计数；**Q14 第三版 UI 文案**（Q13=乙 唯一代码外落点）：如实写明导入替换 DB 中的仓库 / 任务 / 配置 / 执行历史 + 覆盖包内携带的密码文件、restic 快照不随包迁移、恢复后仓库按包内 `url` 指向源机存储且可正常打开、**「请勿在恢复后对仓库执行重建」**、目标机导入前的旧数据如需清理应在导入前由宿主机手动完成（远程后端在存储侧清理）；`_occupied` / `acknowledge` **一行不动** | `SiteCounts.audit_detail` / `_snapshot_files`；`SectionSiteBackup.vue` + 中英 i18n；3 处红线同步；`vue-tsc` + `vitest run` + `verify_redlines.sh` + WSL 全量 pytest                                                                         |

#### 10.8.4 每波硬门禁（沿用 §10.4，逐波复核）

- **测试全在 WSL**：先按 `docs/工作区与同步约定.md` rsync 同步（排除 `node_modules` / `.venv` / `.git` / `dist` / `__pycache__`），再 `/home/AI-Coding/restic-docker-backup/web版/.venv/bin/python -m pytest -q`、`ruff check app tests`、`bash scripts/verify_redlines.sh`；Windows 受限令牌下 `tmp_path` 成批 `WinError 5`，不得据以结论。
- **契约重生**：后端改 schema 后 `backend/.venv/Scripts/python.exe scripts/gen-openapi.py` → `cd frontend && pnpm run gen:api`；`openapi.json` / `schema.d.ts` 必须与后端同批。
- **提交**：按特性拆分、英文 Conventional Commits、单次合入 ≤400 行 diff（`tests/**` 豁免）；AI 不自行提交 / push；`cnb` 不推。
- **真机**：`http://localhost:5173/` smoke；后端代码变更后 `dev-scripts/dev.sh restart backend`。
- **每波复核**：`bash scripts/verify_redlines.sh`（当前 19/19；历史 19/19 与 WSL 18/18 口径见 §10.4）。

#### 10.8.5 状态与 owner 审阅点

- **状态（2026-11-09 W6 验收完成）**：D7 / D8 已生效；owner 已下「按甲从 W1 开始」并逐波「开工 W3 / W4 / W5 / W6」，**A 级 W1–W6 全部完成**。原代码基线 `55c6c87`（A 级零落地）已由 W1 两次提交 + W2–W5 工作区改动取代；§10.8.1 第 4 条「甲（W2 参数驱动）」已按 owner 指令采纳并落地。
- **逐波验证结论（W6 收口复核）**：W1 契约重生 `test_api_contract_sync` + `gen:api` 前后字节一致；W2 `ruff` 全绿 + WSL 全量 pytest；W3 `vue-tsc --noEmit` exit 0 + `vitest`；W4 `verify_redlines.sh` **19/19** + WSL 全量 pytest **1428 passed**；W5 双文档编号锚点一致性（19/19 含该锚点）；W6 **真机 17/17 PASS**（三组开关 / 空包禁用 / 半包导出→预检→partial 导入→会话仍有效 / 全量包→replace 导入→报告跨 16s 轮询不丢→重登）+ WSL 全量门禁复核（pytest **1428 passed**、`ruff` 全绿、红线 **19/19**、`vue-tsc` 0 错、`vitest` **639/640**、契约重生一致）。
- **已知非阻塞项**：`vitest` 唯一失败 `page-render-smoke` P7「相对时间」为既有日期敏感缺陷（W1 前即存在、与本方案无关），按纪律另立、不在 A 级收口范围。
- **B 级**：W-B1–W-B3 待单独排期（A 级已全绿）；`SiteImportRequest.sections` 为契约占位（A 级不读），B 级扩成两级后生效。**〔2026-11-10 校准〕** B 级 W-B1–W-B3 **不再实施**：v2 以「恢复单元」取代条目级，`SiteImportRequest.sections` 契约随 v2 删除（见 §10.9.1 / ADR 0004）。AI 不自行提交 / push；W1–W6 改动全部留工作区待 owner 审查提交。

---

---

---

---
