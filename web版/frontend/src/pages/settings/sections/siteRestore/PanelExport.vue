<script setup lang="ts">
/**
 * 阶段一：导出 v3 包 + 上传暂存 + 明文包摘要 + 立即清除（PRD 增量 §4 阶段一）。
 *
 * 顺序纪律：先看明文清单摘要（不需口令）→ 再输口令预检（在 PanelPlan）→ 才看得到
 * 单元名与影响面。上传暂存不算 plan 写入；倒计时按服务端 ttl_seconds 起算，
 * **不比客户端绝对时间**（时钟偏移会让倒计时变负或永不过期，R-028-11）。
 */
import { NAlert, NButton, NSpace, NTag, NText, useMessage } from 'naive-ui'
import { computed, onScopeDispose, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'

import {
  SITE_V3_PACK_FORMAT,
  SITE_V3_PACK_VERSION,
  clearSitePack,
  exportSiteV3Pack,
  uploadSitePack,
} from '@/api/siteRestore'
import type { SitePackUploadReport } from '@/api/types'
import { isAppError } from '@/api/http'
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
const errorText = ref('')
const remaining = ref(0)
let timer: ReturnType<typeof setInterval> | null = null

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
  if (password.value.length < 10) {
    message.error(t('settings.siteRestore.errors.VALIDATION_ERROR'))
    return
  }
  exporting.value = true
  errorText.value = ''
  try {
    const pack = await exportSiteV3Pack({
      password: password.value,
      units: null,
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
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file) return
  try {
    const text = await file.text()
    const pack = JSON.parse(text) as Record<string, unknown>
    if (pack['format'] !== SITE_V3_PACK_FORMAT || pack['version'] !== SITE_V3_PACK_VERSION) {
      errorText.value = `${t('settings.siteRestore.legacyTitle')} — ${t('settings.siteRestore.legacyBody')} ${t('settings.siteRestore.legacyAction')}`
      picked.value = null
      return
    }
    picked.value = { name: file.name, pack }
  } catch {
    errorText.value = t('settings.siteRestore.errors.SITE_PACK_INVALID')
    picked.value = null
  }
}

/** 上传暂存：不输口令；成功后启动 ttl 倒计时。 */
async function onUpload(): Promise<void> {
  if (!picked.value) return
  uploading.value = true
  errorText.value = ''
  try {
    const info = await uploadSitePack({ pack: picked.value.pack })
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
    <n-text depth="2" class="site-restore__heading">{{ t('settings.siteRestore.exportTitle') }}</n-text>
    <n-text depth="3">{{ t('settings.siteRestore.exportDesc') }}</n-text>

    <n-space align="center" class="site-restore__row">
      <PasswordInput
        v-model="password"
        :placeholder="t('settings.siteRestore.exportPassword')"
        width="280px"
      />
      <n-button type="primary" :loading="exporting" :disabled="password.length < 10" @click="onExport">
        {{ t('settings.siteRestore.exportBtn') }}
      </n-button>
    </n-space>

    <div class="site-restore__divider" />

    <n-text depth="2" class="site-restore__heading">{{ t('settings.siteRestore.uploadTitle') }}</n-text>
    <n-text depth="3">{{ t('settings.siteRestore.uploadDesc') }}</n-text>

    <n-space align="center" class="site-restore__row">
      <input type="file" accept=".json,application/json" data-testid="pack-file" @change="onFile" />
      <n-button :loading="uploading" :disabled="!picked" @click="onUpload">
        {{ t('settings.siteRestore.uploadBtn') }}
      </n-button>
    </n-space>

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
      <n-alert v-if="remaining === 0" type="error" :show-icon="false" class="site-restore__hint">
        {{ t('settings.siteRestore.expired') }}
      </n-alert>
    </template>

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
</style>
