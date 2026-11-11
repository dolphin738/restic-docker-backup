<script setup lang="ts">
/**
 * 阶段一（导出配置）+ 阶段二第一步（上传暂存 / 明文包摘要）。
 *
 * 批次 3 / 核查报告 §12.6 前端验收清单 #1、#6：
 * - 单元列表：名称 + N 任务 · N 凭据，未配密码文件的在用仓库置灰给原因，默认全选，
 *   [全选所有单元]，依赖提示；导出请求传真实 owner 口径 units（不再硬编码 null）。
 * - 包摘要 7 项：来自**明文清单**，不需要包口令；短码与后端 P0-8 同源。
 * - 暂存清除后给「请重新上传包」状态位（P1-17 的用户面）。
 *
 * 顺序纪律：先看明文清单摘要（不需口令）→ 再输口令预检（PanelPlan）→ 才看得到
 * 单元名与影响面。倒计时按服务端 ttl_seconds 起算，**不比客户端绝对时间**
 * （时钟偏移会让倒计时变负或永不过期，R-028-11）。
 */
import { NAlert, NButton, NCheckbox, NSpace, NTag, NText, useMessage } from 'naive-ui'
import { computed, onMounted, onScopeDispose, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'

import {
  SITE_V3_PACK_FORMAT,
  SITE_V3_PACK_VERSION,
  clearSitePack,
  exportSiteV3Pack,
  uploadSitePack,
} from '@/api/siteRestore'
import { loadExportUnits, selectedUnitsToPayload, type SiteExportUnit } from '@/api/siteUnits'
import type { SitePackUploadReport } from '@/api/types'
import { isAppError } from '@/api/http'
import { computeManifestShort, parsePackSummary, type SitePackSummary } from '@/utils/sitePackSummary'
import PasswordInput from '@/components/PasswordInput.vue'

const props = defineProps<{ staged: SitePackUploadReport | null }>()
const emit = defineEmits<{
  (e: 'staged', value: SitePackUploadReport): void
  (e: 'cleared'): void
}>()

const { t } = useI18n()
const message = useMessage()

const password = ref('')
const exporting = ref(false)
const uploading = ref(false)
const clearing = ref(false)
const picked = ref<{ name: string; pack: Record<string, unknown> } | null>(null)
const summary = ref<SitePackSummary | null>(null)
const manifestShort = ref<string | null>(null)
const cleared = ref(false)
const errorText = ref('')
const remaining = ref(0)
const fileInput = ref<HTMLInputElement | null>(null)
let timer: ReturnType<typeof setInterval> | null = null
let shortSeq = 0

// ---------------------------------------------------------------- 阶段一：单元清单
const units = ref<SiteExportUnit[]>([])
const unitsLoading = ref(false)
const unitsError = ref(false)
const selected = ref<Set<string>>(new Set())

const enabledCount = computed(() => units.value.filter((u) => !u.disabled).length)
const selectedCount = computed(() => selected.value.size)
const canExport = computed(
  () => password.value.length >= 10 && selectedCount.value > 0 && !exporting.value,
)
const shortLabel = computed(() => {
  if (manifestShort.value) return manifestShort.value
  if (props.staged?.sha256) {
    return t('settings.siteRestore.summaryShortFallback', { short: props.staged.sha256.slice(0, 12) })
  }
  return '—'
})

async function loadUnits(): Promise<void> {
  unitsLoading.value = true
  try {
    const list = await loadExportUnits()
    units.value = list
    // 默认全选（整机搬迁是首要场景）；置灰单元不进集合，避免导出侧 fail-closed 误伤。
    selected.value = new Set(list.filter((u) => !u.disabled).map((u) => u.id))
  } catch {
    unitsError.value = true
  } finally {
    unitsLoading.value = false
  }
}
onMounted(() => { void loadUnits() })

function toggleUnit(unit: SiteExportUnit, checked: unknown): void {
  if (unit.disabled) return
  const next = new Set(selected.value)
  if (checked) next.add(unit.id)
  else next.delete(unit.id)
  selected.value = next
}

function selectAll(): void {
  selected.value = new Set(units.value.filter((u) => !u.disabled).map((u) => u.id))
}

function unitLabel(unit: SiteExportUnit): string {
  if (unit.kind === 'global') return t('settings.siteRestore.unitsGlobal')
  if (unit.kind === 'admin') return t('settings.siteRestore.unitsAdmin')
  return t('settings.siteRestore.unitsRepoPrefix') + unit.name
}

function unitCounts(unit: SiteExportUnit): string {
  if (unit.kind === 'global') return t('settings.siteRestore.unitsConfigRows', { n: unit.configRows })
  if (unit.kind === 'admin') return ''
  return `${t('settings.siteRestore.unitsTasks', { n: unit.tasks })} · ${t('settings.siteRestore.unitsCreds', { n: unit.creds })}`
}

// ---------------------------------------------------------------- 通用错误 / 计时
const shortTtl = computed(() => remaining.value <= 120 && remaining.value > 0)

function errorKey(err: unknown): string {
  if (isAppError(err) && typeof err.code === 'string') {
    return `settings.siteRestore.errors.${err.code}`
  }
  return 'settings.siteRestore.errors.VALIDATION_ERROR'
}
function showError(err: unknown): void {
  errorText.value = t(errorKey(err), {}, { default: t('settings.siteRestore.errors.VALIDATION_ERROR') })
}

/** 导出：包原文经 Blob 落盘，口令不进 URL / 日志 / 存储。 */
async function onExport(): Promise<void> {
  if (!canExport.value) return
  exporting.value = true
  errorText.value = ''
  try {
    const pack = await exportSiteV3Pack({
      password: password.value,
      units: selectedUnitsToPayload(units.value, selected.value),
      include_rclone: true,
    })
    const blob = new Blob([JSON.stringify(pack)], { type: 'application/json' })
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = `restic-web-site-v3-${String(pack.manifest?.created_at ?? '').slice(0, 10)}.json`
    link.click()
    URL.revokeObjectURL(url)
    message.success(t('settings.siteRestore.exportOk'))
  } catch (err) {
    showError(err)
  } finally {
    exporting.value = false
  }
}

/** 选文件：前端第一道形态过滤（非本系统包 / 旧版本包不发请求，R-028-08）。 */
async function onFile(event: Event): Promise<void> {
  errorText.value = ''
  cleared.value = false
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file) return
  try {
    const text = await file.text()
    const pack = JSON.parse(text) as Record<string, unknown>
    if (pack['format'] !== SITE_V3_PACK_FORMAT || pack['version'] !== SITE_V3_PACK_VERSION) {
      errorText.value = `${t('settings.siteRestore.legacyTitle')} — ${t('settings.siteRestore.legacyBody')} ${t('settings.siteRestore.legacyAction')}`
      picked.value = null
      summary.value = null
      manifestShort.value = null
      return
    }
    picked.value = { name: file.name, pack }
    summary.value = parsePackSummary(pack)
    manifestShort.value = null
    // 清单短码（与后端 P0-8 同源）；异步计算，用序号挡住连续选文件的竞态。
    const seq = ++shortSeq
    void computeManifestShort(pack).then((value) => {
      if (seq === shortSeq) manifestShort.value = value
    })
  } catch {
    errorText.value = t('settings.siteRestore.errors.SITE_PACK_INVALID')
    picked.value = null
    summary.value = null
    manifestShort.value = null
  }
}

/** 上传暂存：不输口令；成功后启动 ttl 倒计时。 */
async function onUpload(): Promise<void> {
  if (!picked.value) return
  uploading.value = true
  errorText.value = ''
  try {
    const info = await uploadSitePack({ pack: picked.value.pack })
    cleared.value = false
    emit('staged', info)
    message.success(t('settings.siteRestore.uploadOk'))
  } catch (err) {
    // 旧包服务端 422 SITE_PACK_LEGACY（data.legacy_kind 供三段式分支）
    showError(err)
  } finally {
    uploading.value = false
  }
}

async function onClear(): Promise<void> {
  if (!props.staged) return
  clearing.value = true
  try {
    await clearSitePack(props.staged.pack_id)
    picked.value = null
    summary.value = null
    manifestShort.value = null
    if (fileInput.value) fileInput.value.value = ''
    cleared.value = true
    emit('cleared')
    message.success(t('settings.siteRestore.clearOk'))
  } catch (err) {
    showError(err)
  } finally {
    clearing.value = false
  }
}

function stopTimer(): void {
  if (timer !== null) {
    clearInterval(timer)
    timer = null
  }
}

watch(
  () => props.staged,
  (info) => {
    stopTimer()
    if (info === null) {
      remaining.value = 0
      return
    }
    remaining.value = Math.max(0, info.ttl_seconds)
    // 只按服务端给的秒数递减：不读 Date.now()、不解析 expires_at，避免客户端时钟漂移。
    timer = setInterval(() => {
      remaining.value = Math.max(0, remaining.value - 1)
      if (remaining.value === 0) stopTimer()
    }, 1000)
  },
  { immediate: true },
)
onScopeDispose(stopTimer)
</script>

<template>
  <section class="site-restore__panel" data-testid="panel-export">
    <!-- ① 单元清单（PRD §4 阶段一 / P0-4 的用户面） -->
    <n-text depth="2" class="site-restore__heading">{{ t('settings.siteRestore.unitsTitle') }}</n-text>
    <n-text v-if="unitsLoading" depth="3" data-testid="units-loading">…</n-text>
    <n-alert v-if="unitsError" type="warning" :show-icon="false" class="site-restore__hint" data-testid="units-error">
      {{ t('settings.siteRestore.unitsLoadFailed') }}
    </n-alert>
    <div v-for="unit in units" :key="unit.id" class="site-restore__unit" data-testid="export-unit">
      <n-checkbox
        :checked="selected.has(unit.id)"
        :disabled="unit.disabled"
        @update:checked="v => toggleUnit(unit, v)"
      >
        <span>{{ unitLabel(unit) }}</span>
        <n-text v-if="unitCounts(unit)" depth="3"> · {{ unitCounts(unit) }}</n-text>
      </n-checkbox>
      <n-text v-if="unit.disabled" depth="3" class="site-restore__unit-reason" data-testid="unit-disabled">
        {{ t('settings.siteRestore.unitsPassfileMissing') }}
      </n-text>
    </div>
    <div class="site-restore__unit-actions">
      <n-button size="tiny" tertiary :disabled="units.length === 0" @click="selectAll">
        {{ t('settings.siteRestore.allUnits') }}
      </n-button>
      <n-text depth="3" data-testid="units-selected">
        {{ t('settings.siteRestore.unitsSelectedCount', { n: selectedCount, m: enabledCount }) }}
      </n-text>
      <n-text v-if="selectedCount === 0" depth="3" class="site-restore__none">
        {{ t('settings.siteRestore.unitsNoneSelected') }}
      </n-text>
    </div>
    <n-text depth="3" class="site-restore__hint-text" data-testid="dependency-hint">
      {{ t('settings.siteRestore.unitsDependencyHint') }}
    </n-text>
    <n-text depth="3" class="site-restore__hint-text">{{ t('settings.siteRestore.unitHint') }}</n-text>

    <!-- ② 包口令 -->
    <div class="site-restore__divider" />
    <n-text depth="2" class="site-restore__heading">{{ t('settings.siteRestore.exportTitle') }}</n-text>
    <n-text depth="3">{{ t('settings.siteRestore.exportDesc') }}</n-text>

    <n-space align="center" class="site-restore__row">
      <PasswordInput
        v-model="password"
        :placeholder="t('settings.siteRestore.exportPassword')"
        width="280px"
      />
      <n-button type="primary" :loading="exporting" :disabled="!canExport" @click="onExport">
        {{ t('settings.siteRestore.exportBtn') }}
      </n-button>
    </n-space>

    <div class="site-restore__divider" />

    <!-- ③ 上传暂存 -->
    <n-text depth="2" class="site-restore__heading">{{ t('settings.siteRestore.uploadTitle') }}</n-text>
    <n-text depth="3">{{ t('settings.siteRestore.uploadDesc') }}</n-text>

    <n-space align="center" class="site-restore__row">
      <input ref="fileInput" type="file" accept=".json,application/json" data-testid="pack-file" @change="onFile" />
      <n-button :loading="uploading" :disabled="!picked" @click="onUpload">
        {{ t('settings.siteRestore.uploadBtn') }}
      </n-button>
    </n-space>

    <!-- 包摘要 7 项：明文清单，选完文件即可看，不需要包口令（§12.6 #6） -->
    <template v-if="summary">
      <n-text depth="2" class="site-restore__heading" data-testid="pack-details-title">
        {{ t('settings.siteRestore.summaryTitle') }}
      </n-text>
      <div class="site-restore__details" data-testid="pack-details">
        <div><span>{{ t('settings.siteRestore.summaryFormat') }}</span><span>v{{ summary.version ?? '—' }}</span></div>
        <div><span>{{ t('settings.siteRestore.summaryCreated') }}</span><span>{{ summary.createdAt || '—' }}</span></div>
        <div><span>{{ t('settings.siteRestore.summaryApp') }}</span><span>{{ summary.appVersion || '—' }}</span></div>
        <div><span>{{ t('settings.siteRestore.summaryShort') }}</span><span data-testid="pack-short">{{ shortLabel }}</span></div>
        <div><span>{{ t('settings.siteRestore.summaryUnits') }}</span><span>{{ summary.units }}</span></div>
        <div><span>{{ t('settings.siteRestore.summaryBlocks') }}</span><span>{{ summary.blocks }}</span></div>
        <div>
          <span>{{ t('settings.siteRestore.summarySigned') }}</span>
          <span>{{ summary.signed ? t('settings.siteRestore.summarySignedYes') : t('settings.siteRestore.summarySignedNo') }}</span>
        </div>
      </div>
    </template>

    <template v-if="staged">
      <div class="site-restore__summary" data-testid="pack-summary">
        <n-tag type="info" size="small">v{{ SITE_V3_PACK_VERSION }}</n-tag>
        <n-text depth="3">{{ t('settings.siteRestore.ttlLabel') }}: {{ remaining }} {{ t('settings.siteRestore.ttlUnit') }}</n-text>
        <n-button size="tiny" tertiary :loading="clearing" @click="onClear">
          {{ t('settings.siteRestore.clearBtn') }}
        </n-button>
      </div>
      <n-alert v-if="shortTtl" type="warning" :show-icon="false" class="site-restore__hint">
        {{ t('settings.siteRestore.expiresSoon') }}
      </n-alert>
      <!-- 暂存过期 ≠ 预检过期：前者要重新上传，后者只需重输口令（P0-7 两码拆分） -->
      <n-alert v-if="remaining === 0" type="error" :show-icon="false" class="site-restore__hint">
        {{ t('settings.siteRestore.stagedExpired') }}
      </n-alert>
    </template>

    <n-alert v-if="cleared" type="info" :show-icon="false" class="site-restore__hint" data-testid="reupload-hint">
      {{ t('settings.siteRestore.reuploadHint') }}
    </n-alert>
    <n-alert v-if="errorText" type="error" :show-icon="false" class="site-restore__hint" data-testid="export-error">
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
  margin-bottom: 4px;
}
.site-restore__row {
  margin: 8px 0;
}
.site-restore__divider {
  height: 1px;
  background: var(--n-border-color, #eee);
  margin: 16px 0;
}
.site-restore__summary {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
  margin-top: 8px;
}
.site-restore__hint {
  margin-top: 8px;
}
.site-restore__hint-text {
  display: block;
  margin-top: 8px;
}
.site-restore__unit {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  padding: 4px 0;
}
.site-restore__unit-reason {
  font-size: 12px;
}
.site-restore__unit-actions {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
  margin: 8px 0;
}
.site-restore__none {
  color: var(--n-warning-color, #f0a020);
}
.site-restore__details {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
  gap: 6px 16px;
  margin-top: 8px;
}
.site-restore__details > div {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  padding: 4px 8px;
  background: rgba(128, 128, 128, 0.08);
  border-radius: 4px;
  font-size: 13px;
}
.site-restore__details > div > span:first-child {
  opacity: 0.75;
}
</style>
