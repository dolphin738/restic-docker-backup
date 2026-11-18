# 更新日志

本项目遵循 [Conventional Commits](https://www.conventionalcommits.org/) 提交规范，
版本采用语义化版本（SemVer）。仓库同时包含 `shell版本/` 与 `web版/` 两套实现，
下方版本记录以 **Web 版**为主。

## [1.1.0] — 2026-11-19（全站恢复能力 v2 + 依赖全量升级 + 发布收尾）

承接 v1.0.4 的正式发布版。本轮完成 v2 全站恢复重写、前后端依赖与构建 Node 全量升级到最新稳定版，并完成发布前收尾审查的全部必须项。

### 新增 / 变更

- **应用版本 1.0.0 → 1.1.0**（package.json / pyproject.toml / Dockerfile / compose 镜像 tag 四处同源）；此前 10 月已发布 v1.0.0–v1.0.4，本版承接其后。
- 前后端依赖与构建 Node 全量升级：前端 5 个 major（vue-router 5 / pinia 4 / vue-i18n 11 / vueuse 15 / vite 8）零业务代码改动；Node 22 → 26；TypeScript 因 volar peer 限制停在 6.0.3。
- CI 与镜像构建的 Node 版本对齐到 26，弃用已不随发行版分发的 Corepack，改用 npm 安装 pnpm 12.21.0。
- 镜像 LABEL 补全应用版本（`1.1.0-restic0.19.1`），compose 增加日志轮转上限（20MB × 5）。
- 新增面向使用者的 `web版/RELEASE_NOTES.md` 与 `docs/compose配置说明.md`（compose 模板精简至生效项，逐项说明移入独立文档）。

### 质量

- 后端 pytest 1744 passed、前端 vitest 763 passed（连跑 3 轮）、vue-tsc 0 error、契约重生零 diff、红线门禁 20/20。
- 生产镜像容器真机端到端验收 9 探针全 PASS，真实 API 主链路（bootstrap → 改密 → 建仓 → init → test → backup → 快照）全通。

## [1.0.3] — 2026-10-20（Web 版仓库页「目标位置」模块复刻）

按《UI全量改造方案》v1.7 §4.4 落地（对齐 Duplicati `destination.component`）；除一处后端防护外**零业务改动**，API 契约不变。

### 新增

- **仓库页两态交互**：列表态 ↔ 编辑态整页替换（不再叠加弹窗），字段组按所选存储类型动态渲染，地址由字段**组译**而非裸填（解析失败才回退原文输入）；常用值下拉点击输入框即展开且仍可手填。
- **新建态「创建并测试」单按钮**：后端 `testRepo` 读已落库配置，故顺序恒为「先建/先存 → 后测」，二合一避免「只建不测」的静默错地址。
- **审计日志中文化**：动作名 35 项中文映射（未收录回落原文）+ 筛选下拉「中文（原文）」+ 详情 JSON 转中文键值列表（布尔→是/否、耗时→`N ms`）。
- 仓库列表行与编辑卡头回显仓库 ID；点「管理」即自动选中该仓库的存储类型；「初始化仓库」移到每行「管理」旁且仅「有地址且未连接」时显示。

### 修复

- **S3 地址拼法错误（落库即错地址）**：restic 0.19.1 原生方言是 `s3:<服务器地址>/<桶名>[/<文件夹>]`（服务器地址与桶名之间是**斜杠**），此前按 `s3://bucket/...` 组译。界面字段改为「服务器地址（必填）+ Bucket + 文件夹路径」，路径为空时不补尾斜杠（与解析严格互逆）。八种类型逐一比对结论：**仅 s3 一种错误**，b2/gs/azure/sftp/rest/rclone/本地均符合 restic 原生。
- **退役两个死字段**：URL 的「区域（可选）」段与凭据键 `AWS_ENDPOINT_URL`（实证 restic 0.19.1 不读该变量、其 minio-go v7.1.0 依赖零引用）；区域语义归 `aws_default_region`。
- **rclone 探测 / restic 操作全部 500（Windows）**：裸 `uvicorn --reload` 强制 `SelectorEventLoop`，其 `create_subprocess_exec` 抛 `NotImplementedError`。四层防护——提示常量 `SUBPROCESS_LOOP_HINT`、rclone 探测降级为 `available=false` + 原因、restic 转 `ResticFailedError`、启动自检告警；**启动必须带 `--loop none`**（`dev-scripts/dev.ps1 restart backend` 已内置）。
- KPI 卡片布局：`n-space` 换 flex 行，消除 naive-ui vnode 克隆导致的按钮/内容重复渲染。

### 质量

- 前端 typecheck 0 error、vitest 33 例全通过、build 通过；后端 pytest 797 passed + ruff 0 error；新增护栏 `test_subprocess_loop_guard.py`（2 例）与 `audit-log-i18n.spec.ts`（3 例）。
- 依赖精确钉定：pytest==9.0.3 / cryptography==50.0.0（按发布版本升级），pytest-asyncio 上限放宽至 `<2`；uv.lock 重锁为标准 PyPI 源（此前腾讯镜像源重写已还原）。
- 安全加固：移除未声明 `bcrypt` 备降分支，密码哈希改为 argon2-only（历史 `$2b$` 哈希按不匹配处理，需重置密码）。

## [1.0.2] — 2026-10-19（Web 版第二轮功能面对齐）

按《UI全量改造方案》v1.5（owner 2026-10-19 恢复活跃，与《UI界面设计方案》分工 = 功能面 ↔ 视觉基线）落地 G1–G7 批次；零后端改动，API 契约不变。

### 新增

- **仓库维护分区（G6）**：repo 页 init / unlock / repair / 密钥轮换 / copy 收进「仓库维护」分区（先解释风险再给动作行）；补 **B3 recover 找回丢失快照入口**（G1，后端早已支持、前端此前零入口，ConfirmGate 关键词 RECOVER，入审计）与 **E25 清空本地缓存**第二入口（关键词 CLEAR）。
- **向导强门禁（G3/E1）**：新建任务第③步必须先通过连接测试（无逃生门），成功结论按仓库绑定缓存、切仓即失效；repo 页配置变更后旧结论作废，**init 前强制复验**（挡住「错误地址上凭空建仓」）。
- **向导步骤跳步 + 键盘可达（E3）**：步骤条可点击跳步（向后随意、向前逐级校验）；←/→ 翻步、数字键 1–5 直达。
- **离开保护（E2）**：路由级 + beforeunload 双层「未保存改动」确认，脏判定用基线快照（预填/草稿恢复不误判）。
- **口令强度条（G4）**：导出口令实时强度分级（≥10 位门槛，纯本地判定）+ 强随机口令生成（`crypto.getRandomValues` + 每类字符保底 + Fisher-Yates + rejection sampling 无偏）。
- **调度摘要（G5）**：当前调度一句话回读，aria-live 即时播报（星期名与 cron 标准 0=周日 语义对齐）。

### 修复

- 任务历史筛选下拉漏 `repair` / `recover` 两类（与后端 JOB_TYPES 白名单对齐，G2）——此前这两类历史任务只能靠「全部」混看。
- vue-i18n 消息文案裸 `@` 引发编译错误——转义并新增消息语法静态护栏。
- 移动端走查修复：表格 `scroll-x` 横向滚动、固定宽溢出、步骤条滚动（桌面零漂移）。

### 无障碍

- 全站 aria 盘点收口：图标按钮与 n-switch 补齐 aria-label（读屏唯一线索），并以**静态扫描护栏**（a11y-baseline.spec）固化基线，防新增退化。

### 质量

- 红线 18/18、typecheck 零错误、vitest 12 文件 104 用例、构建通过；按《代码审查规范》§4.3 六步完成审查，3 个 nit 修复后交付。

## [1.0.1] — 2026-10-19（Web 版 UI 全量改造）

按 `docs/UI界面设计方案.md` v1.1（owner 2026-10-18 判定 UI 唯一权威）分批落地的界面改造，P0 前置验证 → P4 页面级五批交付；零后端改动，API 契约不变。

### 变更

- **视觉换肤（P1）**：主题令牌全量替换为靛蓝主色 `#3D5BD9` 体系（WCAG 2.1 AA 实测值），圆角 5→8px；新增 `fontFamilyMono` 等宽常量并收口全站 4 处硬编码；全局 `.code-text` / `.tabular-nums` 工具类。
- **布局与顶栏重组（P2）**：侧栏 232px 四组导航（看全局/备份任务/数据/管理），折叠态回退扁平一维；顶栏左右两区（页面标题 ↔ 仓库切换/状态/主题/语言/用户），主题三态改 NDropdown 图标按钮；登出并入用户菜单（dialog 二次确认）；移动态紧凑化（仓库切换器移入抽屉）。
- **状态标签收口（P3a/b/c，共 30+ 处）**：新建 `StatusTag.vue`（圆点 6px + 文案，五语义态，currentColor 零硬编码色），全站散落 `NTag type` 等价替换闭环；jobs `cancelled`、audit 无 type 等特殊语义逐点保留。
- **页面级（P4）**：仪表盘三卡合一为 KPI 状态带四格（仓库状态/快照数/运行模式/最近备份，count-up 一次性数字动画，`prefers-reduced-motion` 直切）；任务卡新增「7 天未跑」琥珀提示；设置页锚点目录（吸顶）+ dump 吸底保存条；新建任务向导草稿持久化（localStorage，只提示不自动回填，落库即清）。

### 修复

- `n-grid` 的 `responsive="screen"` 数字断点（如 `"2 900:4"`）永不命中的静默失效——dashboard / repo 两处改命名档 `2 l:4` / `1 l:2`（原写法从未生效）。
- 设置页锚点高亮固定判定线在页面滚到底时失效（末尾区块高亮卡住）——判定线改按视口高度自适应，锁定时长按滚动距离估算。

### 质量

- 红线机器校验 18/18、typecheck 零错误、vitest 9 文件 89 用例、构建通过；按 `代码审查规范.md` §4.3 六步完成审查（2 🟡 + 4 💭 修复、架构文档仪表盘结构行同步）。

## [1.0.0] — 2026-10-12（Web 版首个正式发布）

首个可部署版本，交付 P1「核心闭环」：鉴权 + 仓库配置 + 备份源 + 手动备份 + 快照浏览 + 恢复到时间戳子目录。

### 新增

- 仓库配置页状态卡新增**「初始化仓库」**动作：E30 显示未连接时出现（三步确认门，入审计）。
  此前 API 白名单虽有 `init` 任务类型，但 UI 无任何入口——本地路径仓库（`/repo`）不做 init
  就永远「未连接」，P1 本地仓库流程实际不可用（`AUTO_INIT` 仍归 P2 行为开关）。

- **路径选择改为「浏览 + 手动输入」双入口**（E33）：
  - 仓库地址在本地路径类型下新增「浏览路径 / 手动输入路径」双 Tab；浏览态提供容器根目录树、
    **挂载点快跳标签**（`/proc/mounts` 过滤伪文件系统得出）、面包屑、**点目录名即选为仓库地址**；
  - 备份源页树浏览支持**点目录名加入右侧已选**（三角形仍只负责展开/收起，两种手势不再打架），
    并在已选列表上方提供**手动输入路径**输入框（越界在 E31 dry-run 时被 `PATH_OUT_OF_PREFIX` 拦截）；
  - 后端新增 `GET /api/fs/browse`：容器文件系统单层只读列举，条目带 `is_mountpoint`，
    根目录请求额外回 `mounts` 快跳列表。与 E05 的差异：**无 `/host`|`/sources` 白名单**（仓库可落在
    `/repo` 或任意自挂点）、**回容器绝对路径而非 display_path**（`repo.url` 本就容器形态）。
    单层扫描与游标分页抽到 `services/dir_scan.py`，与 E05 共用（D8）。

- **鉴权与首启改密**（P1 第 0 项）：cookie session 登录（E01/E02/E03）、首启随机密码一次性展示
  （`GET /api/auth/bootstrap`，展示后 410）、强制改密状态机、管理员改密（E28）、登录失败递增锁定。
- **备份闭环**：目录浏览（E05）、配置读写（E06/E07）、策略读写（E08–E11，P1 仅默认策略可写）、
  触发任务（E12）、任务列表/详情（E13/E14）、SSE 进度流（E15，`Last-Event-ID` 断点续传）、
  取消任务（E16）、日志尾部（E27）。
- **快照与恢复**：快照列表（E17）、文件树（E18）、恢复到时间戳子目录（E19，**P1 唯一恢复路径**）。
- **仓库与排除集**：连通性测试（E29）、仓库状态（E30）、首备扫描范围预览（E31）、内置排除集只读（E32）。
- **前端**：Vite + Vue 3.5 + Naive UI，8 个核心页面（登录/首启/仪表盘/仓库/备份源/手动备份/快照浏览/恢复向导）。
- **镜像**：单容器 `python:3.13-alpine` + restic 静态二进制（`0.19.1`），含 HEALTHCHECK 与非 root 兜底。
- **CI**：CNB 手动触发流水线（`web_trigger`），后端 ruff + pytest、前端 vue-tsc + vitest + build、
  镜像构建并推送 CNB 制品库与 Docker Hub。
- **文档**：新增根目录 `README.md`、`web版/docs/部署指南.md`、`web版/docs/依赖升级指南.md`。

### 变更

- 应用版本口径统一为 `1.0.0`（原 `0.1.0` 为开发期占位），与 git tag 一致。
- `docker-compose.yml` 镜像名补全命名空间：`dolphin738/restic-web:1.0.0-restic0.19.1`。
- 部署模板与本地构建拆成两份：`docker-compose.yml` 移除 `build:` 段（只用已发布镜像），
  新增叠加文件 `docker-compose.build.yml`（`build:` 段 + 本地专用镜像名 `restic-web:1.0.0-local`）。
  修掉"本地构建产物顶替同名发布镜像、外观无从分辨"的隐患。
- 依赖安装改为 `uv sync --frozen`（`uv.lock` 锁定），CI 与 Dockerfile 同步，构建可重复。
- 分支模型收敛为**主干开发**（`main` 唯一长期分支，dev 分支已删除）。
- `scripts/`（宿主机侧校验脚本：`check_dockerignore.py` / `scan_image.sh` / `verify_redlines.sh`）
  排除出 Docker 构建上下文——Dockerfile 从不 COPY 它们，原先每次构建白白传输 27.7KB。
- `scripts/check_dockerignore.py` 新增 `--context`：无 docker 也能出"构建上下文体积账"，
  按顶层目录聚合、列出 `frontend/` 明细、标出"进了上下文却从不被 COPY"的目录，
  并单列"跨阶段 COPY"（如 `/fe/dist`）以区分"上下文来源"与"镜像内容"。
- 仪表盘「能力四象限」卡改为「运行模式」卡：只展示当前部署形态对应的模式
  （完整 / 全览 / 受限 / 沙盒，命名按"视野 × 恢复"能力形态），不再四格全铺；
  附"模式由部署形态决定，调整 compose 后重启容器生效"提示。
- `services/dir_scan.py`（新）：目录单层扫描 + 游标分页从 `routers/sources.py` 抽出为公共服务，
  E05 与 E33 共用同一实现；E05 侧测试替身从 `_scan_dir` 改为 `scan_dir_async`（异步组合优于同步注入）。

### 修复

- CI 首跑两处失败：`.gitignore` 的 `restore/` 误伤 `frontend/src/pages/restore/`（TS2307）；
  docker 段内联 shell 参数被吞（收敛为 `scripts/ci-docker.sh`）。
- 发布标签语义：`git describe --exact-match` + 构建前 `git fetch --tags`，
  保证仅对已打 tag 的 commit 产出双版本标签 `<应用版本>-restic<restic版本>`。
- **镜像不含前端产物、后端无静态路由，浏览器打开首页返回 `{"code":"NOT_FOUND"}`**（P1 页面完全不可用）：
  - Dockerfile 新增 `frontend-build` 阶段（`node:22` + pnpm `--frozen-lockfile` + `pnpm run build`），
    产物 COPY 进运行时的 `/app/webroot`（构建期依赖不进最终镜像）；`.dockerignore` 放开 `frontend/` 源码；
  - 后端新增 `settings.static_dir`，`create_app()` 在业务路由之后挂载 `StaticFiles(html=True)`，
    404 处理器仅对"GET/HEAD + 非 `/api` 前缀 + 末段无扩展名"回落 `index.html`（SPA 深链）；
  - 新增 `tests/test_api/test_spa.py` 8 例锁定边界（首页可达、深链回落、资源 404、
    `/api` 不被遮蔽、无 webroot 时仍是 JSON 404）。
- **容器日志没有时间戳，且应用启动日志被静默丢弃**：
  - uvicorn 默认 `log_config` 格式串是 `%(levelprefix)s %(message)s`，访问日志同样无时间字段，
    容器日志里无法判断时序（排查 SSE 断流、健康检查节奏、restic 长任务耗时全靠猜）；
    改为显式传入 `log_config`，default/access 两个 formatter 都带 `%(asctime)s` 与
    `datefmt=%Y-%m-%d %H:%M:%S%z`（带 `%z` 偏移，避免把容器 `TZ` 误读成 UTC），
    并保持 `disable_existing_loggers=False` 以免摘掉 root handler；
  - `logging.basicConfig` 原先在 lifespan 里调用，而 uvicorn 以 `app.main:app` 字符串**导入**本模块，
    导入期 root 尚无 handler → `create_app()` 与 `main()` 的 INFO 级启动日志被 lastResort
    按 WARNING 门槛丢弃（表现：容器里只看得到几行 uvicorn 日志）。改为模块导入期完成配置；
  - 新增 `tests/test_logging.py` 6 例锁定格式串、"导入期 root 已有 handler"与 `LOG_LEVEL` 生效。
- **保存仓库配置后，仓库状态卡仍显示「未连接」**：E30 有 30s 进程内 TTL 缓存，但 E07 配置写入
  不失效它、前端保存后也不重取 → 用户改完 `repo.url` 看到的还是旧状态（30s 内连手动「刷新」
  都是旧值）。修复：E07 写入即失效缓存；任务终态（init/unlock 改变仓库可连性）经 JobRunner
  新增的 `on_finish` 回调失效；前端保存成功后立即重取状态卡。
- 探测链路兜底：restic 二进制缺失/不可执行时 `run_json` 抛 `OSError` → E29/E30 直接 5xx；
  改为返回退出码 -1 的结构化失败（`failure_reason` 生成文案），维持"探测失败不 5xx"契约。

### 性能

- 镜像瘦身 `-25MB`：uv 二进制与其缓存在同一 RUN 层内"用完即删"（`pip uninstall uv`）。

### 许可证

- 项目改用 **GNU AGPL-3.0-or-later**（根 `LICENSE`，SPDX 标识进入 `pyproject.toml` /
  `package.json` / 镜像 OCI 标签）。

### 已知边界（P1）

- 无调度器（手动触发）；单默认策略；限速字段只读。
- 无覆盖恢复入口：恢复仅落地到 `/restore/<源目录名>-<时间戳>/`。
- 无通知、dump、缓存维护、审计日志页（均归 P2）。
- 前端 `naive-ui` 产物 chunk 约 472KB（P2 分包优化）。

> 预发布标记 `v1.0.0-p1`（2026-10-11，commit `a5d2d8c`）为 P1 代码冻结里程碑，保留于仓库历史。

## 基线

- `design-baseline-v2.3.4`（2026-10-10）：P1 设计冻结（方案 v2.3.4 + PRD + 架构设计文档）。
- `shell版本/`：独立交付的脚本方案，变更不纳入上方版本线（详见该目录自带 README）。
