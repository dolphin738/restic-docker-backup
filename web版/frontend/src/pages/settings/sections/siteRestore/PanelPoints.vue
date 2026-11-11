<script setup lang="ts">
/**
 * 恢复点列表（常驻卡片底部，PRD 增量 §4 阶段三 / R-028-07）。
 *
 * - 列表只回显示名 / 短码 / 状态（后端不回不透明 unit_id，R-028-02）；
 * - 回滚按钮旁必须逐字展示 PRD 定稿的三句边界（不改写、不缩略）；
 * - 回滚自身也生成新的一代：成功后 bump version，容器通知刷新列表；
 * - 状态「已被淘汰」由 W10 UI 按「曾见过但已不在列表」呈现（W4 只删目录、
 *   不留墓碑），列表本身天然不含该行——本组件不伪造行。
 */
import { NAlert, NButton, NSpace, NTag, NText, useMessage } from 'naive-ui'
import { onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'

import { isAppError } from '@/api/http'
import { listSiteRestorePoints, rollbackSiteRestore } from '@/api/siteRestore'
import type { SiteRestorePointOut } from '@/api/types'

const props = defineProps<{ version: number }>()
const emit = defineEmits<{ (e: 'rolled-back'): void }>()

const { t } = useI18n()
const message = useMessage()

const points = ref<SiteRestorePointOut[]>([])
const loading = ref(false)
const rollingBack = ref<string | null>(null)
const errorText = ref('')

function errorKey(err: unknown): string {
  if (isAppError(err) && typeof err.code === 'string') {
    return `settings.siteRestore.errors.${err.code}`
  }
  return 'settings.siteRestore.errors.VALIDATION_ERROR'
}
function showError(err: unknown): void {
  errorText.value = t(errorKey(err), {}, { default: t('settings.siteRestore.errors.VALIDATION_ERROR') })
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

async function onRollback(point: SiteRestorePointOut): Promise<void> {
  rollingBack.value = point.point_id
  errorText.value = ''
  try {
    await rollbackSiteRestore(point.point_id)
    message.success(t('settings.siteRestore.rollbackOk'))
    emit('rolled-back')
    await refresh()
  } catch (err) {
    showError(err)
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

function statusLabel(status: string): string {
  if (status === '可回滚') return t('settings.siteRestore.pointStatus.available')
  if (status === '已被使用') return t('settings.siteRestore.pointStatus.used')
  if (status === '已被淘汰') return t('settings.siteRestore.pointStatus.evicted')
  return t('settings.siteRestore.pointStatus.unavailable')
}
function statusType(status: string): 'success' | 'warning' | 'default' {
  if (status === '可回滚') return 'success'
  if (status === '已被使用') return 'warning'
  return 'default'
}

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
      <n-tag :type="statusType(point.status)" size="small">{{ statusLabel(point.status) }}</n-tag>
      <n-button
        v-if="point.status === '可回滚'"
        size="tiny"
        type="error"
        :loading="rollingBack === point.point_id"
        @click="onRollback(point)"
      >
        {{ t('settings.siteRestore.rollbackBtn') }}
      </n-button>
    </div>

    <!-- 回滚边界：PRD 定稿三句，逐字使用（不改写） -->
    <n-alert type="warning" :show-icon="false" class="site-restore__boundary" data-testid="rollback-boundary">
      {{ t('settings.siteRestore.rollbackBoundary') }}
    </n-alert>

    <n-space v-if="errorText" class="site-restore__hint">
      <n-alert type="error" :show-icon="false">{{ errorText }}</n-alert>
    </n-space>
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
