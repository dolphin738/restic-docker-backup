<script setup lang="ts">
/**
 * 阶段一（导出配置）+ 阶段二第一步（上传暂存 / 明文包摘要）。
 *
 * 批次 3 / 核查报告 §12.6 前端验收清单 #1、#6：
 * - 单元列表：名称 + N 任务 · N 凭据，未配密码文件的在用仓库置灰给原因，默认全选，
 *   [全选所有单元]，依赖提示；导出请求传真实 owner 口径 units（不再硬编码 null）。
 * - 包摘要 6 项：来自**明文清单**，不需要包口令；短码与后端 P0-8 同源。
 * - 暂存清除后给「请重新上传包」状态位（P1-17 的用户面）。
 *
 * 批次 10 / 核查报告 §9.10：
 * - `R-028-14` 残留：点「自动加入」的必需依赖时，脚注同节点换文案给「请一并取消 X」引导
 *   （不新增节点，避免下方内容被顶走；行级 tooltip 同源）。
 * - `R-028-16` 已取消：包摘要移除「是否签名」行，不再显示误导性的「未签名」。
 *
 * 批次 4 / 核查报告 §9.6：
 * - `S1-2` 包口令自动生成（复用 `PasswordInput` 生成按钮 + `generatePassword()` + 复制），
 *   **不加二次确认**；同屏给「遗忘无找回」提示。
 * - `S1-3` 清单改自适应网格 + 「全局 / 仓库」分组折叠 + 固定工具条 + `max-height`
 *   内滚动 + 列宽/高度 `localStorage` 偏好（折叠态不持久化）。
 * - `S1-5` 消费 `S1-4` 的 owner 级依赖图：本地求闭包**只用于显示**「将自动加入」，
 *   自动加入项不可取消；导出 payload 仍只传用户显式勾选（判据 17）。
 *
 * 顺序纪律：先看明文清单摘要（不需口令）→ 再输口令预检（PanelPlan）→ 才看得到
 * 单元名与影响面。倒计时按服务端 ttl_seconds 起算，**不比客户端绝对时间**。
 */
import { useQuery } from '@tanstack/vue-query'
import { NAlert, NButton, NCard, NCheckbox, NInput, NProgress, NSpace, NTag, NText, useMessage } from 'naive-ui'
import { computed, onMounted, onScopeDispose, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'

import { getConfig } from '@/api/config'
import { saveConfigPatch } from '@/api/settings'
import {
  SITE_V3_PACK_FORMAT,
  SITE_V3_PACK_VERSION,
  backupSitePack,
  clearSitePack,
  downloadSiteBackupUrl,
  getLastBackup,
  uploadSitePack,
} from '@/api/siteRestore'
import {
  closureFromEdges,
  loadExportUnits,
  loadUnitGraph,
  selectedUnitsToPayload,
  type SiteExportUnit,
  type SiteUnitGraph,
} from '@/api/siteUnits'
import type { SitePackUploadReport } from '@/api/types'
import { isAppError } from '@/api/http'
import { useConfigPatch } from '@/composables/useConfigPatch'
import PasswordInput from '@/components/PasswordInput.vue'
import { copyWithNotify } from '@/utils/clipboard'
import { formatBytes } from '@/utils/format'
import { generatePassword } from '@/utils/password'
import { estimatePasswordStrength } from '@/utils/passwordStrength'
import { computeManifestShort, parsePackSummary, type SitePackSummary } from '@/utils/sitePackSummary'

const props = defineProps<{ staged: SitePackUploadReport | null }>()
const emit = defineEmits<{
  (e: 'staged', value: SitePackUploadReport): void
  (e: 'cleared'): void
}>()

const { t } = useI18n()
const message = useMessage()

const password = ref('')
/** 打磨 #1：二次确认口令（owner 2026-11-12 06:30 定「确认口令要」）。 */
const confirmPassword = ref('')
const exporting = ref(false)
const uploading = ref(false)
const clearing = ref(false)
const picked = ref<{ name: string; size: number; pack: Record<string, unknown> } | null>(null)
/** 备份成功回执：服务端生成的文件名（含 12 位指纹）+ 指纹；驱动「下载」按钮。 */
const exported = ref<{ name: string; short: string } | null>(null)

// ---------------------------------------------------------- 备份保存路径（config 键 site.backup_output_dir）
const BACKUP_OUTPUT_DIR_KEY = 'site.backup_output_dir'
const configQuery = useQuery({ queryKey: ['config', 'settings-page'], queryFn: getConfig })
const backupOutputDir = ref('')
/** DB 键覆盖 settings 默认目录；本 panel 的保存链复用全站 useConfigPatch。 */
const configPatch = useConfigPatch({
  submit: saveConfigPatch,
  successMessage: () => t('settings.siteRestore.backupDirSaved'),
  notify: (text) => message.success(text),
  refetch: () => configQuery.refetch(),
})
const backupOutputDirItem = computed(
  () => configQuery.data.value?.items?.find((item) => item.key === BACKUP_OUTPUT_DIR_KEY) ?? null,
)
const backupOutputDirEnvLocked = computed(() => backupOutputDirItem.value?.source === 'env')
// 设置页分区是 v-if 挂载，且 configQuery 与其他分区共享 ['config', 'settings-page']：
// 切到本分区 / 重新登录时数据可能已在缓存里，watch 不 immediate 就不会回填 → 只剩灰色占位。
// 回填只认 backupOutputDirItem（键查找唯一出口），与 SectionTimezone 的时区回填同口径。
watch(
  backupOutputDirItem,
  (item) => {
    backupOutputDir.value = item?.value ?? ''
  },
  { immediate: true },
)
const backupOutputDirDirty = computed(
  () => backupOutputDir.value !== (backupOutputDirItem.value?.value ?? ''),
)
async function onSaveBackupDir(): Promise<void> {
  if (!backupOutputDirDirty.value || backupOutputDirEnvLocked.value) return
  await configPatch.save({ [BACKUP_OUTPUT_DIR_KEY]: backupOutputDir.value })
}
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
const graph = ref<SiteUnitGraph | null>(null)
const search = ref('')
const collapsed = ref<Record<string, boolean>>({ global: false, repos: false })

// 布局为定版设计（owner 2026-11-12 演示稿）：列宽与列表高度由样式固定，
// **不给用户调节、也不落 localStorage** —— 避免同一页面因本地偏好长成两种样子。
const UNIT_COL_MIN = 190

const enabledCount = computed(() => units.value.filter((u) => !u.disabled).length)
const selectedCount = computed(() => selected.value.size)
/** 打磨 #1：强度分级（口径见 utils/passwordStrength 头注释，业务门槛仍是 ≥10 位）。 */
const strength = computed(() => estimatePasswordStrength(password.value))
const strengthText = computed(() => {
  if (!password.value) return ''
  if (strength.value.score === 0) return t('settings.siteRestore.passwordStrength.tooShort')
  if (strength.value.score <= 2) return t('settings.siteRestore.passwordStrength.weak')
  if (strength.value.score === 3) return t('settings.siteRestore.passwordStrength.medium')
  return t('settings.siteRestore.passwordStrength.strong')
})
const strengthStatus = computed<'error' | 'warning' | 'success' | 'default'>(() => {
  if (strength.value.score === 0) return 'error'
  if (strength.value.score <= 2) return 'warning'
  return 'success'
})
const confirmMismatch = computed(
  () => confirmPassword.value.length > 0 && confirmPassword.value !== password.value,
)
const canExport = computed(
  () =>
    password.value.length >= 10 &&
    confirmPassword.value === password.value &&
    selectedCount.value > 0 &&
    !exporting.value,
)
const shortLabel = computed(() => {
  if (manifestShort.value) return manifestShort.value
  if (props.staged?.sha256) {
    return t('settings.siteRestore.summaryShortFallback', { short: props.staged.sha256.slice(0, 12) })
  }
  return '—'
})

/** owner 级依赖闭包：只用于 UI 预览，绝不写回 payload。 */
const knownOwners = computed(() => new Set(units.value.map((u) => u.id)))
const autoAdded = computed<Map<string, string>>(() => {
  if (!graph.value) return new Map()
  const disabled = new Set(units.value.filter((u) => u.disabled).map((u) => u.id))
  const result = closureFromEdges(selected.value, graph.value.edges, knownOwners.value)
  for (const id of disabled) result.delete(id)
  return result
})
/** 批次 10 / R-028-14：找出「是谁把这个必需依赖带进来的」，供「请一并取消 X」引导。 */
function requiredBy(unitId: string): string {
  if (!graph.value) return ''
  for (const edge of graph.value.edges) {
    if (edge.to !== unitId || !selected.value.has(edge.from)) continue
    const from = units.value.find((u) => u.id === edge.from)
    if (from) return unitLabel(from)
  }
  return ''
}
/** 用户试图取消的自动加入项：只在真的点了之后才给引导，不常驻刷屏。 */
const attemptedDependency = ref('')
const dependencyGuidance = computed(() => {
  const id = attemptedDependency.value
  if (!id || !autoAdded.value.has(id)) return ''
  const target = units.value.find((u) => u.id === id)
  const from = requiredBy(id)
  if (!target || !from) return ''
  return t('settings.siteRestore.unitsDependencyGuidance', { name: unitLabel(target), from })
})

/** 被他人镜像引用但用户没勾的仓库 → 非阻断提示（搬单仓仍是合法场景）。 */
const advisoryText = computed(() => {
  if (!graph.value) return ''
  const byId = new Map(units.value.map((u) => [u.id, u]))
  for (const edge of graph.value.edges) {
    if (selected.value.has(edge.to) || selected.value.has(edge.from)) continue
    const from = byId.get(edge.from)
    const to = byId.get(edge.to)
    if (from && to && edge.reason_code === 'G3:mirror') {
      return t('settings.siteRestore.unitsMirrorAdvisory', {
        name: unitLabel(to), from: unitLabel(from),
      })
    }
  }
  const first = graph.value.advisories[0]
  return first ? `${first.detail} ${first.hint}` : ''
})
/**
 * S1-6：状态位的 title（完整文案）——状态位本身固定宽高 + 单行 ellipsis，
 * 勾选前后只换文本、不增删节点，下方内容不位移。
 */
const statusText = computed(() => {
  if (unitsError.value) return t('settings.siteRestore.unitsLoadFailed')
  if (advisoryText.value) return advisoryText.value
  if (selectedCount.value === 0) return t('settings.siteRestore.unitsNoneSelected')
  return ''
})
function visible(groupUnits: SiteExportUnit[]): SiteExportUnit[] {
  const needle = search.value.trim().toLowerCase()
  if (!needle) return groupUnits
  return groupUnits.filter((u) => unitLabel(u).toLowerCase().includes(needle))
}
const groups = computed(() => [
  {
    key: 'global',
    label: t('settings.siteRestore.unitsGroupGlobal'),
    total: units.value.filter((u) => u.kind !== 'repo').length,
    all: units.value.filter((u) => u.kind !== 'repo'),
    shown: visible(units.value.filter((u) => u.kind !== 'repo')),
  },
  {
    key: 'repos',
    label: t('settings.siteRestore.unitsGroupRepos'),
    total: units.value.filter((u) => u.kind === 'repo').length,
    all: units.value.filter((u) => u.kind === 'repo'),
    shown: visible(units.value.filter((u) => u.kind === 'repo')),
  },
])

/** 可勾选的单元（置灰项与「因依赖自动加入」项都不归用户决定）。 */
function pickable(all: SiteExportUnit[]): SiteExportUnit[] {
  return all.filter((u) => !u.disabled && !autoAdded.value.has(u.id))
}
function groupState(all: SiteExportUnit[]): 'all' | 'partial' | 'none' {
  const list = pickable(all)
  if (list.length === 0) return 'none'
  const checked = list.filter((u) => selected.value.has(u.id)).length
  return checked === list.length ? 'all' : checked > 0 ? 'partial' : 'none'
}
/** 分母只算可勾选项：16 个仓库里有 1 个没配密码文件 → 显示 `0/15 已选`（定版口径）。 */
function groupCount(all: SiteExportUnit[]): string {
  return t('settings.siteRestore.unitsGroupSelected', {
    n: all.filter((u) => selected.value.has(u.id) || autoAdded.value.has(u.id)).length,
    m: pickable(all).length,
  })
}
function toggleGroup(all: SiteExportUnit[], checked: unknown): void {
  const next = new Set(selected.value)
  for (const unit of pickable(all)) {
    if (checked) next.add(unit.id)
    else next.delete(unit.id)
  }
  selected.value = next
}
function toggleCollapse(key: string): void {
  collapsed.value = { ...collapsed.value, [key]: !collapsed.value[key] }
}
const allCollapsed = computed(() => groups.value.every((g) => collapsed.value[g.key]))
function toggleAllFolds(): void {
  const next = !allCollapsed.value
  collapsed.value = { global: next, repos: next }
}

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
async function loadGraph(): Promise<void> {
  try {
    graph.value = await loadUnitGraph()
  } catch {
    // 依赖图只是增强：拿不到时不显示「自动加入」，单元勾选与导出照常可用。
    graph.value = null
  }
}
onMounted(() => {
  void loadUnits()
  void loadGraph()
  // 回执已持久化到服务端（receipt.json），刷新后恢复「下载」按钮（Q2-B）。
  void getLastBackup()
    .then((receipt) => {
      if (receipt) exported.value = { name: receipt.backup_filename, short: receipt.manifest_short }
    })
    .catch(() => {
      // 拉取失败不影响主流程：用户仍可重新备份得到新回执。
    })
})

function toggleUnit(unit: SiteExportUnit, checked: unknown): void {
  if (unit.disabled) return
  if (autoAdded.value.has(unit.id)) {
    // 自动加入项本身是 disabled，正常点不到；保留该分支防程序化触发（键盘/脚本）。
    attemptedDependency.value = unit.id
    return
  }
  const next = new Set(selected.value)
  if (checked) next.add(unit.id)
  else next.delete(unit.id)
  selected.value = next
  // 真机路径：用户点「取消」时闭包会立刻把它带回来（勾选态不变、行变置灰）。
  // 此刻必须解释「为什么没取消」，否则就是静默忽略 —— 这正是 R-028-14 要的引导。
  attemptedDependency.value = !checked && autoAdded.value.has(unit.id) ? unit.id : ''
}
function selectAll(): void {
  attemptedDependency.value = ''
  selected.value = new Set(units.value.filter((u) => !u.disabled).map((u) => u.id))
}
function clearSelection(): void {
  attemptedDependency.value = ''
  selected.value = new Set()
}

function unitLabel(unit: SiteExportUnit): string {
  if (unit.kind === 'global') return t('settings.siteRestore.unitsGlobal')
  if (unit.kind === 'admin') return t('settings.siteRestore.unitsAdmin')
  // 仓库行只显示仓库名：分组标题已写明「仓库 · N」，再加前缀会挤掉名字（定版演示稿口径）。
  return unit.name
}
/** 行级 tooltip：置灰给不可选原因，自动加入给依赖理由（与可见文案同源）。 */
function unitTitle(unit: SiteExportUnit): string | undefined {
  if (unit.disabled) return t('settings.siteRestore.unitsPassfileMissing')
  if (autoAdded.value.has(unit.id)) {
    const from = requiredBy(unit.id)
    return from
      ? t('settings.siteRestore.unitsDependencyGuidance', { name: unitLabel(unit), from })
      : t('settings.siteRestore.unitsAutoLocked', { reason: autoAdded.value.get(unit.id) ?? '' })
  }
  return undefined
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

/** S1-2：全站唯一生成器（32 位 CSPRNG）；口令遗忘无找回，同屏给保存提示。 */
function onGenerate(): void {
  password.value = generatePassword()
}
async function onCopyPassword(): Promise<void> {
  if (!password.value) return
  await copyWithNotify(
    password.value,
    message,
    t('common.copied'),
    t('common.copyFailed'),
  )
}

/** 备份：后端生成 v3 包并写到服务端目录（只留最新一份），前端只拿回执。
 * 口令不进 URL / 日志 / 存储；文件名与指纹由服务端派生，回执里回显供核对。
 * 下载是独立按钮，走专用鉴权端点，不在生成时即时下载。 */
async function onExport(): Promise<void> {
  if (!canExport.value) return
  exporting.value = true
  errorText.value = ''
  try {
    const receipt = await backupSitePack({
      password: password.value,
      units: selectedUnitsToPayload(units.value, selected.value),
      include_rclone: true,
    })
    exported.value = { name: receipt.backup_filename, short: receipt.manifest_short }
    message.success(t('settings.siteRestore.exportOk'))
  } catch (err) {
    showError(err)
  } finally {
    exporting.value = false
  }
}

/** 下载链接：指向服务端最新那份备份包；cookie 鉴权随行，文件名经 encodeURIComponent。 */
const downloadHref = computed(() =>
  exported.value ? downloadSiteBackupUrl(exported.value.name) : undefined,
)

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
    picked.value = { name: file.name, size: file.size, pack }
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
    <!-- ① 单元清单（定版布局：卡片 = 标题+工具条 / 分组折叠 / 依赖脚注；S1-5 依赖预览）
         卡片外壳复用 n-card（S-4：形态层不新造卡片容器），标题与工具条走 #header 插槽 -->
    <n-card size="small" class="site-restore__units-card" data-testid="units-card">
      <template #header>
        <div class="site-restore__units-head">
          <span class="site-restore__units-title" data-testid="units-title">
            {{ t('settings.siteRestore.unitsTitle') }}
          </span>
          <!-- 常驻状态位（S1-6）：依赖提示 / 自动加入计数 / 未选提示 / 加载失败
               全部收在这一格，紧跟标题文案之后（不是固定在最右侧）。固定行高 + 常驻渲染
               → 勾选时这一排不增删节点、不改高度，下方内容不会上下跳。 -->
          <span class="site-restore__status" data-testid="units-status" :title="statusText">
            <n-tag v-if="autoAdded.size" type="info" size="tiny" data-testid="units-auto-count">
              {{ t('settings.siteRestore.unitsAutoIncludedHint', { n: autoAdded.size }) }}
            </n-tag>
            <n-text
              v-if="unitsError"
              type="error"
              class="site-restore__status-text"
              data-testid="units-error"
            >
              {{ t('settings.siteRestore.unitsLoadFailed') }}
            </n-text>
            <n-text
              v-else-if="advisoryText"
              type="info"
              class="site-restore__status-text"
              data-testid="units-advisory"
            >
              {{ advisoryText }}
            </n-text>
            <n-text
              v-else-if="selectedCount === 0"
              type="warning"
              class="site-restore__status-text site-restore__none"
              data-testid="units-none"
            >
              {{ t('settings.siteRestore.unitsNoneSelected') }}
            </n-text>
          </span>
          <div class="site-restore__tools">
            <n-input
              v-model:value="search"
              size="tiny"
              clearable
              class="site-restore__search"
              :placeholder="t('settings.siteRestore.unitsSearch')"
              data-testid="units-search"
            />
            <n-button size="tiny" tertiary :disabled="units.length === 0" data-testid="units-all" @click="selectAll">
              {{ t('settings.siteRestore.allUnits') }}
            </n-button>
            <n-button size="tiny" tertiary data-testid="units-clear" @click="clearSelection">
              {{ t('settings.siteRestore.unitsClear') }}
            </n-button>
            <n-button size="tiny" tertiary data-testid="units-fold-all" @click="toggleAllFolds">
              {{ allCollapsed ? t('settings.siteRestore.unitsExpandAll') : t('settings.siteRestore.unitsCollapseAll') }}
            </n-button>
            <n-text depth="3" data-testid="units-selected">
              {{ t('settings.siteRestore.unitsSelectedCount', { n: selectedCount, m: enabledCount }) }}
            </n-text>
          </div>
        </div>
      </template>

      <n-text v-if="unitsLoading" depth="3" data-testid="units-loading">…</n-text>

      <div class="site-restore__unit-list" data-testid="unit-list">
        <div v-for="group in groups" :key="group.key" class="site-restore__group">
          <!-- 组头整行可点即折叠；点勾选框只切该组勾选（stop 阻止冒泡） -->
          <div
            class="site-restore__group-head"
            :data-testid="`group-${group.key}`"
            role="presentation"
            @click="toggleCollapse(group.key)"
          >
            <span class="site-restore__fold">{{ collapsed[group.key] ? '▸' : '▾' }}</span>
            <span class="site-restore__group-check" @click.stop>
              <n-checkbox
                :checked="groupState(group.all) === 'all'"
                :indeterminate="groupState(group.all) === 'partial'"
                :disabled="group.all.every((u) => u.disabled)"
                :data-testid="`group-toggle-${group.key}`"
                @update:checked="v => toggleGroup(group.all, v)"
              />
            </span>
            <span class="site-restore__group-name" :data-testid="`group-name-${group.key}`">
              {{ group.label }}<template v-if="group.key === 'repos'"> · {{ group.total }}</template>
            </span>
            <n-text depth="3" class="site-restore__group-count" :data-testid="`group-count-${group.key}`">
              {{ groupCount(group.all) }}
            </n-text>
            <span class="site-restore__fold-text" :data-testid="`group-fold-${group.key}`">
              {{ collapsed[group.key] ? t('settings.siteRestore.unitsExpandOne') : t('settings.siteRestore.unitsCollapseOne') }}
            </span>
          </div>
          <div
            v-if="!collapsed[group.key]"
            class="site-restore__grid"
            :style="{ gridTemplateColumns: `repeat(auto-fill, minmax(${UNIT_COL_MIN}px, 1fr))` }"
          >
            <div
              v-for="unit in group.shown"
              :key="unit.id"
              class="site-restore__unit"
              :class="{
                'site-restore__unit--disabled': unit.disabled,
                'site-restore__unit--auto': autoAdded.has(unit.id),
              }"
              data-testid="export-unit"
              :title="unitTitle(unit)"
            >
              <n-checkbox
                :checked="selected.has(unit.id) || autoAdded.has(unit.id)"
                :disabled="unit.disabled || autoAdded.has(unit.id)"
                @update:checked="v => toggleUnit(unit, v)"
              >
                <span class="site-restore__unit-name">{{ unitLabel(unit) }}</span>
                <span v-if="unitCounts(unit)" class="site-restore__unit-meta">{{ unitCounts(unit) }}</span>
              </n-checkbox>
              <!-- S1-6：脚注槽常驻（固定行高），置灰 / 自动加入只换内容、不增删行，
                   勾选前后单元卡片高度一致。 -->
              <span class="site-restore__unit-reason-slot">
                <span v-if="unit.disabled" class="site-restore__unit-reason" data-testid="unit-disabled">
                  {{ t('settings.siteRestore.unitsPassfileMissing') }}
                </span>
                <span
                  v-else-if="autoAdded.has(unit.id)"
                  class="site-restore__unit-reason"
                  data-testid="unit-auto-included"
                >
                  {{ t('settings.siteRestore.unitsAutoIncludedHint', { n: 1 }) }}
                </span>
              </span>
            </div>
          </div>
          <n-text v-if="!collapsed[group.key] && group.shown.length === 0" depth="3" class="site-restore__empty">
            {{ t('settings.siteRestore.unitsEmpty') }}
          </n-text>
        </div>
      </div>

      <!-- 依赖说明常驻脚注：不随分组折叠消失，也不随列表滚动。
           批次 10 / R-028-14：用户点了必需依赖 → 同一节点换内容给「请一并取消 X」引导
           （不新增/移除节点，避免下方内容被顶走）。 -->
      <div
        class="site-restore__units-foot"
        :class="{ 'site-restore__units-foot--warn': !!dependencyGuidance }"
        data-testid="dependency-hint"
      >
        <span v-if="dependencyGuidance" data-testid="dependency-guidance">
          {{ dependencyGuidance }}
        </span>
        <template v-else>{{ t('settings.siteRestore.unitsDependencyHint') }}</template>
      </div>
    </n-card>

    <!-- ② 包口令（S1-2 生成 + 复制 + 保存提示，不加二次确认） -->
    <div class="site-restore__divider" />
    <n-text depth="2" class="site-restore__heading">{{ t('settings.siteRestore.exportTitle') }}</n-text>
    <n-text depth="3">{{ t('settings.siteRestore.exportDesc') }}</n-text>

    <n-space align="center" class="site-restore__row">
      <PasswordInput
        v-model="password"
        :placeholder="t('settings.siteRestore.exportPassword')"
        :generate-label="t('common.generatePassword')"
        width="280px"
        data-testid="pack-password"
        @generate="onGenerate"
      />
      <n-button type="primary" :loading="exporting" :disabled="!canExport" data-testid="backup-btn" @click="onExport">
        {{ t('settings.siteRestore.exportBtn') }}
      </n-button>
      <n-button size="small" tertiary :disabled="!password" data-testid="password-copy" @click="onCopyPassword">
        {{ t('common.copy') }}
      </n-button>
      <!-- 备份保存路径：紧挨「复制」按钮右侧（DB 键 site.backup_output_dir，留空回落服务端默认目录）。 -->
      <n-text depth="3">{{ t('settings.siteRestore.backupDirLabel') }}</n-text>
      <n-input
        v-model:value="backupOutputDir"
        size="small"
        :placeholder="t('settings.siteRestore.backupDirPlaceholder')"
        :disabled="backupOutputDirEnvLocked"
        data-testid="backup-dir-input"
      />
      <n-button
        size="small"
        :disabled="!backupOutputDirDirty || backupOutputDirEnvLocked"
        :loading="configPatch.saving.value"
        data-testid="backup-dir-save"
        @click="onSaveBackupDir"
      >
        {{ t('settings.siteRestore.backupDirSave') }}
      </n-button>
    </n-space>
    <n-text depth="3" class="site-restore__hint">{{ t('settings.siteRestore.backupDirHint') }}</n-text>

    <!-- 打磨 #1：强度条（客观特征分级，不承诺「安全」）+ 二次确认 -->
    <div v-if="password" class="site-restore__strength" data-testid="password-strength">
      <n-progress
        type="line"
        :percentage="Math.min(100, strength.score * 25)"
        :height="6"
        :show-indicator="false"
        :status="strengthStatus"
      />
      <n-text :type="strengthStatus === 'default' ? undefined : strengthStatus" class="site-restore__strength-text">
        {{ strengthText }}
      </n-text>
    </div>
    <n-space align="center" class="site-restore__row">
      <PasswordInput
        v-model="confirmPassword"
        :placeholder="t('settings.siteRestore.exportPasswordConfirm')"
        width="280px"
        data-testid="pack-password-confirm"
      />
      <n-text v-if="confirmMismatch" type="error" data-testid="password-mismatch">
        {{ t('settings.siteRestore.exportPasswordMismatch') }}
      </n-text>
      <!-- 下载按钮挪到「备份」按钮下方、与「再输一次包口令」同一排（打磨 #2 回执回显）。 -->
      <n-button
        v-if="exported"
        tag="a"
        :href="downloadHref"
        download
        data-testid="download-btn"
      >
        {{ t('settings.siteRestore.downloadBtn') }}
      </n-button>
    </n-space>
    <n-text depth="3" class="site-restore__hint-text" data-testid="password-save-hint">
      {{ t('settings.siteRestore.exportPasswordSaveHint') }}
    </n-text>
    <!-- 打磨 #2：导出成功回执（文件名带指纹） -->
    <n-text v-if="exported" depth="3" class="site-restore__hint-text" data-testid="export-receipt">
      {{ t('settings.siteRestore.exportReceipt', { name: exported.name, short: exported.short }) }}
    </n-text>

    <div class="site-restore__divider" />

    <!-- ③ 上传暂存（打磨 #3：文件名/大小 + 上传中指示 + 暂存相关提示全在本区） -->
    <n-text depth="2" class="site-restore__heading">{{ t('settings.siteRestore.uploadTitle') }}</n-text>
    <n-text depth="3">{{ t('settings.siteRestore.uploadDesc') }}</n-text>

    <div class="site-restore__upload" data-testid="upload-area">
      <n-space align="center" class="site-restore__row">
        <input ref="fileInput" type="file" accept=".json,application/json" data-testid="pack-file" @change="onFile" />
        <n-button :loading="uploading" :disabled="!picked" @click="onUpload">
          {{ t('settings.siteRestore.uploadBtn') }}
        </n-button>
      </n-space>
      <n-text v-if="picked" depth="3" class="site-restore__picked" data-testid="picked-file">
        {{ t('settings.siteRestore.uploadPicked', { name: picked.name, size: formatBytes(picked.size) }) }}
      </n-text>
      <!-- 真进度拿不到（fetch 无上传进度事件）：只给「上传中」不确定态，不伪造百分比 -->
      <n-progress
        v-if="uploading"
        type="line"
        :percentage="100"
        :height="6"
        :show-indicator="false"
        processing
        data-testid="upload-progress"
      />

      <!-- 暂存态 5 句（TTL / 即将过期 / 已过期 / 清除 / 需重传）全部留在上传区内，
           不再散落到包摘要下方——用户改的是「这里的暂存」，提示就该在同一个块里 -->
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
    </div>

    <!-- 包摘要 6 项：明文清单，选完文件即可看，不需要包口令（§12.6 #6；批次 10 去签名行） -->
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
        <div data-testid="pack-auto-included">
          <span>{{ t('settings.siteRestore.unitsAutoIncludedLabel') }}</span>
          <span>{{ autoAdded.size }}</span>
        </div>
      </div>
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
.site-restore__hint-text {
  display: block;
  margin-top: 8px;
}
/* 打磨 #1/#3：强度条与上传区（提示归位后同一块内竖排，间距统一 8px） */
.site-restore__strength {
  display: flex;
  align-items: center;
  gap: 8px;
  max-width: 420px;
  margin-top: 6px;
}
.site-restore__strength-text {
  font-size: 12px;
  white-space: nowrap;
}
.site-restore__upload {
  margin-top: 4px;
}
.site-restore__picked {
  display: block;
  font-size: 12px;
  margin-top: 4px;
  word-break: break-all;
}
/* 定版卡片：外壳是 n-card，这里只管间距与头部队列（不再自造边框/圆角/内边距） */
.site-restore__units-card {
  margin: 8px 0 16px;
}
.site-restore__units-card :deep(.n-card-header) {
  padding-bottom: 8px;
}
.site-restore__units-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  width: 100%;
}
.site-restore__units-title {
  font-weight: 600;
}
.site-restore__tools {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  margin-left: auto;
}
.site-restore__search {
  width: 160px;
}
/* S1-6 状态位：紧跟标题文案（不是固定在最右侧），常驻渲染 + 固定行高。
   依赖提示 / 自动加入计数 / 未选提示 / 加载失败都在这一格内切换，
   文本超长就地 ellipsis，勾选时下方内容零位移。 */
.site-restore__status {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex: 1 1 auto;
  min-width: 0;
  height: 22px;
  min-height: 22px;
  overflow: hidden;
  white-space: nowrap;
}
.site-restore__status-text {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 12px;
}
/* 定版上限：仓库多时只在列表内滚动（不做成用户可调项，也不持久化） */
.site-restore__unit-list {
  max-height: 280px;
  overflow-y: auto;
  /* 滚动条出现/消失不再改变内容宽度（避免勾选触发横向抖动与行高回排） */
  scrollbar-gutter: stable;
}
.site-restore__group + .site-restore__group {
  border-top: 1px solid var(--n-border-color, rgba(128, 128, 128, 0.16));
}
.site-restore__group-head {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 7px 0 6px;
  position: sticky;
  top: 0;
  background: var(--n-color, #fff);
  border-bottom: 1px solid var(--n-border-color, rgba(128, 128, 128, 0.16));
  cursor: pointer;
  user-select: none;
  z-index: 3;
}
.site-restore__group-name {
  font-weight: 600;
}
.site-restore__group-check {
  display: inline-flex;
  align-items: center;
}
.site-restore__group-count {
  font-size: 12px;
}
.site-restore__fold {
  font-size: 11px;
  line-height: 1;
  color: inherit;
  opacity: 0.7;
}
.site-restore__fold-text {
  margin-left: auto;
  font-size: 11px;
  color: inherit;
  opacity: 0.55;
}
.site-restore__grid {
  display: grid;
  gap: 1px 14px;
  padding: 6px 0 12px;
}
.site-restore__unit {
  display: flex;
  flex-direction: column;
  gap: 1px;
  min-width: 0;
  padding: 4px 3px;
  border-radius: 4px;
  font-size: 13px;
}
.site-restore__unit :deep(.n-checkbox) {
  width: 100%;
  align-items: center;
}
.site-restore__unit :deep(.n-checkbox__label) {
  display: flex;
  align-items: center;
  gap: 7px;
  width: 100%;
  min-width: 0;
  padding-left: 7px;
}
.site-restore__unit--disabled {
  opacity: 0.42;
}
.site-restore__unit--auto {
  opacity: 0.9;
}
.site-restore__unit--auto .site-restore__unit-name {
  font-style: italic;
}
.site-restore__unit-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.site-restore__unit-meta {
  flex: none;
  margin-left: auto;
  font-size: 11px;
  opacity: 0.6;
  white-space: nowrap;
}
.site-restore__unit-reason-slot {
  display: block;
  min-height: 16px;
  line-height: 16px;
}
.site-restore__unit-reason {
  padding-left: 24px;
  font-size: 11px;
  opacity: 0.6;
}
.site-restore__units-foot {
  margin-top: 8px;
  padding-top: 8px;
  border-top: 1px solid var(--n-border-color, rgba(128, 128, 128, 0.16));
  font-size: 12px;
  opacity: 0.6;
}
/* 依赖引导态：同节点换文案，只提亮不位移 */
.site-restore__units-foot--warn {
  opacity: 1;
  color: var(--n-warning-color, #f0a020);
}
.site-restore__empty {
  display: block;
  padding: 8px;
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
