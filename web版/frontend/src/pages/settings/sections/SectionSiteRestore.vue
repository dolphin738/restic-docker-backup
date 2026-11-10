<script setup lang="ts">
/**
 * 全站备份 / 恢复 v2 卡片容器（W10；设计 §10.9.5 / PRD 旅程 J）。
 *
 * 三阶段同卡：导出/上传（PanelExport）→ 预检/执行（PanelPlan）→ 结果报告 + 恢复点
 * （PanelPoints，常驻底部）。状态在容器层共享：pack_id / plan 回执 / run 现状 /
 * 恢复点列表刷新信号，避免三个 panel 各自持有第二份真源。
 *
 * W11 起旧 A 级卡已随破立同批物理删除，本容器是全站备份 / 恢复唯一入口。
 * 沿用共用 .settings__panel（theme/settings-panel.css），不在本组件重复定义；
 * 分区专用样式放各 panel 的 scoped 块（样式护栏：父不定义子样式）。
 */
import { NAlert, NCard, NText } from 'naive-ui'
import { ref } from 'vue'
import { useI18n } from 'vue-i18n'

import type { SitePackUploadReport, SitePlanReport } from '@/api/types'
import PanelExport from './siteRestore/PanelExport.vue'
import PanelPlan from './siteRestore/PanelPlan.vue'
import PanelPoints from './siteRestore/PanelPoints.vue'

const { t } = useI18n()

const staged = ref<SitePackUploadReport | null>(null)
const plan = ref<SitePlanReport | null>(null)
/** 恢复点列表刷新信号：apply / rollback 成功后自增，PanelPoints watch 它重新拉列表。 */
const pointsVersion = ref(0)

function onStaged(info: SitePackUploadReport): void {
  staged.value = info
  plan.value = null
}
function onCleared(): void {
  staged.value = null
  plan.value = null
}
function onPlanned(report: SitePlanReport): void {
  plan.value = report
}
function onApplied(): void {
  pointsVersion.value += 1
}
function onRolledBack(): void {
  pointsVersion.value += 1
}
</script>

<template>
  <n-card id="sec-siteBackup" class="settings__panel site-restore__card" :title="t('settings.siteRestore.title')" size="small">
    <!-- 描述放正文首行而非 header-extra：窄屏（390px）下 header-extra 会把标题挤成一字一行
         （2026-11-11 P22 真机实测缺陷，探针截图 v2-card-390.png 为证）。 -->
    <n-text depth="3" class="site-restore__desc">{{ t('settings.siteRestore.desc') }}</n-text>

    <!-- R-028-11：信封两句 + 暂存威胁面 + 可量化 DEK 窗口 + 追溯上限，常驻而非折叠 -->
    <n-alert type="warning" :show-icon="false" class="site-restore__security">
      <div>{{ t('settings.siteRestore.envelopeOnlyPack') }}</div>
      <div>{{ t('settings.siteRestore.envelopeBoth') }}</div>
      <div>{{ t('settings.siteRestore.stagingNotice') }}</div>
      <div>{{ t('settings.siteRestore.dekWindow') }}</div>
      <div>{{ t('settings.siteRestore.traceLimit') }}</div>
    </n-alert>

    <PanelExport :staged="staged" @staged="onStaged" @cleared="onCleared" />
    <PanelPlan
      :staged="staged"
      :plan="plan"
      @planned="onPlanned"
      @applied="onApplied"
    />
    <PanelPoints :version="pointsVersion" @rolled-back="onRolledBack" />
  </n-card>
</template>

<style scoped>
/* 标题不换行：390px 下曾被 header-extra 挤成竖排（一字一行），标题是可读性底线。 */
.site-restore__card :deep(.n-card-header__main) {
  white-space: nowrap;
}
.site-restore__desc {
  display: block;
  margin-bottom: 12px;
}
.site-restore__security {
  margin-bottom: 16px;
}
.site-restore__security > div + div {
  margin-top: 4px;
}
</style>
