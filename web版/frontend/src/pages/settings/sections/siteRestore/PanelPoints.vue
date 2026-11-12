<script setup lang="ts">
/**
 * 恢复点列表（常驻卡片底部，PRD 增量 §4 阶段三 / R-028-07）。
 *
 * - 列表只回显示名 / 短码 / 状态（后端不回不透明 unit_id，R-028-02）；
 * - 回滚按钮旁必须逐字展示 PRD 定稿的三句边界（不改写、不缩略）；
 * - 回滚自身也生成新的一代：成功后 bump version，容器通知刷新列表；
 * - M1：「已被淘汰」由后端墓碑表派生真实行；manual 现场可打标「待清理」，
 *   打标本身不删目录，真正删除在每日清理周期（文案不承诺具体钟点）。
 * - 打磨 #10 / P2-8 收口：状态判定只读机读码 status_code，文案全走 i18n；
 *   后端不再回中文字面量，切语言不会再让回滚按钮静默消失。
 */
import { NAlert, NButton, NSpace, NTag, NText, useMessage } from 'naive-ui'
import { onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'

import ConfirmGate from '@/components/ConfirmGate.vue'
import { isAppError } from '@/api/http'
import { listSiteRestorePoints, requestPointEviction, rollbackSiteRestore } from '@/api/siteRestore'
import type { SiteRestorePointOut } from '@/api/types'

const props = defineProps<{ version: number }>()
const emit = defineEmits<{ (e: 'rolled-back'): void }>()

const { t } = useI18n()
const message = useMessage()

const points = ref<SiteRestorePointOut[]>([])
const loading = ref(false)
const rollingBack = ref<string | null>(null)
const marking = ref<string | null>(null)
const errorText = ref('')

// 确认门（AGENTS.md「危险操作复用 ConfirmGate.vue」；owner 2026-11-12 裁决接入）：
// 无关键词两步（预览 → 二次确认，对齐 A7 原位恢复口径）；awaitResult = 回滚是
// 耗时不可逆动作，弹窗留在原地展示 执行中 → 成功/失败，不靠 toast 一闪而过。
const gateShow = ref(false)
const gatePoint = ref<SiteRestorePointOut | null>(null)
const gatePhase = ref<'running' | 'done' | 'failed' | null>(null)
const gateResult = ref('')
const gateTitle = t('settings.siteRestore.rollbackGate.title')

function errorKey(err: unknown): string {
  if (isAppError(err) && typeof err.code === 'string') {
    return `settings.siteRestore.errors.${err.code}`
  }
  return 'settings.siteRestore.errors.VALIDATION_ERROR'
}
function showError(err: unknown): string {
  const text = t(errorKey(err), {}, { default: t('settings.siteRestore.errors.VALIDATION_ERROR') })
  errorText.value = text
  return text
}

async function refresh(): Promise<void> {
  loading.value = true
  try {
    points.value = await listSiteRestorePoints()
  } catch (err) {
    showError(err)
  } finally {
    loading.value = false
  }
}

/** 打开确认门（预览步展示边界三句 + 恢复点名）；真正调用在 onGateConfirm。 */
function openRollbackGate(point: SiteRestorePointOut): void {
  gatePoint.value = point
  gatePhase.value = null
  gateResult.value = ''
  gateShow.value = true
}

/** 确认门第三步：执行回滚；awaitResult 阶段驱动弹窗内结果，成功后关门刷新。 */
async function onGateConfirm(): Promise<void> {
  const point = gatePoint.value
  if (!point) return
  rollingBack.value = point.point_id
  errorText.value = ''
  gatePhase.value = 'running'
  try {
    await rollbackSiteRestore(point.point_id)
    gatePhase.value = 'done'
    gateResult.value = t('settings.siteRestore.rollbackOk')
    message.success(t('settings.siteRestore.rollbackOk'))
    emit('rolled-back')
    await refresh()
    gateShow.value = false
  } catch (err) {
    gatePhase.value = 'failed'
    gateResult.value = showError(err)
    gateShow.value = false
  } finally {
    rollingBack.value = null
  }
}

/** 打磨 #9：恢复点时间按**本地时区**显示（MM-DD HH:mm），原始 ISO 放 title 备查。
 * 解析失败原样返回——显示不了不该比显示错更糟。 */
function formatPointTime(iso: string | null): string {
  if (!iso) return '—'
  const at = new Date(iso)
  if (Number.isNaN(at.getTime())) return iso
  const pad = (n: number): string => String(n).padStart(2, '0')
  return `${pad(at.getMonth() + 1)}-${pad(at.getDate())} ${pad(at.getHours())}:${pad(at.getMinutes())}`
}

/** M1：打标 / 撤销只改 state.json 标记，删除由每日周期执行；撤销在删除前一直有效。 */
async function toggleEvict(point: SiteRestorePointOut): Promise<void> {
  marking.value = point.point_id
  errorText.value = ''
  try {
    await requestPointEviction(point.point_id, point.status_code !== 'marked')
    message.success(t('settings.siteRestore.evictRequestOk'))
    await refresh()
  } catch (err) {
    showError(err)
  } finally {
    marking.value = null
  }
}

/** 机读码 → i18n 键 / tag 颜色（单一映射，statusLabel 与 statusType 共用）。 */
const STATUS_VIEW: Record<string, { key: string; type: 'success' | 'warning' | 'default' }> = {
  available: { key: 'settings.siteRestore.pointStatus.available', type: 'success' },
  used: { key: 'settings.siteRestore.pointStatus.used', type: 'warning' },
  evicted: { key: 'settings.siteRestore.pointStatus.evicted', type: 'default' },
  marked: { key: 'settings.siteRestore.pointStatus.marked', type: 'warning' },
}
const UNKNOWN_VIEW = { key: 'settings.siteRestore.pointStatus.unavailable', type: 'default' as const }
function statusView(code: string): { key: string; type: 'success' | 'warning' | 'default' } {
  return STATUS_VIEW[code] ?? UNKNOWN_VIEW
}
function statusLabel(code: string): string { return t(statusView(code).key) }
function statusType(code: string): 'success' | 'warning' | 'default' { return statusView(code).type }

onMounted(refresh)
watch(() => props.version, () => { void refresh() })
</script>

<template>
  <section class="site-restore__panel" data-testid="panel-points">
    <div class="site-restore__divider" />
    <n-text depth="2" class="site-restore__heading">{{ t('settings.siteRestore.pointsTitle') }}</n-text>

    <n-text v-if="!loading && points.length === 0" depth="3" data-testid="points-empty">
      {{ t('settings.siteRestore.pointsEmpty') }}
    </n-text>

    <div v-for="point in points" :key="point.point_id" class="site-restore__point" data-testid="point-row">
      <n-text depth="3" :title="point.created_at" data-testid="point-time">{{ formatPointTime(point.created_at) }}</n-text>
      <n-text>{{ point.unit_names.join('、') }}</n-text>
      <n-text depth="3">{{ point.manifest_short }}</n-text>
      <n-tag :type="statusType(point.status_code)" size="small">{{ statusLabel(point.status_code) }}</n-tag>
      <n-button
        v-if="point.status_code === 'available'"
        size="tiny"
        type="error"
        :loading="rollingBack === point.point_id"
        data-testid="point-rollback"
        @click="openRollbackGate(point)"
      >
        {{ t('settings.siteRestore.rollbackBtn') }}
      </n-button>
      <n-button
        v-if="point.can_request_evict"
        size="tiny"
        :loading="marking === point.point_id"
        data-testid="point-evict-toggle"
        @click="toggleEvict(point)"
      >
        {{ point.status_code === 'marked' ? t('settings.siteRestore.unmarkEvictBtn') : t('settings.siteRestore.markEvictBtn') }}
      </n-button>
    </div>

    <!-- M1：待清理点的处置说明——只说「每日清理 / 最长 24 小时」，不承诺具体钟点 -->
    <n-alert
      v-if="points.some(p => p.status_code === 'marked')"
      type="warning"
      :show-icon="false"
      class="site-restore__boundary"
      data-testid="points-marked-hint"
    >
      {{ t('settings.siteRestore.markedHint') }}
    </n-alert>

    <!-- S1-1 / S1-7 运维提示：key 与口令文件同卷，丢失即全部恢复点不可读 -->
    <n-alert type="info" :show-icon="false" class="site-restore__boundary" data-testid="points-key-hint">
      {{ t('settings.siteRestore.pointsKeyHint') }}
    </n-alert>

    <!-- 回滚边界：PRD 定稿三句，逐字使用（不改写） -->
    <n-alert type="warning" :show-icon="false" class="site-restore__boundary" data-testid="rollback-boundary">
      {{ t('settings.siteRestore.rollbackBoundary') }}
    </n-alert>

    <n-space v-if="errorText" class="site-restore__hint">
      <n-alert type="error" :show-icon="false">{{ errorText }}</n-alert>
    </n-space>

    <!-- 回滚确认门：无关键词两步（预览 = 边界三句逐字 + 恢复点名）→ 二次确认；
         awaitResult 由 phase 驱动弹窗内 执行中 → 成功/失败，不靠 toast 一闪而过 -->
    <ConfirmGate
      v-model:show="gateShow"
      :title="gateTitle"
      :description="t('settings.siteRestore.rollbackGate.desc', { name: gatePoint?.manifest_short ?? '' })"
      confirm-type="error"
      :loading="rollingBack !== null"
      await-result
      :phase="gatePhase"
      :progress-label="t('settings.siteRestore.rollbackGate.running')"
      :result-text="gateResult"
      @confirm="onGateConfirm"
    >
      <template #preview>
        <n-space vertical :size="4">
          <n-text>{{ t('settings.siteRestore.reportPoint') }}: {{ gatePoint?.manifest_short ?? '—' }}</n-text>
          <n-text depth="3">{{ gatePoint?.unit_names.join('、') }}</n-text>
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
.site-restore__divider {
  height: 1px;
  background: var(--n-border-color, #eee);
  margin: 16px 0;
}
.site-restore__point {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
  padding: 6px 0;
}
.site-restore__boundary {
  margin-top: 12px;
}
.site-restore__hint {
  margin-top: 8px;
}
</style>
