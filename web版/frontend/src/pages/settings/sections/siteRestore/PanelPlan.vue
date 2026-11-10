<script setup lang="ts">
/**
 * 阶段二 / 三：包口令 → 预检影响面 → 分级确认 → apply（PRD 增量 §4 阶段二/三）。
 *
 * 纪律：
 * - 未上传成功不得预检；未成功预检（且阻碍项为 0）不得执行；
 * - 三态用「三种颜色 + 三种动词」，不只靠颜色；「不会被动到的单元」是**正面清单**；
 * - L0 单击 / L1 短码 / L2 短码 + 快照勾选，由服务端复核（这里只收集）；
 * - apply 是异步作业：**立即回 run_id**，续看靠轮询 getSiteRestoreRun（设计
 *   §10.9.5：GET /runs 是刷新页面唯一真源，SSE 只是加速）——不复用 useJobStream
 *   （它绑死 /api/jobs/{id} 与 JobOut 类型），本组件不建 EventSource；
 * - 会话失效时报告**不被 401 轮询冲掉**：报告留在本地响应式状态里，用户点
 *   「前往登录」才离开（旧方案 §10.7.3 缺陷不得复发）。
 */
import { NAlert, NButton, NCheckbox, NInput, NSpace, NTag, NText, useMessage } from 'naive-ui'
import { computed, onScopeDispose, ref } from 'vue'
import { useI18n } from 'vue-i18n'

import { isAppError } from '@/api/http'
import PasswordInput from '@/components/PasswordInput.vue'
import {
  applySiteRestore,
  getSiteRestoreRun,
  planSiteRestore,
} from '@/api/siteRestore'
import type {
  SiteApplyReport,
  SitePackUploadReport,
  SitePlanReport,
  SiteRunReport,
  SiteUnitRow,
} from '@/api/types'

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

const password = ref('')
const planning = ref(false)
const applying = ref(false)
const confirmShort = ref('')
const ackSnapshots = ref(false)
const errorText = ref('')
const report = ref<SiteApplyReport | null>(null)
const runStatus = ref<string | null>(null)
let poller: ReturnType<typeof setInterval> | null = null

const canPlan = computed(() => props.staged !== null && password.value.length > 0 && !planning.value)
const level = computed(() => props.plan?.confirm_level ?? 'L0')
const blockers = computed(() => props.plan?.blockers ?? [])
const canApply = computed(() => {
  if (!props.plan || blockers.value.length > 0 || applying.value) return false
  if (level.value === 'L1' || level.value === 'L2') {
    if (confirmShort.value !== props.plan.confirm_short) return false
  }
  if (level.value === 'L2' && !ackSnapshots.value) return false
  return true
})

function tagType(state: string | null): 'success' | 'warning' | 'default' {
  if (state === '新增') return 'success'
  if (state === '覆盖') return 'warning'
  return 'default'
}
function stateLabel(row: SiteUnitRow): string {
  if (row.state === '新增') return t('settings.siteRestore.states.added')
  if (row.state === '覆盖') return t('settings.siteRestore.states.overwritten')
  return t('settings.siteRestore.states.untouched')
}
function errorKey(err: unknown): string {
  if (isAppError(err) && typeof err.code === 'string') {
    return `settings.siteRestore.errors.${err.code}`
  }
  return 'settings.siteRestore.errors.VALIDATION_ERROR'
}
function showError(err: unknown): void {
  errorText.value = t(errorKey(err), {}, { default: t('settings.siteRestore.errors.VALIDATION_ERROR') })
}

async function onPlan(): Promise<void> {
  if (!props.staged) return
  planning.value = true
  errorText.value = ''
  report.value = null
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

function stopPoller(): void {
  if (poller !== null) {
    clearInterval(poller)
    poller = null
  }
}

/** 轮询 run 记录：终态（success/failed/interrupted）即停；报告留在屏上不被冲掉。 */
function startPolling(runId: string): void {
  stopPoller()
  poller = setInterval(async () => {
    try {
      const run: SiteRunReport = await getSiteRestoreRun(runId)
      runStatus.value = run.status
      if (run.report_json) {
        try {
          const parsed = JSON.parse(run.report_json) as SiteApplyReport
          if (parsed.run_id || parsed.status) report.value = parsed
        } catch { /* 报告尚未落库：保持上一帧 */ }
      }
      if (['success', 'failed', 'interrupted'].includes(run.status)) {
        stopPoller()
        applying.value = false
        if (run.status === 'success') emit('applied')
      }
    } catch {
      // 网络抖动 / 401（会话失效）：停轮询但**不清空报告**，等用户点前往登录
      stopPoller()
      applying.value = false
    }
  }, 1000)
}

async function onApply(): Promise<void> {
  if (!props.plan || !canApply.value) return
  applying.value = true
  errorText.value = ''
  report.value = null
  try {
    const ack = await applySiteRestore({
      plan_fingerprint: props.plan.plan_fingerprint,
      confirm_short: confirmShort.value,
      ack_snapshots: ackSnapshots.value,
    })
    runStatus.value = ack.status
    report.value = ack
    startPolling(ack.run_id)
    message.info(t('settings.siteRestore.applyRunning'))
  } catch (err) {
    showError(err)
    applying.value = false
  }
}

onScopeDispose(stopPoller)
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

    <template v-if="plan">
      <!-- ③ 影响面：逐单元三态（颜色 + 动词）+ 覆盖项现有对象 -->
      <n-text depth="2" class="site-restore__heading">{{ t('settings.siteRestore.selectedTitle') }}</n-text>
      <div v-for="row in plan.selected" :key="row.unit_id" class="site-restore__unit" data-testid="unit-row">
        <n-tag :type="tagType(row.state)" size="small">{{ stateLabel(row) }}</n-tag>
        <n-text>{{ row.name }}</n-text>
        <n-text depth="3">
          {{ t('settings.siteRestore.counts.tasks') }} {{ row.counts.tasks ?? 0 }} ·
          {{ t('settings.siteRestore.counts.creds') }} {{ row.counts.creds ?? 0 }}
        </n-text>
      </div>

      <!-- ④ 不会被动到的单元：正面清单，不是「其余」 -->
      <n-text depth="2" class="site-restore__heading">{{ t('settings.siteRestore.untouchedTitle') }}</n-text>
      <n-text depth="3" data-testid="untouched-list">
        {{ plan.untouched.map((r: SiteUnitRow) => r.name).join('、') || t('settings.siteRestore.pointStatus.unavailable') }}
      </n-text>

      <!-- ⑤ 阻碍项：非空即禁用「开始恢复」 -->
      <template v-if="blockers.length > 0">
        <n-text depth="2" class="site-restore__heading">{{ t('settings.siteRestore.blockersTitle') }}</n-text>
        <n-alert v-for="(b, i) in blockers" :key="i" type="error" :show-icon="false">
          {{ b.detail || b.code }}
        </n-alert>
      </template>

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

    <!-- 结果报告：失败时同样展示；会话失效不清空，等用户点前往登录 -->
    <template v-if="report">
      <div class="site-restore__divider" />
      <n-text depth="2" class="site-restore__heading">{{ t('settings.siteRestore.reportTitle') }}</n-text>
      <n-alert :type="report.status === 'success' ? 'success' : 'error'" :show-icon="false" data-testid="apply-report">
        {{ report.status === 'success' ? t('settings.siteRestore.reportOk') : t('settings.siteRestore.reportFailed') }}
      </n-alert>
      <n-text depth="3" v-if="report.restore_point_id">
        {{ t('settings.siteRestore.reportPoint') }}: {{ report.restore_point_id }}
      </n-text>
      <n-text depth="3" v-if="runStatus">
        {{ t(`settings.siteRestore.runStatus.${runStatus}`) }}
      </n-text>
    </template>

    <n-alert v-if="errorText" type="error" :show-icon="false" class="site-restore__hint" data-testid="plan-error">
      {{ errorText }}
    </n-alert>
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
.site-restore__unit {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 4px 0;
  flex-wrap: wrap;
}
.site-restore__confirm {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin: 12px 0;
}
.site-restore__hint {
  margin-top: 8px;
}
</style>
