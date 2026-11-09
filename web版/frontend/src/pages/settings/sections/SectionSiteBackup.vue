<script setup lang="ts">
/**
 * 设置 · 全站备份与恢复分区（方案 v1.5 §3.2 / §4.2 / §5.5；W5 前端）。
 *
 * 2026-11-08 阶段 ② 起它是配置恢复的**唯一入口**（原「配置迁移」卡已删除）：本卡是
 * **整机替换**（replace）语义，导出 = 配置 + 仓库密码文件
 * +（可选）rclone 配置与 conf 口令的整体加密包；导入 = 单事务清空重建 + 文件回滚点。
 *
 * 三段式（§4.1：预检 → 导入 → 报告）：
 *   ① 导出：口令（≥10 位，可一键生成）+ rclone 勾选 → 本地 Blob 落盘；
 *   ② 预检（E70，**零业务写入**）：先看包摘要与目标现状，阻碍项非空则禁用导入；
 *   ③ 导入（E71）：ConfirmGate 关键词门 → 执行中/结果留在弹窗 → 报告 + 重新登录。
 *
 * 门禁落在两处（与 backend 同源，非前端自造）：服务端 `acknowledge` 必须逐字等于包外层
 * `created_at`（§4.2），前端 ConfirmGate 只是人工确认的第一道；两者都不可省。
 *
 * S3：口令只在组件内存与请求体里往返——不落 localStorage、不进 URL、不进日志。
 */

import {
  NAlert,
  NButton,
  NCard,
  NCheckbox,
  NDescriptions,
  NDescriptionsItem,
  NIcon,
  NModal,
  NSpace,
  NText,
  useMessage,
} from 'naive-ui'
import { computed, onUnmounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRouter } from 'vue-router'
import { isAppError } from '@/api/http'
import {
  LEGACY_CONFIG_PACK_FORMAT,
  SITE_PACK_FORMAT,
  exportSiteBackup,
  importSiteBackup,
  inspectSiteBackup,
} from '@/api/siteBackup'
import type { SiteBackupPack, SiteImportReport, SiteInspectReport, SiteInspectRequest, SiteSection } from '@/api/types'
import ConfirmGate from '@/components/ConfirmGate.vue'
import PasswordInput from '@/components/PasswordInput.vue'
import SecretReveal from '@/components/SecretReveal.vue'
import { IconDownload, IconSearch, IconUpload } from '@/components/icons/icons'
import { useUiStore } from '@/stores/ui'
import { generatePassword } from '@/utils/password'

const { t } = useI18n()
const message = useMessage()
const router = useRouter()
const ui = useUiStore()

/** 口令下限与后端 `SiteExportRequest.password`（min_length=10）同口径，前端先拦一道避免 422。 */
const PASSWORD_MIN = 10

// ---------------------------------------------------------------- 导出（3 组开关，A 级 Q18 / Q10″）
const exportPassword = ref('')
const exporting = ref(false)
/** ① 数据四件套：repos + tasks + config + passfiles 整组同开同关（外键 + 密钥源硬绑定）。 */
const includeDataBundle = ref(true)
/** ② rclone 组：沿用 D1 的 include_rclone_conf 作段开关（Q19 整组不拆，conf/pass/forms 一起带）。 */
const includeRcloneConf = ref(true)
/** ③ 管理员账号：admin 段未勾时目标机 admin_account 整行不动（Q15）。 */
const includeAdmin = ref(true)

/** 3 组开关 → 导出请求 sections；顺序按后端 SITE_SECTIONS，默认全选 = 完整包（Q8）。
 *  四件套收成一个开关，天然联动（Q10″），后端 _validate_sections 仍有 422 兜底。 */
const exportSections = computed<SiteSection[]>(() => {
  const out: SiteSection[] = []
  if (includeDataBundle.value) {
    out.push('repos', 'tasks', 'config', 'passfiles')
  }
  if (includeRcloneConf.value) {
    out.push('rclone')
  }
  if (includeAdmin.value) {
    out.push('admin')
  }
  return out
})

/** 一次性明文弹窗（生成后只显示这一次；全站统一呈现走 SecretReveal）。 */
const generatedPassword = ref<string | null>(null)

function onGeneratePassword(): void {
  generatedPassword.value = generatePassword()
}

function confirmGeneratedPassword(): void {
  exportPassword.value = generatedPassword.value ?? ''
  generatedPassword.value = null
}

/** 弹窗关闭（遮罩 / ESC / 右上角）：丢弃未确认的一次性口令，不写入输入框。 */
function onSecretShow(value: boolean): void {
  if (!value) {
    generatedPassword.value = null
  }
}

// 全不勾 = 空包，后端 _validate_sections 会 422；前端先拦一道（与口令下限同风格）。
const exportDisabled = computed(
  () => exporting.value || exportPassword.value.length < PASSWORD_MIN || exportSections.value.length === 0,
)

/** 导出：拿包对象 → 本地 Blob 下载（文件名日期取包外层 created_at，与服务端一致）。 */
async function onExport(): Promise<void> {
  if (exportDisabled.value) {
    return
  }
  exporting.value = true
  try {
    const pack = await exportSiteBackup({
      password: exportPassword.value,
      include_rclone_conf: includeRcloneConf.value,
      sections: exportSections.value,
    })
    const blob = new Blob([JSON.stringify(pack, null, 1)], { type: 'application/json' })
    const url = URL.createObjectURL(blob)
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = `restic-web-site-${String(pack.created_at ?? '').slice(0, 10)}.json`
    anchor.click()
    URL.revokeObjectURL(url)
    message.success(t('settings.siteBackup.exportOk'))
    exportPassword.value = ''
  } catch {
    // PASSWORD_TOO_SHORT / SITE_PASSFILE_INCOMPLETE 等由 http 层全局提示（含具体原因）
  } finally {
    exporting.value = false
  }
}

// ---------------------------------------------------------------- 预检
const fileInput = ref<HTMLInputElement | null>(null)
const pickedPack = ref<SiteBackupPack | null>(null)
const pickedName = ref('')

/** Q7 / Q26：包外层段标签（AAD 已认证）只是**展示 + 决定导入 mode**，不另造第二份真源。
 *  v1 包（无 partial/sections）按服务端 parse 规则一律拒绝，这里回落「全量」仅为不崩 UI。 */
const packIsPartial = computed(() => pickedPack.value?.partial === true)
const packSections = computed<SiteSection[]>(() =>
  pickedPack.value?.sections ?? ['repos', 'tasks', 'config', 'passfiles', 'rclone', 'admin'],
)
/** 段清单文案：只读展示分组，不回显任何具体条目 / key 名（Q22 / S3；B 级 W-B1 再扩两级）。 */
const sectionNames = computed(() =>
  packSections.value.map((key) => t(`settings.siteBackup.sectionNames.${key}`)),
)
const sectionChipsText = computed(() => sectionNames.value.join(t('settings.siteBackup.listSeparator')))
const importPassword = ref('')
const inspecting = ref(false)
const inspectReport = ref<SiteInspectReport | null>(null)
const inspectError = ref('')

/** 预检 / 导入共用的「包 + 口令」请求体（避免两处各自手拼同一对字段）。 */
function packCredentials(pack: SiteBackupPack, password: string): SiteInspectRequest {
  return { pack, password }
}

/** 统一错误文案（AppError 的 message 已含服务端可操作原因，如阻碍项清单）。 */
function errorText(error: unknown): string {
  return isAppError(error) ? error.message : t('errors.UNKNOWN')
}

/** 选文件：读文本 → JSON 解析 → 形态过滤（旧配置迁移包给「已停止支持」的指路文案）。 */
function onPickFile(event: Event): void {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file) {
    return
  }
  void file.text().then((text) => {
    let parsed: SiteBackupPack
    try {
      parsed = JSON.parse(text) as SiteBackupPack
    } catch {
      message.error(t('settings.siteBackup.badFile'))
      return
    }
    const format = String((parsed as { format?: unknown }).format ?? '')
    if (format === LEGACY_CONFIG_PACK_FORMAT) {
      message.error(t('settings.siteBackup.legacyFile'))
      return
    }
    if (format !== SITE_PACK_FORMAT) {
      message.error(t('settings.siteBackup.badFile'))
      return
    }
    pickedPack.value = parsed
    pickedName.value = file.name
    importPassword.value = ''
    inspectReport.value = null
    inspectError.value = ''
  })
}

/** 预检（E70）：只读，不改动任何业务数据；阻碍项与导入侧 422 同源。 */
async function onInspect(): Promise<void> {
  if (!pickedPack.value || importPassword.value.length < 1) {
    return
  }
  inspecting.value = true
  inspectError.value = ''
  try {
    inspectReport.value = await inspectSiteBackup(
      packCredentials(pickedPack.value, importPassword.value),
    )
  } catch (error) {
    inspectReport.value = null
    inspectError.value = errorText(error)
  } finally {
    inspecting.value = false
  }
}

// ---------------------------------------------------------------- 导入（ConfirmGate + 结果阶段）
const gateShow = ref(false)
/** ConfirmGate 的 awaitResult 阶段：running / done / failed；null = 未开始。 */
const phase = ref<'running' | 'done' | 'failed' | null>(null)
const phaseText = ref('')
const report = ref<SiteImportReport | null>(null)

/** 阻碍项为空且已预检才可导入（服务端仍会二次判定，这里只防误点）。 */
const canImport = computed(
  () =>
    !!inspectReport.value &&
    inspectReport.value.blockers.length === 0 &&
    phase.value !== 'running',
)

function startImport(): void {
  if (!canImport.value) {
    return
  }
  phase.value = null
  phaseText.value = ''
  gateShow.value = true
}

/** 门内告警文案（§4.4）。半包用专属文案——「整体替换全部…」对 partial 是错的，
 *  且会盖过 Q7 的 partial 警告，故不复用 replace 描述（Q26 只在展示层加强）。 */
const gateDesc = computed(() => {
  if (packIsPartial.value) {
    return t('settings.siteBackup.gateDescPartial')
  }
  const target = inspectReport.value?.target
  return target
    ? t('settings.siteBackup.gateDescWithJobs', { jobs: target.jobs })
    : t('settings.siteBackup.gateDesc')
})

/** 半包下按钮 / 门标题随 mode 变（Q16）：不能仍叫「整机替换」。 */
const importBtnText = computed(() =>
  t(packIsPartial.value ? 'settings.siteBackup.importBtnPartial' : 'settings.siteBackup.importBtn'),
)
const gateTitleText = computed(() =>
  t(packIsPartial.value ? 'settings.siteBackup.gateTitlePartial' : 'settings.siteBackup.gateTitle'),
)
const gateConfirmText = computed(() =>
  t(packIsPartial.value ? 'settings.siteBackup.gateConfirmPartial' : 'settings.siteBackup.gateConfirm'),
)

/** inspect / ConfirmGate 共用的段清单文案（Q26：段清单，不改动 acknowledge）。 */
const sectionsSummary = computed(() =>
  t('settings.siteBackup.sectionsSummary', { sections: sectionChipsText.value }),
)

/** 关门：遗留 failed 阶段复位（下次打开回到预览步，不残留上次结果）。 */
function onGateShow(value: boolean): void {
  gateShow.value = value
  if (!value && phase.value === 'failed') {
    phase.value = null
    phaseText.value = ''
  }
}

/** 导入（E71）：mode 由**包外层 partial 标签**派生（Q16：全量→replace / 半包→partial，
 *  不一致服务端 422）；acknowledge 逐字传包外层 created_at（§4.2 / Q26，维持不动）。 */
async function doImport(): Promise<void> {
  const pack = pickedPack.value
  if (!pack || phase.value === 'running') {
    return
  }
  phase.value = 'running'
  phaseText.value = t('settings.siteBackup.running')
  try {
    const result = await importSiteBackup({
      ...packCredentials(pack, importPassword.value),
      mode: packIsPartial.value ? 'partial' : 'replace',
      acknowledge: String(pack.created_at ?? ''),
    })
    report.value = result
    phase.value = 'done'
    phaseText.value = t('settings.siteBackup.doneDesc')
    if (result.logged_out) {
      // §4.6：sessions 已被清空。两件事必须成对做——
      // ① 清本地会话态，避免界面仍显示「已登录」；
      // ② 置抑制位：此后任何请求拿到的 401 只清态不跳转。
      //    否则顶栏 15s 轮询的 401 会在几秒内冲掉这份报告（含回滚点目录名，
      //    误导入后唯一的回退依据），把用户甩到 /login。
      // 显式离开由「前往登录」按钮负责（goLogin）。
      ui.setSuppressAuthRedirect(true)
      ui.clearMe()
    }
    pickedPack.value = null
    pickedName.value = ''
    importPassword.value = ''
    inspectReport.value = null
    inspectError.value = ''
  } catch (error) {
    phase.value = 'failed'
    phaseText.value = errorText(error)
  }
}

/** 报告里的计数（服务端 applied 为各段写入行数；缺键回落 0，不显示 undefined）。 */
function appliedCount(key: string): number {
  return report.value?.applied?.[key] ?? 0
}

/** 显式前往登录：先清抑制位再跳转——离开本页后其他场景的 401 必须回到自动跳转。 */
function goLogin(): void {
  ui.setSuppressAuthRedirect(false)
  void router.replace({ name: 'login' })
}

// 兜底复位：用户可能不点「前往登录」而是直接切分区 / 关标签 / 改地址离开。
// 抑制位是**全局**状态，留在 set 状态会让此后所有 401 都不再跳转（其余页面行为被改坏）。
onUnmounted(() => ui.setSuppressAuthRedirect(false))

interface DescriptionItem {
  label: string
  value: string | number
  span?: number
}

function boolText(value: boolean): string {
  return t(value ? 'settings.siteBackup.yes' : 'settings.siteBackup.no')
}

const packItems = computed<DescriptionItem[]>(() => {
  const pack = inspectReport.value?.pack
  return pack
    ? [
        { label: t('settings.siteBackup.packCreatedAt'), value: pack.created_at },
        { label: t('settings.siteBackup.packAppVersion'), value: pack.app_version },
        { label: t('settings.siteBackup.packSchema'), value: pack.schema_version },
        { label: t('settings.siteBackup.packRepos'), value: pack.repos },
        { label: t('settings.siteBackup.packTasks'), value: pack.tasks },
        { label: t('settings.siteBackup.packConfig'), value: pack.config_keys },
        { label: t('settings.siteBackup.packPassfiles'), value: pack.passfiles },
        { label: t('settings.siteBackup.packRcloneConf'), value: rcloneConfText.value },
        {
          label: t('settings.siteBackup.packRclonePass'),
          value: t(pack.rclone_pass_included ? 'settings.siteBackup.included' : 'settings.siteBackup.notIncluded'),
        },
      ]
    : []
})

const targetItems = computed<DescriptionItem[]>(() => {
  const target = inspectReport.value?.target
  return target
    ? [
        { label: t('settings.siteBackup.targetRepos'), value: target.repos },
        { label: t('settings.siteBackup.targetReposConfigured'), value: target.repos_configured },
        { label: t('settings.siteBackup.targetTasks'), value: target.tasks },
        { label: t('settings.siteBackup.targetConfig'), value: target.config_keys },
        {
          label: t('settings.siteBackup.targetJobs'),
          value: `${target.jobs} ${t('settings.siteBackup.emDash')} ${t('settings.siteBackup.targetJobsHint')}`,
          span: 2,
        },
        {
          label: t('settings.siteBackup.targetActiveJobs'),
          value: target.active_jobs.join(t('settings.siteBackup.listSeparator')) || t('settings.siteBackup.none'),
          span: 2,
        },
        { label: t('settings.siteBackup.targetRestic'), value: boolText(target.restic_available) },
        { label: t('settings.siteBackup.targetPassfileWritable'), value: boolText(target.passfile_writable) },
        { label: t('settings.siteBackup.targetConfWritable'), value: boolText(target.rclone_conf_writable) },
        { label: t('settings.siteBackup.targetConfState'), value: targetRcloneConfText.value },
        { label: t('settings.siteBackup.targetRollbackKeep'), value: target.rollback_keep_count, span: 2 },
      ]
    : []
})

const reportItems = computed<DescriptionItem[]>(() => {
  if (!report.value) {
    return []
  }
  const items: DescriptionItem[] = [
    { label: t('settings.siteBackup.appliedRepos'), value: appliedCount('repos') },
    { label: t('settings.siteBackup.appliedTasks'), value: appliedCount('tasks') },
    { label: t('settings.siteBackup.appliedConfig'), value: appliedCount('config') },
    { label: t('settings.siteBackup.appliedForms'), value: appliedCount('forms') },
    { label: t('settings.siteBackup.appliedPassfiles'), value: appliedCount('passfiles') },
    { label: t('settings.siteBackup.appliedRcloneConf'), value: appliedCount('rclone_conf') },
    { label: t('settings.siteBackup.appliedRclonePass'), value: appliedCount('rclone_pass') },
    { label: t('settings.siteBackup.rollbackDir'), value: report.value.rollback_dir },
  ]
  if (report.value.normalized_env_keys.length > 0) {
    items.push({
      label: t('settings.siteBackup.normalizedKeys'),
      value: report.value.normalized_env_keys.join(t('settings.siteBackup.listSeparator')),
      span: 2,
    })
  }
  return items
})

const rcloneConfText = computed(() => {
  const pack = inspectReport.value?.pack
  if (!pack) {
    return ''
  }
  if (!pack.rclone_conf_included) {
    return t('settings.siteBackup.notIncluded')
  }
  return t(pack.rclone_conf_encrypted ? 'settings.siteBackup.confEncrypted' : 'settings.siteBackup.confPlain')
})

const targetRcloneConfText = computed(() => {
  const target = inspectReport.value?.target
  if (!target) {
    return ''
  }
  return t(target.rclone_conf_encrypted ? 'settings.siteBackup.confEncrypted' : 'settings.siteBackup.confPlain')
})
</script>

<template>
  <n-card id="sec-siteBackup" class="settings__panel" :title="t('settings.siteBackup.title')" size="small">
    <n-space vertical :size="12">
      <n-text depth="3">{{ t('settings.siteBackup.desc') }}</n-text>

      <!-- §5.5 威胁模型 + 操作纪律：必须进 UI（不是可选的说明文字） -->
      <n-alert type="warning" :show-icon="false">{{ t('settings.siteBackup.securityNote') }}</n-alert>
      <n-text depth="3">{{ t('settings.siteBackup.securityDiscipline') }}</n-text>
      <n-text depth="3">{{ t('settings.siteBackup.securityConfNote') }}</n-text>

      <!-- ① 导出 -->
      <n-text depth="2">{{ t('settings.siteBackup.exportTitle') }}</n-text>
      <n-space align="center" :size="8" wrap>
        <PasswordInput
          v-model="exportPassword"
          width="260px"
          :placeholder="t('settings.siteBackup.exportPassword')"
          :generate-label="t('common.generatePassword')"
          @generate="onGeneratePassword"
        />
        <n-button
          size="small"
          type="primary"
          secondary
          :loading="exporting"
          :disabled="exportDisabled"
          @click="onExport"
        >
          <template #icon>
            <n-icon :size="16"><IconDownload /></n-icon>
          </template>
          {{ t('settings.siteBackup.exportBtn') }}
        </n-button>
      </n-space>
      <!-- 3 组开关（Q18 / Q10″）：组内只读明细，整组同开同关；配置项的凭据分组
           不列具体 key 名（Q22 / S3），由下方 sectionGroupHint 说明联动。 -->
      <n-space vertical :size="6">
        <n-space align="center" :size="8" wrap>
          <n-checkbox v-model:checked="includeDataBundle">
            {{ t('settings.siteBackup.groups.dataBundle') }}
          </n-checkbox>
          <n-text depth="3">{{ t('settings.siteBackup.groups.dataBundleHint') }}</n-text>
        </n-space>
        <n-space align="center" :size="8" wrap>
          <n-checkbox v-model:checked="includeRcloneConf">
            {{ t('settings.siteBackup.groups.rclone') }}
          </n-checkbox>
          <n-text depth="3">{{ t('settings.siteBackup.includeRcloneHint') }}</n-text>
        </n-space>
        <n-space align="center" :size="8" wrap>
          <n-checkbox v-model:checked="includeAdmin">
            {{ t('settings.siteBackup.groups.admin') }}
          </n-checkbox>
          <n-text depth="3">{{ t('settings.siteBackup.groups.adminHint') }}</n-text>
        </n-space>
        <n-text depth="3">{{ t('settings.siteBackup.sectionGroupHint') }}</n-text>
        <n-text v-if="exportSections.length === 0" depth="3" type="error">
          {{ t('settings.siteBackup.emptySections') }}
        </n-text>
      </n-space>

      <!-- ② 预检 -->
      <n-text depth="2">{{ t('settings.siteBackup.importTitle') }}</n-text>
      <n-text depth="3">{{ t('settings.siteBackup.importDesc') }}</n-text>
      <n-space align="center" :size="8" wrap>
        <input
          ref="fileInput"
          type="file"
          accept="application/json,.json"
          class="settings__file-input"
          @change="onPickFile"
        />
        <n-button size="small" secondary @click="fileInput?.click()">
          <template #icon>
            <n-icon :size="16"><IconUpload /></n-icon>
          </template>
          {{ t('settings.siteBackup.pickFile') }}
        </n-button>
        <n-text v-if="pickedName" depth="2">{{ pickedName }}</n-text>
        <PasswordInput
          v-model="importPassword"
          width="240px"
          :placeholder="t('settings.siteBackup.importPassword')"
          :disabled="!pickedPack"
        />
        <n-button
          size="small"
          secondary
          :loading="inspecting"
          :disabled="!pickedPack || importPassword.length < 1"
          @click="onInspect"
        >
          <template #icon>
            <n-icon :size="16"><IconSearch /></n-icon>
          </template>
          {{ t('settings.siteBackup.inspectBtn') }}
        </n-button>
      </n-space>

      <!-- 预检失败（错口令 / 旧包 / 结构非法）：原因就地展示，不静默 */
      <n-alert v-if="inspectError" type="error" :show-icon="false">{{ inspectError }}</n-alert>

      <!-- 预检结果：段清单 + 部分包警告（Q7 / Q26） + 包摘要 + 目标现状 + 阻碍项 -->
      <template v-if="inspectReport">
        <n-alert v-if="packIsPartial" type="warning" :show-icon="false">
          {{ t('settings.siteBackup.partialWarning') }}
        </n-alert>
        <n-text depth="2">{{ t('settings.siteBackup.sectionsSummaryTitle') }}</n-text>
        <n-text depth="3">{{ sectionsSummary }}</n-text>
        <n-text depth="2">{{ t('settings.siteBackup.packSummary') }}</n-text>
        <n-descriptions :column="2" size="small" bordered>
          <n-descriptions-item
            v-for="item in packItems"
            :key="item.label"
            :label="item.label"
            :span="item.span ?? 1"
          >
            {{ item.value }}
          </n-descriptions-item>
        </n-descriptions>
        <n-alert
          v-for="(warning, index) in inspectReport.pack.warnings"
          :key="index"
          type="warning"
          :show-icon="false"
        >
          {{ warning }}
        </n-alert>

        <n-text depth="2">{{ t('settings.siteBackup.targetSummary') }}</n-text>
        <n-descriptions :column="2" size="small" bordered>
          <n-descriptions-item
            v-for="item in targetItems"
            :key="item.label"
            :label="item.label"
            :span="item.span ?? 1"
          >
            {{ item.value }}
          </n-descriptions-item>
        </n-descriptions>

        <!-- 阻碍项：与导入侧 422 同源，非空即不可导入 -->
        <template v-if="inspectReport.blockers.length > 0">
          <n-alert type="error" :show-icon="false">{{ t('settings.siteBackup.blockers') }}</n-alert>
          <n-text v-for="(blocker, index) in inspectReport.blockers" :key="index" depth="3">
            {{ t('settings.siteBackup.bullet') }} {{ blocker }}
          </n-text>
        </template>

        <n-space align="center" :size="8" wrap>
          <n-button
            size="small"
            type="warning"
            secondary
            :disabled="!canImport"
            @click="startImport"
          >
            {{ importBtnText }}
          </n-button>
          <n-text v-if="inspectReport.blockers.length === 0" depth="3">
            {{ t('settings.siteBackup.importReady') }}
          </n-text>
        </n-space>
      </template>

      <!-- ③ 导入报告（成功后会话已作废，故给「前往登录」） -->
      <template v-if="report">
        <n-alert type="success" :show-icon="false">{{ t('settings.siteBackup.doneTitle') }}</n-alert>
        <n-descriptions :column="2" size="small" bordered>
          <n-descriptions-item
            v-for="item in reportItems"
            :key="item.label"
            :label="item.label"
            :span="item.span ?? 1"
          >
            {{ item.value }}
          </n-descriptions-item>
        </n-descriptions>
        <n-alert
          v-for="(warning, index) in report.warnings"
          :key="index"
          type="warning"
          :show-icon="false"
        >
          {{ warning }}
        </n-alert>
        <n-space v-if="report.logged_out" align="center" :size="8" wrap>
          <n-text depth="3">{{ t('settings.siteBackup.relogin') }}</n-text>
          <n-button size="small" type="primary" @click="goLogin">
            {{ t('settings.siteBackup.reloginBtn') }}
          </n-button>
        </n-space>
      </template>
    </n-space>
  </n-card>

  <!-- 生成口令的一次性明文（全站统一呈现：SecretReveal，确认后才填入输入框） -->
  <n-modal
    :show="generatedPassword !== null"
    preset="card"
    :title="t('settings.siteBackup.passwordGeneratedTitle')"
    style="width: min(520px, calc(100vw - 32px))"
    @update:show="onSecretShow"
  >
    <SecretReveal
      :secret="generatedPassword ?? ''"
      :hint="t('settings.siteBackup.passwordGeneratedHint')"
      :confirm-label="t('settings.siteBackup.passwordSavedClose')"
      @confirm="confirmGeneratedPassword"
    />
  </n-modal>

  <!-- 导入确认门（不可逆整机替换）：预览 → 输入 REPLACE → 二次确认 → 执行中/结果留在弹窗 -->
  <ConfirmGate
    :show="gateShow"
    :title="gateTitleText"
    :keyword="'REPLACE'"
    :description="gateDesc"
    :confirm-label="gateConfirmText"
    await-result
    :phase="phase"
    :progress-label="phaseText"
    :result-text="phaseText"
    @update:show="onGateShow"
    @confirm="doImport"
  >
    <template #preview>
      <n-text v-if="inspectReport" depth="3">
        {{ t('settings.siteBackup.gatePreview', { createdAt: inspectReport.pack.created_at }) }}
      </n-text>
      <!-- Q26：ConfirmGate 也展示段清单 + partial 警告；acknowledge 维持逐字等于外层 created_at 不动 -->
      <n-text v-if="inspectReport" depth="3">{{ sectionsSummary }}</n-text>
      <n-alert v-if="packIsPartial" type="warning" :show-icon="false">
        {{ t('settings.siteBackup.partialWarning') }}
      </n-alert>
    </template>
  </ConfirmGate>
</template>

<style scoped>
/* 备份包文件选择框隐藏（按钮触发） */
.settings__file-input { display: none; }
</style>
