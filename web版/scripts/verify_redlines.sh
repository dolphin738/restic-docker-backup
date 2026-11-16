#!/usr/bin/env bash
# 红线机器校验清单（规范 §3.1 / AGENTS.md 编号索引的自动化落地）
#
# 为什么有这个脚本：AGENTS.md 与 docs/代码审查规范.md 历史上多次漂移
# （曾整条缺失 S4/S5/S8、漏 cache.clear 与 login.failed、漏 /restore 前缀）。
# 「改一处必须记得同步另一处」是纯约定，靠人记必然失效——本脚本把红线
# 变成可执行断言，让「是否违反」从"靠人对照"变成"一条命令出结论"。
#
# 用法：
#   bash scripts/verify_redlines.sh          # 全部检查，有 ✗ 则退出码 1
#   bash scripts/verify_redlines.sh -v       # 附带打印命中的具体行
#
# 退出码：0 = 全部通过；1 = 存在 ✗ 违反项
#
# 注意：本脚本的排除列表已逐条实跑校准，避免把合规写法误判为违规。
# 新增豁免前请先确认排除理由成立，不要为"让检查通过"而放宽断言。
#
# ⚠️ 优先用 pytest 版门禁（不依赖 bash/wsl，CI 与代理沙箱可直接跑）：
#   cd backend && .venv\Scripts\python.exe -m pytest tests/test_redline_assertions.py -q
# 该版本与本脚本断言完全对齐，并修掉了本脚本的两处潜在误报：
#   ① A3 只扫代码（跳过注释/docstring），不会把 routers/sources.py 的 E31 散文当违规；
#   ② G8 以字节捕获 check_dockerignore.py 输出，不被 GBK 控制台编码崩溃误导。
# 本脚本保留作为「无 Python 环境时的兜底」与双保险。

set -uo pipefail

cd "$(dirname "$0")/.." || exit 1

VERBOSE=0
[ "${1:-}" = "-v" ] && VERBOSE=1

FAIL=0
PASS=0

# 报告一个违反项（命中即打印）
violation() {
  printf '  \033[31m✗ %s\033[0m\n' "$1"
  FAIL=$((FAIL + 1))
}

# 命中不违规（仅 -v 时打印明细，便于确认排除项是否该保留）
detail() {
  [ "$VERBOSE" -eq 1 ] && printf '    · %s\n' "$1"
  return 0
}

ok() {
  printf '  \033[32m✓\033[0m %s\n' "$1"
  PASS=$((PASS + 1))
}

section() {
  printf '\n\033[1m%s\033[0m\n' "$1"
}

# ---------------------------------------------------------------- 路径与前缀

section 'S1/A2 路径映射唯一实现点'

# 文件系统前缀字面量只允许出现在：settings.py（根路径定义）、
# constants.py（白名单常量）、exclusions.py（排除集派生）、path_mapper.py（校验实现）。
# A0 模式收敛（2026-10-17）后白名单只剩 /sources 与 /restore："/host" 已移出扫描模式——
# 任何位置再出现 "/host" 字面量即视为 host 模式复活，直接报违规。
# 注：routers/ 下的 "/restore"、"/sources" 是 **API 路由路径**，与文件系统前缀无关。
out=$(grep -rIn '"/host"\|"/sources"\|"/restore"' backend/app frontend/src --include=*.py \
      | grep -v settings.py | grep -v constants.py | grep -v exclusions.py \
      | grep -v path_mapper.py | grep -v 'routers/' 2>/dev/null)
if [ -n "$out" ]; then
  violation 'S1/A2 前缀字面量出现在豁免范围之外的位置'
  detail "$out"
else
  ok 'S1/A2 无越界硬编码前缀'
fi

# 前端复活探针（A0 补漏 2026-10-17）：上面只扫 .py，而 TS/Vue 用单引号——
# `INPLACE_TARGET_ROOT = '/host'`（api/restore.ts）曾因此漏过一版，前端原位恢复
# 全部 400 而单测全绿（spec 锁死了错值）。任何 '/host' 或 "/host" 命中即 host 复活。
out=$(grep -rIn "'/host'\|\"/host\"" frontend/src --include=*.ts --include=*.vue 2>/dev/null)
if [ -n "$out" ]; then
  violation 'S1/A2 前端出现 /host 前缀字面量（host 模式复活）'
  detail "$out"
else
  ok 'S1/A2 前端无 /host 残留'
fi

# ---------------------------------------------------------------- restic 参数

section 'S2 restic 参数白名单'

out=$(grep -rIn 'shell=True\|os\.system\|os\.popen' backend/app 2>/dev/null)
if [ -n "$out" ]; then
  violation 'S2 出现 shell=True / os.system / os.popen'
  detail "$out"
else
  ok 'S2 无 shell 注入面'
fi

# ---------------------------------------------------------------- 凭据泄漏

section 'S3 凭据零泄漏'

# 凭据出现在日志/打印语句中即为泄漏。注意排除常量定义与 getenv 本身。
out=$(grep -rIniE 'logger\.(debug|info|warning|error).*(RESTIC_PASSWORD|AWS_SECRET|token)' backend/app 2>/dev/null)
if [ -n "$out" ]; then
  violation 'S3 疑似把凭据/token 写入日志'
  detail "$out"
else
  ok 'S3 日志中未见凭据'
fi

# ---------------------------------------------------------------- 鉴权与首启

section 'S4/S5/S8 鉴权 · Origin · 首启门'

# 业务 router 必须挂 protected dependencies；health.py 免鉴权、auth.py 自身
# 是鉴权端点均为既定设计；__init__.py 是包声明不是 router。
missing=$(for f in backend/app/routers/*.py; do
  case "$(basename "$f")" in
    health.py|auth.py|__init__.py) continue ;;
  esac
  grep -q '_PROTECTED\|require_session' "$f" || echo "$f"
done)
if [ -n "$missing" ]; then
  violation 'S4 以下业务 router 未见 require_session/_PROTECTED'
  detail "$missing"
else
  ok 'S4 业务 router 均挂鉴权依赖'
fi

# SSE 与其他端点禁止 query token 鉴权。current_token/next_token 是 E28 改密的
# 合法业务字段名，不是鉴权 token，须排除。
out=$(grep -rIn 'token=' backend/app/routers 2>/dev/null | grep -vi 'current_token\|next_token')
if [ -n "$out" ]; then
  violation 'S4 routers 中出现 token=（疑似 query token 鉴权）'
  detail "$out"
else
  ok 'S4 无 query token 鉴权'
fi

# ---------------------------------------------------------------- 审计

section 'S6 审计只增不改'

# audit_logs 是 append-only，出现 UPDATE/DELETE 即破坏不变量。
# 唯一受控例外（规范 §3.1 S6 v1.11，R-020 审计保留策略落地）：
#   AuditRepo.purge_older_than —— 按保留期分批删除，仅由每日维护在归档成功后调用。
# 排除该单文件后仍要求其余代码面零 UPDATE/DELETE；audit_repo.py 内新增第二条
# 删除路径由代码审查（§4.6）人工拦截。
out=$(grep -rIniE 'UPDATE[[:space:]]+audit_logs|DELETE[[:space:]]+FROM[[:space:]]+audit' backend/app 2>/dev/null \
      | grep -v 'repositories/audit_repo.py')
if [ -n "$out" ]; then
  violation 'S6 audit_logs 出现 UPDATE/DELETE（append-only 被破坏；唯一受控出口仅限 repositories/audit_repo.py）'
  detail "$out"
else
  ok 'S6 audit_logs 保持 INSERT/SELECT（受控出口 audit_repo.purge_older_than 除外）'
fi

# 危险操作必须埋点：动作名一律取 constants 的 AUDIT_* 常量，
# 直接写裸字符串说明绕过了常量单一真源。
out=$(grep -rIn '"login.failed"\|"cache.clear"\|"config.update"\|"rclone.config_append"\|"rclone.config_edit"\|"rclone.config_delete"' backend/app --include=*.py 2>/dev/null \
      | grep -v constants.py | grep -v migrations/)
if [ -n "$out" ]; then
  detail "S6 审计动作名出现裸字符串（应引用 constants.AUDIT_*）：$out"
fi

# 反向锚点（v1.14，rclone 配置管理 B0）：三个 rclone conf 写入动作的常量必须真实存在，
# 防「规范登记了埋点、代码里常量悬空」——与 C8 resolve_timezone 反向锚点同手法。
for action in AUDIT_RCLONE_CONFIG_APPEND AUDIT_RCLONE_CONFIG_EDIT AUDIT_RCLONE_CONFIG_DELETE; do
  if ! grep -q "^$action = " backend/app/constants.py 2>/dev/null; then
    violation "S6 缺少审计动作常量 $action（rclone conf 写入埋点悬空）"
  fi
done

# 反向锚点（v1.16，删除依赖保护 P0 补登）：repo.repoint 自 P0 起即已埋点，
# 但 S6 枚举此前漏登（规范 v1.15 的 23 项未含它）——本锚点防「补登后又悬空」。
if ! grep -q "^AUDIT_REPO_REPOINT = " backend/app/constants.py 2>/dev/null; then
  violation "S6 缺少审计动作常量 AUDIT_REPO_REPOINT（repo.repoint 埋点悬空）"
fi

# 反向锚点（v1.15，删除保护方案 P2）：危险清单 20 → 23 的三个新增动作常量必须真实存在，
# 且归档生命周期用到的三个保留期键也必须登记（防「规范写了、代码里悬空」）。
for action in AUDIT_REPO_PURGE AUDIT_REPO_ID_RELEASE AUDIT_RCLONE_CONFIG_RESTORE; do
  if ! grep -q "^$action = " backend/app/constants.py 2>/dev/null; then
    violation "S6 缺少审计动作常量 $action（删除保护 P2 埋点悬空）"
  fi
done
# 反向锚点（v1.17 rclone conf 加密规范先行 / v1.19 补 unlock）：四个危险动作的常量必须真实存在，
# 防「规范登记了埋点、代码里常量悬空」——与前两组反向锚点同手法。
for action in AUDIT_RCLONE_CONF_ENCRYPT AUDIT_RCLONE_CONF_REKEY AUDIT_RCLONE_CONF_DECRYPT AUDIT_RCLONE_CONF_UNLOCK; do
  if ! grep -q "^$action = " backend/app/constants.py 2>/dev/null; then
    violation "S6 缺少审计动作常量 $action（rclone conf 加密埋点悬空）"
  fi
done

# 反向锚点（v1.20 全站数据备份 / 规范 S6 28 → 30）：导出/导入两个危险动作的常量必须真实存在，
# 防「规范登记了埋点、代码里常量悬空」——与上面三组反向锚点同手法。
for action in AUDIT_SITE_EXPORT AUDIT_SITE_IMPORT; do
  if ! grep -q "^$action = " backend/app/constants.py 2>/dev/null; then
    violation "S6 缺少审计动作常量 $action（全站备份导出/导入埋点悬空）"
  fi
done
# 反向锚点（v1.23 / v2 W7）：site.rollback 是独立危险动作（不复用 site.import + kind），
# 其常量必须真实存在，防「规范登记了埋点、代码里常量悬空」——与上面各组同手法。
if ! grep -q "^AUDIT_SITE_ROLLBACK = " backend/app/constants.py 2>/dev/null; then
  violation 'S6 缺少审计动作常量 AUDIT_SITE_ROLLBACK（v2 回滚埋点悬空）'
fi
# 反向锚点（M1 存储清理 / 规范 S6 31 → 32）：删除恢复点目录（含凭据副本）不可逆，
# 常量必须与埋点代码同批落地，防「规范登记了、代码里悬空」——与上面各组同手法。
if ! grep -q "^AUDIT_RESTORE_POINT_PURGE = " backend/app/constants.py 2>/dev/null; then
  violation 'S6 缺少审计动作常量 AUDIT_RESTORE_POINT_PURGE（M1 恢复点清理埋点悬空）'
fi
# 反向锚点（M0 统一清理框架）：maintenance.cleanup 是调度层汇总留痕，不是新危险动作
# （清单仍 29 项），但常量必须存在，防动作名悬空。不增 ok 段，红线仍 20/20。
if ! grep -q "^AUDIT_MAINTENANCE_CLEANUP = " backend/app/constants.py 2>/dev/null; then
  violation 'S6 缺少审计动作常量 AUDIT_MAINTENANCE_CLEANUP（M0 汇总留痕悬空）'
fi

# 反向锚点（2026-11-14，E36b 单任务配置包整体下架）：旧打包管线与两个审计常量
# 必须已物理删除，防「端点删了、旧包格式代码留着被复活」。不增 ok 段，红线仍 20/20。
if [ -f backend/app/services/config_transfer.py ] || [ -f backend/app/services/pack_crypto.py ]; then
  violation 'E36b 旧配置包管线仍残留（应随整体下架物理删除）'
fi
if grep -qE '^AUDIT_CONFIG_(EXPORT|IMPORT) = ' backend/app/constants.py 2>/dev/null; then
  violation 'E36b 已下架但 config.export / config.import 审计常量仍在'
fi

# 反向锚点（W11 破立同批）：旧 A 级 v1.5 全站面必须已物理删除、v2 路由在位。
# 原 Q14（audit_detail 收 partial/sections）属旧段级语义，v2 换轴为恢复单元 +
# SITE_PACK_LEGACY / SITE_PLAN_STALE；断言整体替换，ok() 计数保持不变（20/20）。
if [ -f backend/app/services/site_backup.py ] || [ -f backend/app/routers/site_backup.py ] \
   || [ -f backend/app/db/repositories/site_repo.py ] || [ -f backend/app/utils/sections.py ] \
   || [ -f backend/app/utils/site_selection.py ]; then
  violation 'W11 旧 A 级全站备份面仍残留（应随破立同批物理删除）'
elif [ ! -f backend/app/routers/site_restore_v2.py ]; then
  violation 'W11 v2 路由缺失（旧面删了但新面不在）'
else
  ok 'W11 旧面已删、v2 路由在位（破立同批）'
fi

for key in RETENTION_REPO_ARCHIVE_DAYS_KEY RETENTION_REPO_TOMBSTONE_DAYS_KEY RETENTION_RCLONE_ARCHIVE_DAYS_KEY RETENTION_REPO_PASSFILE_DAYS_KEY; do
  if ! grep -q "^$key = " backend/app/constants.py 2>/dev/null; then
    violation "S6 缺少归档保留期键常量 $key（归档页保留策略悬空）"
  fi
done

# 唯一实现点锚点（v1.14）：rclone conf 的写入 CLI（create/update/delete）只允许出现在
# services/rclone_config.py——散落在路由/其他服务 = 绕过 Lock 与审计的第二条写路径（S6+A5 同源风险）。
# 说明：只扫 .py 且排除 constants.py；docstring 若复述命令写法请改写措辞（不改断言）。
out=$(grep -rIn 'config[[:space:]]\+\(create\|update\|delete\)' backend/app --include=*.py 2>/dev/null \
      | grep -v 'services/rclone_config.py' | grep -v 'constants.py' | grep -v 'tests/')
if [ -n "$out" ]; then
  violation 'S6 rclone conf 写入 CLI 出现在 services/rclone_config.py 之外（第二写路径）'
  detail "$out"
else
  ok 'S6 rclone conf 写入 CLI 收敛于 services/rclone_config.py'
fi

# ---------------------------------------------------------------- 覆盖语义

section 'S7 覆盖语义仅限原位恢复路径'

# v1.3（owner 2026-10-15 签署）：覆盖语义只允许出现在两类合法调用点——
#   ① 时间戳子目录：--overwrite=if-changed 由 JobRunner 固定注入
#      （restic.py 拼装 + job_runner.py 注入，界面无入口）；
#   ② 原位恢复（R-015）：restore 路由门禁（routers/restore.py）+ CompareService
#      （services/compare.py）+ 白名单常量（constants.py）+ 前端原位确认流
#      （frontend/src/pages/snapshots/restore/ —— 2026-10-28 恢复流程并入快照页，
#       原 pages/restore/{index.vue,flow/*} 整目录迁入此处（panel.vue + 三步组件），
#       仍同属该流，故豁免整个目录而非单个文件；入口页本身已删除）。
# 其余任何出现 = 越界引入覆盖能力（Blocker）。i18n locales 是文案，一并排除。
#
# 最后三道是**收窄豁免**（2026-10-15 owner 裁决）：请求/响应模型
# （schemas/api_schemas.py）与前端请求出口（api/restore.ts、api/types.ts）必然出现
# `overwrite_mode` / `overwrite_count` 这两个**线上契约字段名**，docstring 里也必然
# 引用 `--overwrite=if-changed` 的既有写法——它们都不是覆盖能力入口。**排除整文件会
# 让真正的越界（如在 schema 里新增第二个覆盖字段）一起被放过**，故只豁免这三个字面：
# 任何**其他形态**的 overwrite 命中仍然违规——比整文件排除更严。真正拦住「新增第三类
# 调用点」的还有下面两条反向锚点。
out=$(grep -rIn 'overwrite' backend/app frontend/src \
           --include=*.py --include=*.ts --include=*.vue 2>/dev/null \
      | grep -v 'restic.py' | grep -v 'job_runner.py' | grep -v 'routers/restore.py' \
      | grep -v 'services/compare.py' | grep -v 'constants.py' \
      | grep -v 'locales' | grep -v 'pages/snapshots/restore/' \
      | grep -v 'overwrite_mode' | grep -v 'overwrite_count' | grep -v 'overwrite=')
if [ -n "$out" ]; then
  violation 'S7 overwrite 出现在两类合法调用点之外'
  detail "$out"
else
  ok 'S7 无越界的覆盖语义入口'
fi

# 反向锚点 1：OVERWRITE_MODES 是模式枚举唯一出处，不能是空悬引用
if ! grep -q 'OVERWRITE_MODES' backend/app/services/restic.py 2>/dev/null; then
  violation 'S7 restic.py 缺少 OVERWRITE_MODES（覆盖模式白名单悬空）'
fi

# 反向锚点 2：JobRunner 的 overwrite 透传点 ≤2（时间戳固定注入 + 原位 params 透传）
jr_cnt=$(grep -c 'overwrite' backend/app/services/job_runner.py 2>/dev/null)
if [ "${jr_cnt:-0}" -gt 2 ]; then
  violation "S7 job_runner.py overwrite 透传点 ${jr_cnt} 处 > 2（应仅：时间戳固定注入 + 原位 params 透传）"
fi

# ---------------------------------------------------------------- DB 唯一实现点

section 'A1 DB 访问只在 repositories/'

# 豁免：app/auth/（架构 §1.1 明确的独立模块，自成表边界）、health.py 探针。
# 预期仅命中 job_runner.py 的 jobs 写入（已知待收口项，见规范 A1 豁免小节）。
out=$(grep -rIn 'SELECT \|INSERT INTO\|UPDATE \|DELETE FROM' backend/app --include=*.py 2>/dev/null \
      | grep -v 'app/db/' | grep -v 'app/auth/' | grep -v constants.py | grep -v 'health.py')
if [ -n "$out" ]; then
  violation 'A1 非仓储层出现 SQL（豁免仅 auth/ 与 health 探针）'
  detail "$out"
else
  ok 'A1 非仓储层无 SQL'
fi

# ---------------------------------------------------------------- 排除集单一来源

section 'A3 内置排除集单一来源'

# 内置排除集只有 exclusions.ExclusionRules 一处定义（架构 D8）。
# 已知豁免：
#   constants.PSEUDO_FS_NAMES —— E31 dry-run 的伪文件系统**告警**清单，
#     与排除集是两个不同用途的清单（命中只出黄色警告、不拦截），不属复制；
#   docstring / 注释行 —— 解释性文字（如 sources.py 描述该告警逻辑），
#     grep 无法区分文档与代码，用 -v 滤掉以行首引号或文档注释开头的命中。
#   __tests__/ 测试夹具 —— excludeEditor.spec.ts 以 '**/lost+found' 作为**样例输入**
#     驱动编辑器 UI 测试（断言渲染回显），不是排除集定义的复制（真源 exclusions.py）。
# PSEUDO_FS_NAMES 与 exclusions.CORE 有 4 项字面重复（proc/sys/dev/run/lost+found），
# 这是设计上的有意重叠（都源自方案 §3.2），但**若 exclusions.CORE 变更需同步复核**。
out=$(grep -rIn 'lost+found' frontend/src backend/app 2>/dev/null \
      | grep -v exclusions.py | grep -v constants.py | grep -v '__tests__/' \
      | grep -vE ':[[:space:]]*(#|"""|[^\x27"]*$)' | grep -vE '命中|置黄色|告警')
if [ -n "$out" ]; then
  violation 'A3 内置排除集疑似被复制到别处'
  detail "$out"
else
  ok 'A3 排除集未被复制'
fi

# ---------------------------------------------------------------- SQLite 工程约定

section 'A5 SQLite 单写连接'

# PRAGMA 三件套必须齐全（journal_mode / busy_timeout / foreign_keys）。
for pragma in journal_mode busy_timeout foreign_keys; do
  if ! grep -q "PRAGMA $pragma" backend/app/db/database.py 2>/dev/null; then
    violation "A5 缺少 PRAGMA $pragma 初始化"
  fi
done
[ "$FAIL" -eq 0 ] && ok 'A5 PRAGMA 三件套齐全'

# busy_timeout 实际值须走 settings，不得裸写数值（评审 G4）
if grep -qE 'PRAGMA busy_timeout=[0-9]' backend/app/db/database.py 2>/dev/null; then
  violation 'A5 busy_timeout 裸写数值（应走 settings.db_busy_timeout_ms）'
else
  ok 'A5 busy_timeout 已走 settings'
fi

# ---------------------------------------------------------------- 解析纯函数

section 'A6 解析零 IO'

# parser.py 是纯函数层，出现 IO/仓储/restic 导入即污染。
out=$(grep -nE '^(import|from)' backend/app/services/parser.py 2>/dev/null \
      | grep -E '\bos\b|repositories|restic|path_mapper|aiofiles')
if [ -n "$out" ]; then
  violation 'A6 parser.py 出现 IO / 仓储 / restic 导入'
  detail "$out"
else
  ok 'A6 parser.py 保持纯函数'
fi

# ---------------------------------------------------------------- 时间语义唯一实现点

section 'C8 时间语义唯一实现点'

# zoneinfo 只允许在 app/utils/time.py 直连（resolve_timezone 的唯一实现点）；
# 业务与测试一律走 resolve_timezone()/now_utc()/parse_iso()——直连 ZoneInfo 在
# tzdata 异常的容器里 utcoffset 非零（CI 复盘 cnb-opa-1k4qp8tdh、cnb-dgc-1k4qqhg77）。
# -I 跳过二进制，避免 __pycache__ 漂移误报。
# 另排除 test_redline_assertions.py：它是本门禁的 pytest 版，源码里含该正则的**字面量**，
# grep -l 必然自匹配（纯自命中，与真实的 zoneinfo 直连无关）。
out=$(grep -rIln 'from zoneinfo import\|^import zoneinfo' backend/app backend/tests --include=*.py 2>/dev/null \
      | grep -v 'utils/time.py' | grep -v 'test_redline_assertions.py')
if [ -n "$out" ]; then
  violation 'C8 zoneinfo 直连出现在 utils/time.py 之外（应走 resolve_timezone）'
  detail "$out"
else
  ok 'C8 zoneinfo 直连仅限 utils/time.py'
fi

# 反向锚点：resolve_timezone 必须真实存在（唯一实现点不能是空悬引用）
if ! grep -q 'def resolve_timezone' backend/app/utils/time.py 2>/dev/null; then
  violation 'C8 utils/time.py 缺少 resolve_timezone（唯一实现点悬空）'
fi

# ---------------------------------------------------------------- 可调阈值

section '可调阈值单一真源'

# 阈值应走 settings / 构造参数，常量只作默认值单一真源。
# 因此「常量文件里存在 SSE_HEARTBEAT_SECONDS = 15.0 / DB_BUSY_TIMEOUT_MS = 5000」
# 是**正确设计而非违规**；真正的违规是业务逻辑层裸写数值。
# 断言方向：constants.py / settings.py 之外的文件不得直接出现该数值。
out=$(grep -rIn '15\.0' backend/app/services backend/app/routers backend/app/db --include=*.py 2>/dev/null \
      | grep -i 'heartbeat')
if [ -n "$out" ]; then
  violation 'SSE 心跳间隔在业务层裸写数值（应走 settings.sse_heartbeat_seconds）'
  detail "$out"
else
  ok 'SSE 心跳未在业务层硬编码'
fi

out=$(grep -rIniE 'busy_timeout[ =]+[0-9]{3,}' backend/app --include=*.py 2>/dev/null \
      | grep -v constants.py)
if [ -n "$out" ]; then
  violation 'SQLite busy_timeout 在业务层裸写数值（应走 settings.db_busy_timeout_ms）'
  detail "$out"
else
  ok 'busy_timeout 未在业务层硬编码'
fi

# 反向确认：三个 settings 字段真实存在且被引用
for field in sse_heartbeat_seconds db_busy_timeout_ms site_restore_keep_count; do
  if ! grep -q "$field" backend/app/settings.py 2>/dev/null; then
    violation "settings 缺少可配置阈值字段：$field"
  fi
done

# ---------------------------------------------------------------- 双文档同步

section '双文档同步（编号锚点）'

# AGENTS.md 的红线条目带 [S#/A#/C#] 编号锚点。规范 §3.1 是唯一权威版本，
# 编号对不上即视为同步失败——这是本脚本存在的根本目的。
if [ ! -f AGENTS.md ]; then
  violation 'AGENTS.md 缺失（AI 代理的首读入口）'
elif [ ! -f docs/代码审查规范.md ]; then
  violation 'docs/代码审查规范.md 缺失（红线唯一权威版本）'
else
  # AGENTS.md 引用的编号必须在规范里真实存在（含 C 类正确性红线）
  for id in $(grep -oE '\[(S|A|C)[0-9]+(/[SA][0-9]+)*\]' AGENTS.md 2>/dev/null \
              | tr -d '[]' | tr '/' '\n' | sort -u); do
    if ! grep -qE "^\| $id \|" docs/代码审查规范.md 2>/dev/null; then
      violation "同步失败：AGENTS.md 引用的编号 [$id] 在规范 §3.1 中不存在"
    fi
  done
  ok 'AGENTS.md 编号锚点与规范 §3.1 一致'
fi

# ---------------------------------------------------------------- Docker 构建上下文

section 'G8 .dockerignore 与 Dockerfile 一致'

# 无 docker 运行时也要能验证 .dockerignore：排除过头会导致构建失败，
# 排除不足会把 .venv/.env 打进镜像。校验器解析 Dockerfile 的 COPY 源做双向核对。
# python3 → python 依次尝试；都没有则跳过（不误报为违反，但会明确提示）。
PY_BIN=''
for cand in python3 python; do
  if command -v "$cand" >/dev/null 2>&1; then PY_BIN="$cand"; break; fi
done

if [ -f .dockerignore ] && [ -f docker/Dockerfile ]; then
  if [ -z "$PY_BIN" ]; then
    printf '  \033[33m○\033[0m .dockerignore 存在，但无 python 解释器，跳过一致性校验\n'
  elif out=$("$PY_BIN" scripts/check_dockerignore.py 2>&1); then
    ok '.dockerignore 与 Dockerfile COPY 源一致'
  else
    violation '.dockerignore 与 Dockerfile 不一致（见下）'
    detail "$out"
  fi
else
  violation '缺少 .dockerignore 或 docker/Dockerfile'
fi

# ---------------------------------------------------------------- 汇总

printf '\n%s\n' '────────────────────────────────────────'
if [ "$FAIL" -gt 0 ]; then
  printf '\033[31m✗ %d 项违反\033[0m（通过 %d 项）\n' "$FAIL" "$PASS"
  exit 1
fi
printf '\033[32m✓ 全部 %d 项红线检查通过\033[0m\n' "$PASS"
exit 0
