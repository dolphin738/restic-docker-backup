<script setup lang="ts">
/**
 * 设置 · 存储与清理（M3；设置页内分区，不新增一级导航 / 路由）。
 *
 * - 每行一项（9 项）：名称 / 当前占用 / 保留期 / 上次维护 / 立即清理；
 * - 占用按 usage_rows / usage_files / usage_bytes 渲染，字节走 utils/format 并标「约」；
 * - 保留期仅 config_key 非空才可编辑，复用既有 PUT /api/config（putConfig）保存；
 * - 恢复点行额外展示 restore_points_summary 的 manual / marked / evicted 计数；
 * - 立即清理：先 dry_run=true 预览 → estimated_* 进 ConfirmGate.#preview →
 *   用户二次确认后才 dry_run=false 真删 → 刷新清单；0 候选给空态并禁用真删。
 *
 * 错误口径：maintenance 两次调用均 silent（页面层 useMessage 统一提示），
 * 加载失败走内联错误态 + 重试；所有文案走 i18n，无硬编码。
 */
import {
  NAlert,
  NButton,
  NCard,
  NEmpty,
  NInputNumber,
  NSpace,
  NSpin,
  NTag,
  NText,
  useMessage,
} from 'naive-ui'
import { onMounted, reactive, ref } from 'vue'
import { useI18n } from 'vue-i18n'

import ConfirmGate from '@/components/ConfirmGate.vue'
import { putConfig } from '@/api/config'
import { listMaintenanceItems, runMaintenanceCleanup } from '@/api/maintenance'
import type {
  MaintenanceCleanupResponse,
  MaintenanceItem,
  RestorePointsSummary,
} from '@/api/types'
import { formatDateTimeOr } from '@/utils/datetime'
import { formatBytes } from '@/utils/format'

const { t } = useI18n()
const message = useMessage()

/** 批次 9 / R-028-18：代数键由后端下发当前生效值与上限，前端不硬编码阈值。 */
const KEEP_COUNT_CONFIG_KEY = 'retention.site_restore_keep_count'
const keepCountDraft = ref<number | null>(null)
const keepCountSaving = ref(false)

const items = ref<MaintenanceItem[]>([])
const restorePointsSummary = ref<RestorePointsSummary | null>(null)
const globalLastRun = ref<string | null>(null)
const loading = ref(false)
const errorText = ref('')
const loaded = ref(false)

/** 保留期编辑草稿：按 item.name 索引，避开 config_key 的 string|null 联合类型。 */
const retentionDraft = reactive<Record<string, number | null>>({})
const savingName = ref<string | null>(null)

function itemName(name: string): string {
  return t(`settings.storage.items.${name}`)
}

function usageEmpty(item: MaintenanceItem): boolean {
  return item.usage_rows === null && item.usage_files === null && item.usage_bytes === null
}

async function refresh(): Promise<void> {
  loading.value = true
  errorText.value = ''
  try {
    const data = await listMaintenanceItems()
    items.value = data.items
    restorePointsSummary.value = data.restore_points_summary
    keepCountDraft.value = data.restore_points_summary?.keep_count ?? null
    globalLastRun.value = data.last_run_at
    for (const item of data.items) {
      retentionDraft[item.name] = item.retention_days
    }
    loaded.value = true
  } catch {
    errorText.value = t('settings.storage.error')
  } finally {
    loading.value = false
  }
}

onMounted(refresh)

/** 保存保留期：config_key 由后端下发，值一律十进制字符串；<=0 = 不启用。 */
async function onSaveRetention(item: MaintenanceItem): Promise<void> {
  if (!item.config_key) return
  savingName.value = item.name
  try {
    await putConfig({ [item.config_key]: String(retentionDraft[item.name] ?? 0) })
    message.success(t('settings.storage.retention.saved'))
    await refresh()
  } catch {
    // 422 / ENV_OVERRIDDEN 等由 http 层全局提示，这里只保证 loading 复位
  } finally {
    savingName.value = null
  }
}

/** 保存恢复点保留代数：与保留期同一条 PUT /api/config 通道（不新增端点）。 */
async function onSaveKeepCount(): Promise<void> {
  keepCountSaving.value = true
  try {
    await putConfig({ [KEEP_COUNT_CONFIG_KEY]: String(keepCountDraft.value ?? 0) })
    message.success(t('settings.storage.retention.keepCountSaved'))
    await refresh()
  } catch {
    // 422 / ENV_OVERRIDDEN 等由 http 层全局提示，这里只保证 loading 复位
  } finally {
    keepCountSaving.value = false
  }
}

// ---------------------------------------------------------------- 立即清理（预览 → 确认 → 真删）
const gateShow = ref(false)
const gateItem = ref<MaintenanceItem | null>(null)
const gateDryRun = ref<MaintenanceCleanupResponse | null>(null)
const gatePhase = ref<'running' | 'done' | 'failed' | null>(null)
const gateResultText = ref('')
const cleanupExecuting = ref(false)
const dryRunningName = ref<string | null>(null)

/** 打开确认门：先跑 dry_run 拿到 estimated_*，结果到手后才展示预览。 */
async function openCleanupGate(item: MaintenanceItem): Promise<void> {
  gateItem.value = item
  gateDryRun.value = null
  gatePhase.value = null
  gateResultText.value = ''
  errorText.value = ''
  dryRunningName.value = item.name
  try {
    const res = await runMaintenanceCleanup({ name: item.name, dry_run: true })
    gateDryRun.value = res
    if (res.estimated_deleted === 0) {
      // 0 候选：直接进结果阶段展示空态文案，确认门不再出现「确认执行」真删按钮
      gatePhase.value = 'done'
      gateResultText.value = t('settings.storage.cleanup.empty')
    }
    gateShow.value = true
  } catch {
    message.error(t('settings.storage.cleanup.dryRunFailed'))
  } finally {
    dryRunningName.value = null
  }
}

/** 第三步确认：此时才调用 dry_run=false 真删，成功后刷新清单。 */
async function onGateConfirm(): Promise<void> {
  const item = gateItem.value
  if (!item || cleanupExecuting.value) return
  if (gateDryRun.value?.estimated_deleted === 0) return
  cleanupExecuting.value = true
  gatePhase.value = 'running'
  try {
    const res = await runMaintenanceCleanup({ name: item.name, dry_run: false })
    const successText = t('settings.storage.cleanup.success', {
      n: res.deleted,
      size: formatBytes(res.freed_bytes),
    })
    gatePhase.value = 'done'
    gateResultText.value = successText
    message.success(successText)
    await refresh()
    gateShow.value = false
  } catch {
    gatePhase.value = 'failed'
    gateResultText.value = t('settings.storage.cleanup.failed')
    message.error(t('settings.storage.cleanup.failed'))
    gateShow.value = false
  } finally {
    cleanupExecuting.value = false
  }
}
</script>

<template>
  <n-card id="sec-storage" class="settings__panel" :title="t('settings.storage.title')" size="small">
    <n-space vertical :size="12">
      <n-text depth="3">{{ t('settings.storage.desc') }}</n-text>
      <n-text depth="3" data-testid="storage-global-last-run">
        {{
          t('settings.storage.globalLastRun', {
            time: formatDateTimeOr(globalLastRun, t('settings.storage.lastRun.none')),
          })
        }}
      </n-text>

      <!-- 加载态 -->
      <n-space v-if="loading" align="center" :size="8" data-testid="storage-loading">
        <n-spin size="small" />
        <n-text depth="3">{{ t('settings.storage.loading') }}</n-text>
      </n-space>

      <!-- 错误态（内联 + 重试） -->
      <n-space v-else-if="errorText" vertical :size="8" data-testid="storage-error">
        <n-alert type="error" :show-icon="false">{{ errorText }}</n-alert>
        <n-button size="small" @click="refresh">{{ t('common.retry') }}</n-button>
      </n-space>

      <!-- 空态 -->
      <n-empty
        v-else-if="loaded && items.length === 0"
        :description="t('settings.storage.empty')"
        data-testid="storage-empty"
      />

      <!-- 清单 -->
      <template v-else-if="!loading && !errorText && items.length > 0">
        <div class="storage__header">
          <n-text depth="3">{{ t('settings.storage.columns.name') }}</n-text>
          <n-text depth="3">{{ t('settings.storage.columns.usage') }}</n-text>
          <n-text depth="3">{{ t('settings.storage.columns.retention') }}</n-text>
          <n-text depth="3">{{ t('settings.storage.columns.lastRun') }}</n-text>
          <n-text depth="3">{{ t('settings.storage.columns.actions') }}</n-text>
        </div>

        <div v-for="item in items" :key="item.name" class="storage__row" data-testid="storage-row">
          <div class="storage__cell storage__name">
            <n-text strong>{{ itemName(item.name) }}</n-text>
          </div>

          <div class="storage__cell storage__usage" data-testid="storage-usage">
            <n-text v-if="item.usage_rows !== null" depth="3">
              {{ t('settings.storage.usage.rows', { n: item.usage_rows }) }}
            </n-text>
            <n-text v-if="item.usage_files !== null" depth="3">
              {{ t('settings.storage.usage.files', { n: item.usage_files }) }}
            </n-text>
            <n-text v-if="item.usage_bytes !== null" depth="3">
              {{ t('settings.storage.usage.bytes', { size: formatBytes(item.usage_bytes) }) }}
            </n-text>
            <n-text v-if="usageEmpty(item)" depth="3">{{ t('settings.storage.usage.empty') }}</n-text>
            <n-text v-if="item.usage_truncated" depth="3">{{ t('settings.storage.usage.truncated') }}</n-text>
          </div>

          <div class="storage__cell storage__retention" data-testid="storage-retention">
            <template v-if="item.config_key">
              <n-input-number
                v-model:value="retentionDraft[item.name]"
                :min="0"
                :show-button="false"
                size="small"
                class="storage__number"
              />
              <n-button size="tiny" :loading="savingName === item.name" @click="onSaveRetention(item)">
                {{ t('common.save') }}
              </n-button>
              <n-text v-if="(retentionDraft[item.name] ?? 0) <= 0" depth="3">
                {{ t('settings.storage.retention.disabled') }}
              </n-text>
            </template>
            <!-- config_key 为空 = 恒按内部规则（TTL / expires_at）清理，
                 default_days=0 并非「不启用」，不能复用 disabled 文案。 -->
            <template v-else>
              <n-text depth="3">{{ t('settings.storage.retention.internal') }}</n-text>
            </template>
          </div>

          <div class="storage__cell storage__last" data-testid="storage-last-run">
            <n-text depth="3">
              {{ formatDateTimeOr(item.last_run_at, t('settings.storage.lastRun.none')) }}
            </n-text>
          </div>

          <div class="storage__cell storage__actions">
            <n-button
              size="small"
              type="warning"
              :loading="dryRunningName === item.name"
              data-testid="cleanup-btn"
              @click="openCleanupGate(item)"
            >
              {{ t('settings.storage.cleanup.button') }}
            </n-button>
          </div>

          <!-- 恢复点行额外展示 manual / marked / evicted 计数 -->
          <div
            v-if="item.name === 'restore_points' && restorePointsSummary"
            class="storage__points"
            data-testid="restore-points-summary"
          >
            <n-tag size="small" type="warning">
              {{ t('settings.storage.restorePoints.manual', { n: restorePointsSummary.manual }) }}
            </n-tag>
            <n-tag size="small" type="warning">
              {{ t('settings.storage.restorePoints.marked', { n: restorePointsSummary.marked }) }}
            </n-tag>
            <n-tag size="small" type="default">
              {{ t('settings.storage.restorePoints.evicted', { n: restorePointsSummary.evicted }) }}
            </n-tag>
            <!-- 批次 9 / R-028-18：代数可配（0 = 不按代数淘汰；上限由后端下发） -->
            <div class="storage__keep-count" data-testid="keep-count-control">
              <n-text depth="3">{{ t('settings.storage.retention.keepCount') }}</n-text>
              <n-input-number
                v-model:value="keepCountDraft"
                :min="0"
                :max="restorePointsSummary.keep_count_max"
                :show-button="false"
                size="small"
                class="storage__number"
                data-testid="keep-count-input"
              />
              <n-button
                size="tiny"
                :loading="keepCountSaving"
                data-testid="keep-count-save"
                @click="onSaveKeepCount"
              >
                {{ t('common.save') }}
              </n-button>
              <n-text depth="3">
                {{ t('settings.storage.retention.keepCountHint', { max: restorePointsSummary.keep_count_max }) }}
              </n-text>
            </div>
          </div>
        </div>
      </template>
    </n-space>

    <!-- 确认门：awaitResult 由 phase 驱动 执行中 → 结果；0 候选直接进 done 空态，
         结果阶段取代步进，真删「确认执行」按钮不再出现。 -->
    <ConfirmGate
      v-model:show="gateShow"
      :title="t('settings.storage.cleanup.gateTitle', { name: gateItem ? itemName(gateItem.name) : '' })"
      :description="t('settings.storage.cleanup.gateDesc')"
      :loading="cleanupExecuting"
      confirm-type="error"
      await-result
      :phase="gatePhase"
      :progress-label="t('settings.storage.cleanup.running')"
      :result-text="gateResultText"
      @confirm="onGateConfirm"
    >
      <template #preview>
        <n-space vertical :size="8">
          <n-text>
            {{ t('settings.storage.cleanup.previewDeleted', { n: gateDryRun?.estimated_deleted ?? 0 }) }}
          </n-text>
          <n-text>
            {{ t('settings.storage.cleanup.previewBytes', { size: formatBytes(gateDryRun?.estimated_bytes ?? 0) }) }}
          </n-text>
          <n-text v-if="gateDryRun?.skipped_reason" depth="3">
            {{ t('settings.storage.cleanup.previewSkipped', { reason: gateDryRun.skipped_reason }) }}
          </n-text>
          <n-text v-if="(gateDryRun?.failures?.length ?? 0) > 0" depth="3">
            {{ t('settings.storage.cleanup.previewFailures', { n: (gateDryRun?.failures ?? []).length }) }}
          </n-text>
          <n-empty
            v-if="(gateDryRun?.estimated_deleted ?? 0) === 0"
            :description="t('settings.storage.cleanup.empty')"
          />
        </n-space>
      </template>
    </ConfirmGate>
  </n-card>
</template>

<style scoped>
.storage__header,
.storage__row {
  display: grid;
  grid-template-columns: 1.1fr 1.8fr 1.5fr 1.3fr 0.8fr;
  gap: 12px;
  align-items: center;
}
.storage__header {
  padding: 4px 0;
  border-bottom: 1px solid var(--n-border-color, #eee);
  font-size: 12px;
}
.storage__row {
  padding: 10px 0;
  border-bottom: 1px solid var(--n-border-color, #eee);
}
.storage__cell {
  min-width: 0;
}
.storage__usage,
.storage__retention {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}
.storage__number {
  width: 92px;
}
.storage__points {
  grid-column: 1 / -1;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.storage__keep-count {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  width: 100%;
  margin-top: 4px;
  font-size: 12px;
}
</style>
