<script setup lang="ts">
/**
 * 阶段二 / 三：包口令 → 预检影响面 → 分级确认 → apply → 结果报告（PRD 增量 §4）。
 *
 * 批次 3 / 核查报告 §12.6 前端验收清单 #2–#5、#7–#12：
 * - 影响面三列（单元 / 目标机现状 / 结果）+ 覆盖项「将被替换」明细（消费 existing）、
 *   admin 行会话警告、因依赖自动加入标记（只显示标记，不回显 unit_id）；
 * - plan 倒计时（服务端 ttl_seconds，≤120 s 预警，归零禁用「开始恢复」）；
 * - 环境类 ✓ 两项（按后端六类 blocker 的 code 反推）；
 * - 进度区消费批次 1 的 progress 字段与 E77 `event: progress` 帧（轮询仍是唯一真源）；
 * - 报告表格 / 未触碰字节未变 / 会话警告 / 前往登录 / 指纹与恢复点名 /
 *   报告区回滚按钮 + 边界三句；
 * - 401 抑制位：apply 期间置位，终态且未登出或离开页面时复位。
 *
 * 纪律：未上传成功不得预检；未成功预检（且阻碍项为 0、plan 未过期）不得执行；
 * L0/L1/L2 由服务端复核（前端只收集）；报告**不被 401 轮询冲掉**（用户点「前往登录」
 * 才离开）。S4：不建带 query token 的 EventSource，SSE 走 cookie。
 */
import { NA, NAlert, NButton, NCheckbox, NCollapse, NCollapseItem, NInput, NProgress, NSpace, NTag, NText, useMessage } from 'naive-ui'
import { computed, onScopeDispose, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'

import { isAppError } from '@/api/http'
import ConfirmGate from '@/components/ConfirmGate.vue'
import PasswordInput from '@/components/PasswordInput.vue'
import {
  applySiteRestore,
  getSiteRestoreRun,
  planSiteRestore,
  rollbackSiteRestore,
} from '@/api/siteRestore'
import type {
  SiteApplyReport,
  SitePackUploadReport,
  SitePlanReport,
  SiteRunReport,
  SiteUnitRow,
} from '@/api/types'
import { useSiteRunStream } from '@/composables/useSiteRunStream'
import { useUiStore } from '@/stores/ui'

const props = defineProps<{
  staged: SitePackUploadReport | null
  plan: SitePlanReport | null
}>()
const emit = defineEmits<{
  (e: 'planned', value: SitePlanReport): void
  (e: 'applied'): void
}>()

const { t } = useI18n()
const message = useMessage()
const ui = useUiStore()

const password = ref('')
const planning = ref(false)
const applying = ref(false)
const rollingBack = ref(false)
const running = ref(false)
const confirmShort = ref('')
const ackSnapshots = ref(false)
const errorText = ref('')
const report = ref<SiteApplyReport | null>(null)
const runStatus = ref<string | null>(null)
const liveProgress = ref<Record<string, unknown> | null>(null)
const planRemaining = ref(0)
/** 打磨 #7：进度日志（只由服务端 progress 帧/轮询喂养，不编造行）。 */
const logLines = ref<string[]>([])
let poller: ReturnType<typeof setInterval> | null = null
let planTimer: ReturnType<typeof setInterval> | null = null
let finished = false

// ---------------------------------------------------------------- 401 抑制位（#12）
function protectReport(): void {
  ui.setSuppressAuthRedirect(true)
}
function releaseReport(): void {
  ui.setSuppressAuthRedirect(false)
}

// ---------------------------------------------------------------- plan 倒计时（#4）
const planExpiresSoon = computed(() => planRemaining.value <= 120 && planRemaining.value > 0)
const planExpired = computed(() => props.plan !== null && planRemaining.value === 0)

function stopPlanTimer(): void {
  if (planTimer !== null) {
    clearInterval(planTimer)
    planTimer = null
  }
}

// watch **数据本身**（props.plan），不是派生布尔：真空初态下派生值会吞掉触发。
watch(
  () => props.plan,
  (value) => {
    stopPlanTimer()
    if (value === null) {
      planRemaining.value = 0
      return
    }
    planRemaining.value = Math.max(0, value.ttl_seconds)
    planTimer = setInterval(() => {
      planRemaining.value = Math.max(0, planRemaining.value - 1)
      if (planRemaining.value === 0) stopPlanTimer()
    }, 1000)
  },
  { immediate: true },
)

// ---------------------------------------------------------------- 派生状态
const canPlan = computed(() => props.staged !== null && password.value.length > 0 && !planning.value)
const level = computed(() => props.plan?.confirm_level ?? 'L0')
const blockers = computed(() => props.plan?.blockers ?? [])
const canApply = computed(() => {
  if (!props.plan || blockers.value.length > 0 || applying.value || planExpired.value) return false
  if (level.value === 'L1' || level.value === 'L2') {
    if (confirmShort.value !== props.plan.confirm_short) return false
  }
  if (level.value === 'L2' && !ackSnapshots.value) return false
  return true
})

const hasEnvBlocker = (code: string): boolean => blockers.value.some((b) => b['code'] === code)
const envPassfileOk = computed(() =>
  !hasEnvBlocker('PASSFILE_DIR_NOT_WRITABLE') && !hasEnvBlocker('DEFAULT_PASSFILE_MISSING'),
)
const envConfOk = computed(() => !hasEnvBlocker('CONF_ENCRYPTION_MISMATCH'))
const envDefaultPassfileMissing = computed(() => hasEnvBlocker('DEFAULT_PASSFILE_MISSING'))
const hasAutoIncluded = computed(() => (props.plan?.selected ?? []).some((r) => r.auto_included))

const progress = computed<Record<string, unknown>>(() => {
  const live = liveProgress.value
  if (live) return live
  const value = report.value?.progress
  return value && typeof value === 'object' && !Array.isArray(value) ? value : {}
})
const progressCurrent = computed(() => asNumber(progress.value['current']))
const progressTotal = computed(() => asNumber(progress.value['total']))
const progressPercent = computed(() =>
  progressTotal.value > 0 ? Math.round((progressCurrent.value / progressTotal.value) * 100) : 0,
)
const progressLabel = computed(() =>
  String(progress.value['label'] ?? t('settings.siteRestore.progressUnit', {
    current: progressCurrent.value, total: progressTotal.value,
  })),
)
const progressWriting = computed(() => String(progress.value['current_unit'] ?? ''))
const progressCompleted = computed<string[]>(() => {
  const value = progress.value['completed']
  return Array.isArray(value) ? value.filter((v): v is string => typeof v === 'string') : []
})
/** 打磨 #7：日志只由服务端 progress 帧/轮询喂养，同帧不重复、上限 200 行。 */
function pushLog(line: string): void {
  if (!line) return
  if (logLines.value[logLines.value.length - 1] === line) return
  logLines.value.push(line)
  if (logLines.value.length > 200) logLines.value.splice(0, logLines.value.length - 200)
}
function feedLog(value: Record<string, unknown> | null): void {
  if (!value) return
  const label = String(value['label'] ?? '')
  const unit = String(value['current_unit'] ?? '')
  pushLog([label, unit].filter(Boolean).join(' · '))
}

const loggedOut = computed(() => report.value?.logged_out === true)
const untouchedNames = computed(() => (props.plan?.untouched ?? []).map((r) => r.name).join('、'))
const untouchedText = computed(() => report.value?.untouched_ok === false
  ? t('settings.siteRestore.reportUntouchedChanged')
  : t('settings.siteRestore.reportUntouched', { names: untouchedNames.value || '—' }))
const writesSummary = computed(() => {
  const counts = report.value?.write_counts ?? {}
  return Object.entries(counts)
    .map(([key, value]) => `${countLabel(key)} ${value}`)
    .join(' · ') || '—'
})
/** apply 的立即回执只有 run_id/status：表格行必须容错为空数组。 */
const reportRows = computed<Array<Record<string, unknown>>>(() => {
  const rows = report.value?.units
  return Array.isArray(rows) ? rows : []
})

function asNumber(value: unknown): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : 0
}
function countLabel(key: string): string {
  if (key === 'repos') return t('settings.siteRestore.counts.repos')
  if (key === 'tasks') return t('settings.siteRestore.counts.tasks')
  if (key === 'creds') return t('settings.siteRestore.counts.creds')
  return key
}
/** 打磨 #6（owner 2026-11-12 定稿口径）：新增=绿 / 覆盖=橙 / 不触碰=中性，三态齐全。
 *  打磨 #10：判定只看 `state_code` 机读码，中文文案由 i18n 提供（不再比中文字面量）。 */
function stateTag(row: SiteUnitRow): { type: 'success' | 'warning' | 'default'; label: string } {
  if (row.state_code === 'added') return { type: 'success', label: t('settings.siteRestore.states.added') }
  if (row.state_code === 'overwritten') return { type: 'warning', label: t('settings.siteRestore.states.overwritten') }
  return { type: 'default', label: t('settings.siteRestore.states.untouched') }
}
/** 打磨 #6：报告自检同样三态（通过=绿 / 跳过=中性 / 失败=红），与影响面 tag 同一套样式。 */
function verifyTag(row: Record<string, unknown>): { type: 'success' | 'default' | 'error'; label: string } {
  const status = String(row['status'] ?? (row['ok'] ? 'ok' : 'failed'))
  const reason = typeof row['reason'] === 'string' && row['reason'] ? `（${row['reason']}）` : ''
  if (status === 'ok') return { type: 'success', label: t('settings.siteRestore.reportVerifyOk') }
  if (status === 'skipped') return { type: 'default', label: t('settings.siteRestore.reportVerifySkipped') + reason }
  return { type: 'error', label: t('settings.siteRestore.reportVerifyFailed') + reason }
}
/** 打磨 #5（owner 定稿：跳任务页）：只有「有活跃作业」这类阻碍能靠取消作业解决。 */
function blockerJobsLink(code: string): boolean {
  return code === 'ACTIVE_JOB'
}
function targetState(row: SiteUnitRow): string {
  return row.state_code === 'overwritten'
    ? t('settings.siteRestore.planTargetPresent')
    : t('settings.siteRestore.planTargetAbsent')
}
// ---------------------------------------------------------------- 批次 9 / R-028-12 并排差异
/** 覆盖单元默认收起；展开只改本行，不动 payloadUnits 与置灰语义。 */
const expanded = ref<Record<string, boolean>>({})
const DIFF_VISIBLE = 10
type DiffState = 'both' | 'target_only' | 'pack_only'
interface DiffRow { name: string; state: DiffState }

function toggleDiff(uid: string): void {
  expanded.value = { ...expanded.value, [uid]: !expanded.value[uid] }
}
function asStringList(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((v): v is string => typeof v === 'string') : []
}
/** 名称级响应给数组；旧计数级响应给数字 —— 两代形状都要能显示任务数。 */
function taskCount(value: unknown): number {
  return Array.isArray(value) ? asStringList(value).length : asNumber(value)
}
function truthyFlag(value: unknown): boolean {
  if (typeof value === 'boolean') return value
  if (typeof value === 'string') return value.length > 0
  return asNumber(value) > 0
}
function diffRows(row: SiteUnitRow): DiffRow[] {
  const raw = (row.existing ?? {})['diff']
  if (!Array.isArray(raw)) return []
  return raw
    .filter((item): item is Record<string, unknown> => !!item && typeof item === 'object')
    .filter((item) => typeof item['name'] === 'string'
      && ['both', 'target_only', 'pack_only'].includes(String(item['state'])))
    .map((item) => ({ name: String(item['name']), state: String(item['state']) as DiffState }))
}
const DIFF_STATES: DiffState[] = ['both', 'target_only', 'pack_only']
interface DiffLine { name: string; type: 'default' | 'error' | 'success'; label: string }
/** 一列的渲染数据：名称 + 差量标记（旧响应无 diff 时标签为空，仍显示名称/计数）。 */
function sideLines(row: SiteUnitRow, side: 'pack' | 'target'): DiffLine[] {
  const ex = row.existing ?? {}
  const names = asStringList(ex[side === 'pack' ? 'pack_tasks' : 'tasks'])
  const rows = diffRows(row)
  return visibleNames(names).map((name) => {
    const state = rows.find((item) => item.name === name)?.state ?? null
    return state
      ? { name, type: diffType(state), label: diffLabel(state) }
      : { name, type: 'default' as const, label: '' }
  })
}
function sideCount(row: SiteUnitRow, side: 'pack' | 'target'): number {
  const ex = row.existing ?? {}
  return asStringList(ex[side === 'pack' ? 'pack_tasks' : 'tasks']).length
}
function diffType(state: DiffState): 'default' | 'error' | 'success' {
  if (state === 'target_only') return 'error'   // 域内替换后会被删除
  if (state === 'pack_only') return 'success'   // 本次新增
  return 'default'
}
function diffLabel(state: DiffState): string {
  return t(`settings.siteRestore.planDiffState.${state}`)
}
function yesNo(value: boolean): string {
  return value ? t('settings.siteRestore.planDiffYes') : t('settings.siteRestore.planDiffNo')
}
function visibleNames(list: string[]): string[] {
  return list.slice(0, DIFF_VISIBLE)
}
function moreNames(list: string[]): number {
  return Math.max(0, list.length - DIFF_VISIBLE)
}

/** 覆盖项明细：数字来自目标机现状（existing），文案里的对象名沿用后端只读译文。 */
function replaceText(row: SiteUnitRow): string {
  if (row.state_code !== 'overwritten') return ''
  const ex = row.existing ?? {}
  if (row.kind === 'repo') {
    // passfile：新口径是布尔；旧口径是一句中文提示，原样透传不丢文案。
    const rawPass = ex['passfile']
    const passfile = typeof rawPass === 'string'
      ? rawPass
      : t(truthyFlag(rawPass) ? 'settings.siteRestore.planPassfileYes' : 'settings.siteRestore.planPassfileNo')
    return t('settings.siteRestore.planReplaceRepo', {
      tasks: taskCount(ex['tasks']),
      creds: asNumber(ex['creds']),
      jobs: asNumber(ex['jobs']),
      passfile,
    })
  }
  if (row.kind === 'global') {
    return t('settings.siteRestore.planReplaceGlobal', {
      rows: asNumber(ex['config_rows']),
      forms: asNumber(ex['forms']),
      conf: String(ex['rclone_conf'] ?? ''),
    })
  }
  return t('settings.siteRestore.planReplaceAdmin')
}
function writeText(row: Record<string, unknown>): string {
  const raw = row['counts']
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return '—'
  const counts = raw as Record<string, unknown>
  const parts: string[] = []
  if (asNumber(counts['tasks']) > 0) parts.push(t('settings.siteRestore.unitsTasks', { n: asNumber(counts['tasks']) }))
  if (asNumber(counts['creds']) > 0) parts.push(t('settings.siteRestore.unitsCreds', { n: asNumber(counts['creds']) }))
  if (asNumber(counts['config_keys']) > 0) parts.push(t('settings.siteRestore.unitsConfigRows', { n: asNumber(counts['config_keys']) }))
  return parts.join(' · ') || '—'
}
/** 打磨 #8：报告导出（原始 report_json 直出，不裁剪字段）。 */
function onExportReport(): void {
  const data = report.value
  if (!data) return
  const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' })
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = `restic-site-restore-report-${data.restore_point_id || data.run_id || 'report'}.json`
  link.click()
  URL.revokeObjectURL(url)
  message.success(t('settings.siteRestore.reportExportOk'))
}

// ---------------------------------------------------------------- 错误文案（P0-7 两码）
function errorKey(err: unknown): string {
  if (isAppError(err) && typeof err.code === 'string') {
    return `settings.siteRestore.errors.${err.code}`
  }
  return 'settings.siteRestore.errors.VALIDATION_ERROR'
}
function showError(err: unknown): void {
  if (isAppError(err) && err.code === 'NOT_FOUND') {
    const reason = err.data?.['reason']
    if (reason === 'staged_cleared' || reason === 'staged_expired') {
      errorText.value = t(`settings.siteRestore.stagedLoss.${reason}`)
      return
    }
  }
  errorText.value = t(errorKey(err), {}, { default: t('settings.siteRestore.errors.VALIDATION_ERROR') })
}

// ---------------------------------------------------------------- 预检
async function onPlan(): Promise<void> {
  if (!props.staged) return
  planning.value = true
  errorText.value = ''
  report.value = null
  liveProgress.value = null
  releaseReport()
  try {
    const result = await planSiteRestore({
      pack_id: props.staged.pack_id,
      password: password.value,
      units: null,
    })
    emit('planned', result)
    message.success(t('settings.siteRestore.planOk'))
    if (result.warning) message.warning(result.warning)
  } catch (err) {
    showError(err)
  } finally {
    planning.value = false
  }
}

// ---------------------------------------------------------------- 作业续看（轮询真源 + SSE 加速）
function stopPoller(): void {
  if (poller !== null) {
    clearInterval(poller)
    poller = null
  }
}

const stream = useSiteRunStream({
  onProgress: (value, status) => {
    liveProgress.value = value
    feedLog(value)
    if (status) runStatus.value = status
  },
  onReport: (data) => {
    if (data['run_id'] || data['status']) {
      report.value = data as unknown as SiteApplyReport
      const value = data['progress']
      if (value && typeof value === 'object' && !Array.isArray(value)) {
        liveProgress.value = value as Record<string, unknown>
        feedLog(value as Record<string, unknown>)
      }
    }
  },
  onTerminal: (status) => {
    if (status) {
      runStatus.value = status
      pushLog(`${t('settings.siteRestore.logTerminal')}: ${t(`settings.siteRestore.runStatus.${status}`)}`)
    }
    finishRun(status)
  },
})

function finishRun(status: string): void {
  if (finished) return
  finished = true
  stopPoller()
  stream.stop()
  running.value = false
  applying.value = false
  if (status === 'success') emit('applied')
  // 会话没被清（未触碰 admin）时立即复位抑制位；被清则留给「前往登录」或卸载复位。
  if (!loggedOut.value) releaseReport()
}

/** 轮询 run 记录：终态即停；401 / 网络异常停轮询但**绝不清空报告**。 */
function startPolling(runId: string): void {
  stopPoller()
  poller = setInterval(async () => {
    try {
      const run: SiteRunReport = await getSiteRestoreRun(runId)
      runStatus.value = run.status
      if (run.report_json) {
        try {
          const parsed = JSON.parse(run.report_json) as SiteApplyReport
          if (parsed.run_id || parsed.status) {
            report.value = parsed
            const value = parsed.progress
            if (value && typeof value === 'object' && !Array.isArray(value)) {
              liveProgress.value = value as Record<string, unknown>
              feedLog(value as Record<string, unknown>)
            }
          }
        } catch { /* 报告尚未落库：保持上一帧 */ }
      }
      if (['success', 'failed', 'interrupted'].includes(run.status)) finishRun(run.status)
    } catch {
      // 会话失效（401）/ 网络抖动：停轮询，报告与抑制位都保留在屏上。
      stopPoller()
      running.value = false
      applying.value = false
    }
  }, 1000)
}

async function onApply(): Promise<void> {
  if (!props.plan || !canApply.value) return
  applying.value = true
  running.value = true
  finished = false
  errorText.value = ''
  report.value = null
  liveProgress.value = null
  logLines.value = []
  pushLog(t('settings.siteRestore.logStarted'))
  try {
    const ack = await applySiteRestore({
      plan_fingerprint: props.plan.plan_fingerprint,
      confirm_short: confirmShort.value,
      ack_snapshots: ackSnapshots.value,
    })
    runStatus.value = ack.status
    report.value = ack
    // 作业期间会话可能随时被清：先置位，避免全局 401 把报告冲掉（#12）。
    protectReport()
    startPolling(ack.run_id)
    stream.start(ack.run_id)
    message.info(t('settings.siteRestore.applyRunning'))
  } catch (err) {
    showError(err)
    applying.value = false
    running.value = false
    releaseReport()
  }
}

// ---------------------------------------------------------------- 报告区动作（#9 / #11）
// 报告区回滚走与恢复点列表同一套确认门（无关键词两步 + awaitResult 结果阶段）；
// 打开时从报告行取恢复点名，成功后 emit('applied') 由容器刷新列表。
const gateShow = ref(false)
const gatePhase = ref<'running' | 'done' | 'failed' | null>(null)
const gateResult = ref('')
const gateTitle = t('settings.siteRestore.rollbackGate.title')

function openRollbackGate(): void {
  if (!report.value?.restore_point_id) return
  gatePhase.value = null
  gateResult.value = ''
  gateShow.value = true
}

async function onGateConfirm(): Promise<void> {
  const id = report.value?.restore_point_id
  if (!id) return
  rollingBack.value = true
  errorText.value = ''
  gatePhase.value = 'running'
  try {
    await rollbackSiteRestore(id)
    gatePhase.value = 'done'
    gateResult.value = t('settings.siteRestore.reportRollbackOk')
    message.success(t('settings.siteRestore.reportRollbackOk'))
    emit('applied') // 容器据此刷新恢复点列表（回滚自身留新的一代）
    gateShow.value = false
  } catch (err) {
    gatePhase.value = 'failed'
    showError(err)
    gateResult.value = t('settings.siteRestore.reportRollbackFailed')
    message.error(t('settings.siteRestore.reportRollbackFailed'))
    gateShow.value = false
  } finally {
    rollingBack.value = false
  }
}

function onGoLogin(): void {
  releaseReport() // 离开页面前复位，其它页面的 401 行为回到原样
}

onScopeDispose(() => {
  stopPoller()
  stopPlanTimer()
  stream.stop()
  releaseReport()
})
</script>

<template>
  <section class="site-restore__panel" data-testid="panel-plan">
    <div class="site-restore__divider" />
    <n-text depth="2" class="site-restore__heading">{{ t('settings.siteRestore.planTitle') }}</n-text>
    <n-text depth="3">{{ t('settings.siteRestore.planDesc') }}</n-text>

    <n-space align="center" class="site-restore__row">
      <PasswordInput
        v-model="password"
        :placeholder="t('settings.siteRestore.planPassword')"
        width="280px"
      />
      <n-button type="primary" :loading="planning" :disabled="!canPlan" @click="onPlan">
        {{ t('settings.siteRestore.planBtn') }}
      </n-button>
    </n-space>
    <!-- 打磨 #4：预检前只能看到不透明句柄；名称要解包才拿得到 -->
    <n-text v-if="!plan" depth="3" class="site-restore__hint-text" data-testid="unit-name-hint">
      {{ t('settings.siteRestore.unitNameHint') }}
    </n-text>

    <template v-if="plan">
      <!-- plan 倒计时（#4）：只按服务端 ttl_seconds 递减；归零即禁用执行 -->
      <div class="site-restore__ttl" data-testid="plan-ttl">
        <n-text depth="3">{{ t('settings.siteRestore.planTtlLabel') }}: {{ planRemaining }} {{ t('settings.siteRestore.ttlUnit') }}</n-text>
        <n-text depth="3" class="site-restore__hint-text">{{ t('settings.siteRestore.planFingerprintHint') }}</n-text>
      </div>
      <n-alert v-if="planExpiresSoon" type="warning" :show-icon="false" class="site-restore__hint">
        {{ t('settings.siteRestore.planExpiresSoon') }}
      </n-alert>
      <n-alert v-if="planExpired" type="error" :show-icon="false" class="site-restore__hint" data-testid="plan-expired">
        {{ t('settings.siteRestore.expired') }}
      </n-alert>

      <!-- ③ 影响面：单元 / 目标机现状 / 结果（#2 / #3） -->
      <n-text depth="2" class="site-restore__heading">{{ t('settings.siteRestore.selectedTitle') }}</n-text>
      <div class="site-restore__impact-head site-restore__impact-row">
        <span>{{ t('settings.siteRestore.reportColUnit') }}</span>
        <span>{{ t('settings.siteRestore.planTargetColumn') }}</span>
        <span>{{ t('settings.siteRestore.planResultColumn') }}</span>
      </div>
      <div v-for="row in plan.selected" :key="row.unit_id" class="site-restore__unit-block" data-testid="unit-row">
        <div class="site-restore__impact-row">
          <span class="site-restore__unit-name">
            <n-text>{{ row.name }}</n-text>
            <n-text depth="3">
              {{ t('settings.siteRestore.counts.tasks') }} {{ row.counts.tasks ?? 0 }} ·
              {{ t('settings.siteRestore.counts.creds') }} {{ row.counts.creds ?? 0 }}
            </n-text>
            <n-tag v-if="row.auto_included" type="info" size="tiny" data-testid="auto-included">
              {{ t('settings.siteRestore.planAutoIncluded') }}
            </n-tag>
          </span>
          <span data-testid="target-state">{{ targetState(row) }}</span>
          <span><n-tag :type="stateTag(row).type" size="small" :bordered="false" data-testid="state-tag">{{ stateTag(row).label }}</n-tag></span>
        </div>
        <n-text v-if="replaceText(row)" depth="3" class="site-restore__replace" data-testid="replace-detail">
          {{ replaceText(row) }}
        </n-text>
        <n-text v-if="row.kind === 'admin'" depth="3" class="site-restore__admin-warning" data-testid="admin-warning">
          {{ t('settings.siteRestore.planAdminWarning') }}
        </n-text>
        <!-- 批次 9 / R-028-12：覆盖单元可展开（默认收起），左包内 / 右目标机等宽并排 + 三档差量 -->
        <div v-if="row.state_code === 'overwritten'" class="site-restore__diff-toggle-row">
          <n-button
            size="tiny"
            tertiary
            :data-testid="`diff-toggle-${row.unit_id}`"
            @click="toggleDiff(row.unit_id)"
          >
            {{ expanded[row.unit_id] ? t('settings.siteRestore.planDiffCollapse') : t('settings.siteRestore.planDiffExpand') }}
          </n-button>
        </div>
        <div
          v-if="row.state_code === 'overwritten' && expanded[row.unit_id]"
          class="site-restore__diff"
          :data-testid="`diff-panel-${row.unit_id}`"
        >
          <div class="site-restore__diff-grid">
            <div class="site-restore__diff-col" data-testid="diff-pack">
              <n-text strong>{{ t('settings.siteRestore.planDiffPackColumn') }}</n-text>
              <template v-if="row.kind === 'repo'">
                <div class="site-restore__diff-list">
                  <div v-for="line in sideLines(row, 'pack')" :key="`p-${line.name}`" class="site-restore__diff-line">
                    <span class="site-restore__diff-name">{{ line.name }}</span>
                    <n-tag v-if="line.label" :type="line.type" size="tiny" :bordered="false">{{ line.label }}</n-tag>
                  </div>
                  <n-text v-if="sideCount(row, 'pack') === 0" depth="3">{{ t('settings.siteRestore.planDiffNoTasks') }}</n-text>
                  <n-text v-if="moreNames(asStringList(row.existing?.['pack_tasks'])) > 0" depth="3" data-testid="diff-more-pack">
                    {{ t('settings.siteRestore.planDiffMore', { n: moreNames(asStringList(row.existing?.['pack_tasks'])) }) }}
                  </n-text>
                </div>
                <n-text depth="3">{{ t('settings.siteRestore.planDiffCreds', { n: asNumber(row.existing?.['pack_creds']) }) }}</n-text>
                <n-text depth="3">
                  {{ t('settings.siteRestore.planDiffPassfile', { value: yesNo(truthyFlag(row.existing?.['pack_passfile'])) }) }}
                </n-text>
              </template>
              <template v-else-if="row.kind === 'global'">
                <n-text depth="3">{{ t('settings.siteRestore.planDiffConfigRows', { n: asNumber(row.existing?.['pack_config_rows']) }) }}</n-text>
                <n-text depth="3">{{ t('settings.siteRestore.planDiffCreds', { n: asNumber(row.existing?.['pack_creds']) }) }}</n-text>
              </template>
              <n-text v-else depth="3">{{ t('settings.siteRestore.planDiffAdmin') }}</n-text>
            </div>
            <div class="site-restore__diff-col" data-testid="diff-target">
              <n-text strong>{{ t('settings.siteRestore.planDiffTargetColumn') }}</n-text>
              <template v-if="row.kind === 'repo'">
                <div class="site-restore__diff-list">
                  <div v-for="line in sideLines(row, 'target')" :key="`t-${line.name}`" class="site-restore__diff-line">
                    <span class="site-restore__diff-name">{{ line.name }}</span>
                    <n-tag v-if="line.label" :type="line.type" size="tiny" :bordered="false">{{ line.label }}</n-tag>
                  </div>
                  <n-text v-if="sideCount(row, 'target') === 0" depth="3">{{ t('settings.siteRestore.planDiffNoTasks') }}</n-text>
                  <n-text v-if="moreNames(asStringList(row.existing?.['tasks'])) > 0" depth="3" data-testid="diff-more-target">
                    {{ t('settings.siteRestore.planDiffMore', { n: moreNames(asStringList(row.existing?.['tasks'])) }) }}
                  </n-text>
                </div>
                <n-text depth="3">{{ t('settings.siteRestore.planDiffCreds', { n: asNumber(row.existing?.['creds']) }) }}</n-text>
                <n-text depth="3">{{ t('settings.siteRestore.planDiffJobs', { n: asNumber(row.existing?.['jobs']) }) }}</n-text>
                <n-text depth="3">
                  {{ t('settings.siteRestore.planDiffPassfile', { value: yesNo(truthyFlag(row.existing?.['passfile'])) }) }}
                </n-text>
              </template>
              <template v-else-if="row.kind === 'global'">
                <n-text depth="3">{{ t('settings.siteRestore.planDiffConfigRows', { n: asNumber(row.existing?.['config_rows']) }) }}</n-text>
                <n-text depth="3">{{ t('settings.siteRestore.planDiffForms', { n: asNumber(row.existing?.['forms']) }) }}</n-text>
              </template>
              <n-text v-else depth="3">{{ t('settings.siteRestore.planDiffAdmin') }}</n-text>
            </div>
          </div>
          <!-- 图例只在真有任务名差量时出现：global / admin 行没有列表，挂图例是纯噪音 -->
          <div v-if="diffRows(row).length" class="site-restore__diff-legend" data-testid="diff-legend">
            <n-tag v-for="state in DIFF_STATES" :key="state" :type="diffType(state)" size="tiny" :bordered="false">
              {{ diffLabel(state) }}
            </n-tag>
          </div>
        </div>
      </div>
      <n-text v-if="hasAutoIncluded" depth="3" class="site-restore__hint-text" data-testid="plan-dependency-hint">
        {{ t('settings.siteRestore.planDependencyHint') }}
      </n-text>

      <!-- ④ 不会被动到的单元：正面清单，不是「其余」；空清单有专用文案（打磨 #10） -->
      <n-text depth="2" class="site-restore__heading">{{ t('settings.siteRestore.untouchedTitle') }}</n-text>
      <n-text v-if="untouchedNames" depth="3" data-testid="untouched-list">
        {{ untouchedNames }}
      </n-text>
      <n-text v-else depth="3" class="site-restore__hint-text" data-testid="untouched-empty">
        {{ t('settings.siteRestore.untouchedEmpty') }}
      </n-text>

      <!-- ⑤ 阻碍项：非空即禁用「开始恢复」；#5 给可执行的去处（有活跃作业 → 任务页） -->
      <template v-if="blockers.length > 0">
        <n-text depth="2" class="site-restore__heading">{{ t('settings.siteRestore.blockersTitle') }}</n-text>
        <n-alert v-for="(b, i) in blockers" :key="i" type="error" :show-icon="false" data-testid="blocker-row">
          <n-text>{{ b.detail || b.code }}</n-text>
          <n-text v-if="b.action" depth="3" class="site-restore__hint-text">{{ b.action }}</n-text>
          <n-a v-if="blockerJobsLink(String(b.code))" href="/jobs" data-testid="blocker-go-jobs">
            {{ t('settings.siteRestore.blockerGoJobs') }}
          </n-a>
        </n-alert>
      </template>

      <!-- 环境类 ✓ 两项（#5）：无对应 blocker 即通过 -->
      <n-text depth="2" class="site-restore__heading">{{ t('settings.siteRestore.envTitle') }}</n-text>
      <div class="site-restore__env" data-testid="env-checks">
        <n-text :type="envPassfileOk ? 'success' : 'error'" data-testid="env-passfile">
          {{ envPassfileOk ? t('settings.siteRestore.envPassfileOk') : t('settings.siteRestore.envPassfileBad') }}
        </n-text>
        <n-text :type="envConfOk ? 'success' : 'error'" data-testid="env-conf">
          {{ envConfOk ? t('settings.siteRestore.envConfOk') : t('settings.siteRestore.envConfBad') }}
        </n-text>
        <n-text v-if="envDefaultPassfileMissing" type="error" data-testid="env-default-passfile">
          {{ t('settings.siteRestore.envDefaultPassfileBad') }}
        </n-text>
      </div>

      <!-- 分级确认（服务端复核，前端只收集） -->
      <div class="site-restore__confirm" data-testid="confirm-box">
        <n-text depth="3">{{ t(`settings.siteRestore.levels.${level}`) }}</n-text>
        <n-input
          v-if="level === 'L1' || level === 'L2'"
          v-model:value="confirmShort"
          :placeholder="t('settings.siteRestore.confirmShort')"
          style="max-width: 280px"
        />
        <n-checkbox v-if="level === 'L2'" v-model:checked="ackSnapshots">
          {{ t('settings.siteRestore.ackSnapshots') }}
        </n-checkbox>
      </div>

      <n-button type="error" :loading="applying" :disabled="!canApply" @click="onApply">
        {{ t('settings.siteRestore.applyBtn') }}
      </n-button>
    </template>

    <!-- 进度区（#7）：消费批次 1 的 progress 字段 / E77 progress 帧 -->
    <template v-if="report && running">
      <div class="site-restore__divider" />
      <n-text depth="2" class="site-restore__heading">{{ t('settings.siteRestore.progressTitle') }}</n-text>
      <n-text depth="3" data-testid="progress-label">{{ progressLabel }}</n-text>
      <n-progress
        type="line"
        :percentage="progressPercent"
        :height="10"
        :show-indicator="false"
        data-testid="progress-bar"
      />
      <n-text v-if="progressWriting" depth="3" class="site-restore__hint-text" data-testid="progress-writing">
        {{ t('settings.siteRestore.progressWriting', { name: progressWriting }) }}
      </n-text>
      <n-text depth="3" class="site-restore__hint-text" data-testid="progress-completed">
        {{ t('settings.siteRestore.progressCompleted') }}: {{ progressCompleted.join(' ✓ · ') }}<template v-if="progressCompleted.length"> ✓</template>
      </n-text>
      <!-- 打磨 #7：作业在后台跑，离开本页不中断；日志按需展开 -->
      <n-text depth="3" class="site-restore__hint-text" data-testid="can-leave-hint">
        {{ t('settings.siteRestore.progressCanLeave') }}
      </n-text>
      <n-collapse v-if="logLines.length" class="site-restore__log" data-testid="progress-log">
        <n-collapse-item :title="t('settings.siteRestore.progressLogTitle', { n: logLines.length })" name="log">
          <div class="site-restore__log-body">
            <div v-for="(line, i) in logLines" :key="i" class="site-restore__log-line">{{ line }}</div>
          </div>
        </n-collapse-item>
      </n-collapse>
    </template>

    <!-- 结果报告：失败时同样展示；会话失效不清空，等用户点前往登录 -->
    <template v-if="report">
      <div class="site-restore__divider" />
      <n-text depth="2" class="site-restore__heading">{{ t('settings.siteRestore.reportTitle') }}</n-text>
      <n-alert
        :type="report.status === 'success' ? 'success' : ['failed', 'interrupted'].includes(report.status) ? 'error' : 'info'"
        :show-icon="false"
        data-testid="apply-report"
      >
        {{ report.status === 'success' ? t('settings.siteRestore.reportOk') : ['failed', 'interrupted'].includes(report.status) ? t('settings.siteRestore.reportFailed') : t('settings.siteRestore.applyRunning') }}
      </n-alert>
      <n-text depth="3" v-if="runStatus">
        {{ t(`settings.siteRestore.runStatus.${runStatus}`) }}
      </n-text>

      <template v-if="!running">
        <!-- 报告表格（#8）：单元 / 写入 / 自检 -->
        <table class="site-restore__report" data-testid="report-table">
          <thead>
            <tr>
              <th>{{ t('settings.siteRestore.reportColUnit') }}</th>
              <th>{{ t('settings.siteRestore.reportColWrite') }}</th>
              <th>{{ t('settings.siteRestore.reportColVerify') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(row, i) in reportRows" :key="i" data-testid="report-row">
              <td>{{ String(row['name'] ?? '—') }}</td>
              <td>{{ writeText(row) }}</td>
              <td>
                <n-tag :type="verifyTag(row).type" size="small" :bordered="false" data-testid="verify-tag">
                  {{ verifyTag(row).label }}
                </n-tag>
              </td>
            </tr>
          </tbody>
        </table>
        <n-text depth="3" class="site-restore__hint-text" data-testid="report-writes">
          {{ t('settings.siteRestore.reportWrites') }}: {{ writesSummary }}
        </n-text>
        <n-text depth="3" class="site-restore__hint-text" data-testid="report-untouched">
          {{ untouchedText }}
        </n-text>
        <!-- #10 包指纹 + 恢复点名 -->
        <n-text depth="3" class="site-restore__hint-text" data-testid="report-short">
          {{ t('settings.siteRestore.reportShort') }}: {{ report.manifest_short || '—' }} ·
          {{ t('settings.siteRestore.reportPointName') }}: {{ report.restore_point_id || '—' }}
        </n-text>
        <!-- #9 会话警告 + 前往登录 -->
        <n-alert v-if="loggedOut" type="warning" :show-icon="false" class="site-restore__hint" data-testid="session-warning">
          {{ t('settings.siteRestore.reportSessionWarning') }}
        </n-alert>
        <div class="site-restore__report-actions">
          <!-- #11 报告区回滚按钮（第一屏可见，失败时同样可点） -->
          <n-button
            v-if="report.restore_point_id"
            type="error"
            :loading="rollingBack"
            data-testid="report-rollback"
            @click="openRollbackGate"
          >
            {{ t('settings.siteRestore.rollbackBtn') }}
          </n-button>
          <!-- 打磨 #8：报告原始 JSON 可导出留档 -->
          <n-button size="small" tertiary data-testid="report-export" @click="onExportReport">
            {{ t('settings.siteRestore.reportExportBtn') }}
          </n-button>
          <n-a v-if="loggedOut" href="/login" data-testid="go-login" @click="onGoLogin">
            {{ t('settings.siteRestore.reportGoLogin') }}
          </n-a>
        </div>
        <!-- 回滚边界三句：移到报告按钮旁（逐字使用，不改写） -->
        <n-alert v-if="report.restore_point_id" type="warning" :show-icon="false" class="site-restore__hint" data-testid="rollback-boundary-report">
          {{ t('settings.siteRestore.rollbackBoundary') }}
        </n-alert>
      </template>
    </template>

    <n-alert v-if="errorText" type="error" :show-icon="false" class="site-restore__hint" data-testid="plan-error">
      {{ errorText }}
    </n-alert>

    <!-- 报告区回滚确认门：与恢复点列表同一套（无关键词两步 + awaitResult） -->
    <ConfirmGate
      v-model:show="gateShow"
      :title="gateTitle"
      :description="t('settings.siteRestore.rollbackGate.desc', { name: report?.restore_point_id ?? '' })"
      confirm-type="error"
      :loading="rollingBack"
      await-result
      :phase="gatePhase"
      :progress-label="t('settings.siteRestore.rollbackGate.running')"
      :result-text="gateResult"
      @confirm="onGateConfirm"
    >
      <template #preview>
        <n-space vertical :size="4">
          <n-text>{{ t('settings.siteRestore.reportPoint') }}: {{ report?.restore_point_id ?? '—' }}</n-text>
          <n-text depth="3">{{ report?.unit_names.join('、') }}</n-text>
          <n-alert type="warning" :show-icon="false">{{ t('settings.siteRestore.rollbackBoundary') }}</n-alert>
        </n-space>
      </template>
    </ConfirmGate>
  </section>
</template>

<style scoped>
.site-restore__panel {
  padding: 12px 0;
}
.site-restore__heading {
  display: block;
  font-weight: 600;
  margin: 8px 0 4px;
}
.site-restore__row {
  margin: 8px 0;
}
.site-restore__divider {
  height: 1px;
  background: var(--n-border-color, #eee);
  margin: 16px 0;
}
.site-restore__hint {
  margin-top: 8px;
}
.site-restore__hint-text {
  display: block;
  margin-top: 8px;
}
.site-restore__ttl {
  margin: 8px 0;
}
.site-restore__impact-row {
  display: grid;
  grid-template-columns: minmax(0, 2fr) minmax(0, 1fr) minmax(0, 1fr);
  gap: 10px;
  align-items: center;
}
.site-restore__impact-head {
  font-weight: 600;
  opacity: 0.75;
  font-size: 12px;
  padding-bottom: 4px;
}
.site-restore__unit-block {
  padding: 6px 0;
  border-bottom: 1px solid var(--n-border-color, rgba(128, 128, 128, 0.15));
}
.site-restore__unit-name {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.site-restore__replace {
  display: block;
  padding-left: 12px;
  font-size: 12px;
}
.site-restore__admin-warning {
  display: block;
  color: var(--n-warning-color, #f0a020);
  font-size: 12px;
}
/* 批次 9：两列等宽并排；长名称列表在列内滚动，不把影响面整块撑开 */
.site-restore__diff-toggle-row {
  margin-top: 4px;
}
.site-restore__diff {
  margin-top: 8px;
  padding: 8px;
  border: 1px solid var(--n-border-color, rgba(128, 128, 128, 0.16));
  border-radius: 4px;
}
.site-restore__diff-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  gap: 12px;
}
.site-restore__diff-col {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.site-restore__diff-list {
  max-height: 180px;
  overflow-y: auto;
  scrollbar-gutter: stable;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.site-restore__diff-line {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 12px;
  padding: 2px 4px;
  background: rgba(128, 128, 128, 0.08);
  border-radius: 3px;
}
.site-restore__diff-name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.site-restore__diff-legend {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
  margin-top: 8px;
}
@media (max-width: 640px) {
  .site-restore__diff-grid {
    grid-template-columns: 1fr;
  }
}
.site-restore__env {
  display: flex;
  gap: 18px;
  flex-wrap: wrap;
  margin: 4px 0 8px;
}
.site-restore__confirm {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin: 12px 0;
}
.site-restore__report {
  width: 100%;
  border-collapse: collapse;
  margin: 8px 0;
  font-size: 13px;
}
.site-restore__report th,
.site-restore__report td {
  text-align: left;
  padding: 6px 8px;
  border-bottom: 1px solid var(--n-border-color, rgba(128, 128, 128, 0.15));
}
.site-restore__report th {
  font-weight: 600;
  opacity: 0.75;
}
.site-restore__report-actions {
  display: flex;
  align-items: center;
  gap: 16px;
  flex-wrap: wrap;
  margin: 12px 0 4px;
}
/* 打磨 #7：日志折叠块（等宽、限高内滚，不把报告挤下去） */
.site-restore__log {
  margin-top: 8px;
}
.site-restore__log-body {
  max-height: 180px;
  overflow-y: auto;
  font-family: var(--font-family-mono);
  font-size: 12px;
  line-height: 1.6;
  scrollbar-gutter: stable;
}
.site-restore__log-line {
  white-space: pre-wrap;
  word-break: break-all;
  opacity: 0.85;
}
@media (max-width: 640px) {
  .site-restore__impact-row {
    grid-template-columns: 1fr;
    gap: 4px;
  }
}
</style>
