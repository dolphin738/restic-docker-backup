<script setup lang="ts">
import { useQuery } from '@tanstack/vue-query'
import {
  NAlert,
  NButton,
  NCard,
  NCollapse,
  NCollapseItem,
  NDataTable,
  NDrawer,
  NDrawerContent,
  NEmpty,
  NIcon,
  NInput,
  NInputNumber,
  NPagination,
  NSelect,
  NSpace,
  NSwitch,
  NTag,
  NText,
  useMessage,
  type DataTableColumns,
} from 'naive-ui'
import { computed, h, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRoute, useRouter } from 'vue-router'
import { useMediaQuery } from '@vueuse/core'
import { getBackupTask, listBackupTasks } from '@/api/backupTasks'
import { isAppError } from '@/api/http'
import { createJob } from '@/api/jobs'
import { listSnapshotFiles, listSnapshots, previewForget, tagSnapshots } from '@/api/snapshots'
import type {
  ForgetPreviewResponse,
  ForgetPreviewSnapshot,
  PrunePreviewResponse,
  SnapshotOut,
  TagChanged,
  TagSnapshotsResponse,
} from '@/api/types'
import { previewPrune } from '@/api/prune'
import { IconEdit, IconRestore, IconSearch, IconServer, IconUpload } from '@/components/icons/icons'
import ConfirmGate from '@/components/ConfirmGate.vue'
import SegmentedTabs, { type SegmentedItem } from '@/components/dashboard/SegmentedTabs.vue'
import VirtualTree, { type TreePage } from '@/components/VirtualTree.vue'
import RestorePanel from '@/pages/snapshots/restore/panel.vue'
import { formatDateTimeOr } from '@/utils/datetime'
import { formatBytes, formatBytesOr } from '@/utils/format'
import { taskNameFromTags } from '@/utils/taskFormat'

/** 默认每页条数（owner 裁决：5）。「全部」档用 sentinel 表达，不与 10/20/50/100 撞值；
 *  选 0 会让 n-pagination 的 ceil(total/pageSize) 变成 Infinity，故取 MAX_SAFE_INTEGER。 */
const DEFAULT_PAGE_SIZE = 5
const ALL_SENTINEL = Number.MAX_SAFE_INTEGER
type GroupBy = 'task' | 'host'
const { t } = useI18n()
const router = useRouter()
const route = useRoute()
const message = useMessage()

/** URL 读值防御：只认正整数；非法/缺失一律回落默认值，绝不把脏值送进 limit/offset。 */
function readPositiveInt(raw: unknown, fallback: number): number {
  const value = typeof raw === 'string' ? Number(raw) : Number.NaN
  return Number.isSafeInteger(value) && value > 0 ? value : fallback
}
/** 每页条数：5/10/20/50/100 或 all→sentinel；其余回落默认（后端 limit ≤ 200）。 */
function readPageSize(raw: unknown): number {
  if (raw === 'all') return ALL_SENTINEL
  const value = typeof raw === 'string' ? Number(raw) : Number.NaN
  return [5, 10, 20, 50, 100].includes(value) ? value : DEFAULT_PAGE_SIZE
}
function readGroupBy(raw: unknown): GroupBy {
  return raw === 'host' || raw === 'task' ? raw : 'task'
}
function readTab(raw: unknown): string {
  return typeof raw === 'string' ? raw : ''
}

const initialPageSize = readPageSize(route.query.pageSize)
/** all 档 offset 恒 0：page 必须为 1；URL 若还带深页值，挂载后一次性净化地址栏。 */
const allWithDeepPage =
  initialPageSize === ALL_SENTINEL && readPositiveInt(route.query.page, 1) !== 1
const page = ref(initialPageSize === ALL_SENTINEL ? 1 : readPositiveInt(route.query.page, 1))
/** 当前每页条数；ALL_SENTINEL 表示「全部」（请求改走 all=true，limit/offset 退化为合法占位）。 */
const pageSize = ref<number>(initialPageSize)

/** 单一分组类型（本轮改造核心）：决定 Tab 的分类维度，**唯一筛选值**。
 *  - task：Tab = 任务名（task-<id> 反查），请求带 tag=<activeTab>；
 *  - host：Tab = 主机标识，请求带 host=<activeTab>。
 *  具体值由 activeTab 承载，从结构上消除「两个筛选同时有值」。 */
const groupBy = ref<GroupBy>(readGroupBy(route.query.groupBy))

/** 「无任务标签」Tab 的保留 id：服务端 tag 过滤只能表达"包含某 tag"，
 *  无法表达"不含 task-*"，故该 Tab 在未带 tag 的当前页上前端筛出。 */
const NO_TASK_TAG_TAB = '__no_task_tag__'
/** Tab 选中值：task-<id> / 主机标识 / NO_TASK_TAG_TAB / ''（暂无 Tab）。 */
const activeTab = ref(readTab(route.query.tab))
/** 任务标签累积集合：只在见到时累积、永不移除——切 Tab / 切维度后其它标签不在
 *  当前页，集合不缩水才能切回去（与 knownHosts / legacyTags 同一自噬防护）。 */
const taskTagTabs = ref<string[]>([])
/** 是否见过没有任务标签的快照（手工提交 / 仅有历史 tag）——生成「无任务标签」Tab。 */
const hasUntaggedSnapshots = ref(false)
/** 主机累积集合：**必须从 rawSnapshots 累积**。从过滤后的 snapshots 累积会自噬——
 *  按 web-01 查询后本页只剩 web-01，其它主机从 Tab 消失，用户切不回去。 */
const knownHosts = ref<string[]>([])

/** 复用 `taskFormat.taskNameFromTags` 的 task-<id> 解析口径（不在本页复制第二份正则）。
 *  fallback 传空串：无任务标签时返回空串，有任务标签时必返回非空标签名/原始 tag。 */
function isTaskTag(tag: string): boolean {
  return taskNameFromTags([tag], [], '') !== ''
}

/** 请求 tag：仅 task 维度且选中了具体任务标签时派生，host 维度/无标签专位一律不传。 */
const requestTag = computed(() =>
  groupBy.value === 'task' && activeTab.value && activeTab.value !== NO_TASK_TAG_TAB
    ? activeTab.value
    : undefined,
)
/** 请求 host：仅 host 维度且选中了具体主机时派生，task 维度一律不传。 */
const requestHost = computed(() =>
  groupBy.value === 'host' && activeTab.value ? activeTab.value : undefined,
)

/** 标签选项：E34 任务列表 {id,name,tag} + 当前页快照中出现的历史遗留 tag。 */
const tasksQuery = useQuery({
  queryKey: ['backup-tasks', 'tag-options'],
  queryFn: () => listBackupTasks(50),
})
/** 任务列表快照（任务名反查的唯一数据源；快照接口不带任务字段）。 */
const taskItems = computed(() => tasksQuery.data.value?.items ?? [])

/** 归档仓库只读视图（删除保护方案 D13）：`?repo=<id>` 覆盖全局 X-Repo-Id。
 *  归档仓库不在切换器里、也不在 /api/repos 列表里，只能用这个 query 参数定位；
 *  该视图**只读**——恢复入口会明确拒绝（否则会误恢复当前仓库的快照）。 */
const repoOverride = computed(() => (typeof route.query.repo === 'string' ? route.query.repo : ''))

const snapshotsQuery = useQuery({
  queryKey: ['snapshots', page, pageSize, groupBy, activeTab, repoOverride],
  queryFn: () => {
    const all = pageSize.value === ALL_SENTINEL
    return listSnapshots(
      // all=true 时服务端忽略分页参数；仍传一个合法 limit（后端 le=200 硬约束）。
      all ? DEFAULT_PAGE_SIZE : pageSize.value,
      all ? 0 : (page.value - 1) * pageSize.value,
      requestTag.value,
      requestHost.value,
      repoOverride.value || undefined,
      all,
    )
  },
  placeholderData: (previous) => previous,
})

const rawSnapshots = computed(() => snapshotsQuery.data.value?.items ?? [])
/** 「无任务标签」Tab：服务端无法按"不含 task-*"过滤，只能在当前未带 tag 的页上前端筛出
 *  （分页 total 仍是全部快照，界面有明确提示，不假装精确）。 */
const snapshots = computed(() =>
  groupBy.value === 'task' && activeTab.value === NO_TASK_TAG_TAB
    ? rawSnapshots.value.filter((snapshot) => !snapshot.tags.some(isTaskTag))
    : rawSnapshots.value,
)
const total = computed(() => snapshotsQuery.data.value?.total ?? 0)

/** 历史遗留 tag（无对应任务）累积归并：只在见到时并入、**永不移除** ——
 *  原实现从「当前已筛选的快照页」归并，选中某 tag 后其他历史 tag 会从下拉消失
 *  （过滤后本页不再含它们），用户切不回去；累积集合杜绝该自噬。 */
const legacyTags = ref<string[]>([])
/** 三个累积集合统一从 rawSnapshots（服务端原始结果）归并，绝不用过滤后的 snapshots，
 *  否则切 Tab / 切维度后集合自噬，用户切不回去。 */
watch(
  rawSnapshots,
  (list) => {
    for (const snapshot of list) {
      for (const tag of snapshot.tags) {
        if (!legacyTags.value.includes(tag)) {
          legacyTags.value.push(tag)
        }
        if (isTaskTag(tag) && !taskTagTabs.value.includes(tag)) {
          taskTagTabs.value.push(tag)
        }
      }
      if (!snapshot.tags.some(isTaskTag)) {
        hasUntaggedSnapshots.value = true
      }
      const host = snapshot.host
      if (host && !knownHosts.value.includes(host)) {
        knownHosts.value.push(host)
      }
    }
  },
  // flush:'sync'：必须在新数据到达的同一 tick、于 tabItems 的失效判断（pre flush）之前
  // 完成 taskTagTabs/knownHosts 累积。否则深链一个 E34 之外的历史/已删 tag 时，
  // tabItems 会先看到「只有 E34 任务」的中间态，把 activeTab 误回落成 task-1。
  { immediate: true, flush: 'sync' },
)

const tagOptions = computed(() => {
  const options = [{ label: t('snapshot.allTags'), value: '' }]
  for (const task of taskItems.value) {
    options.push({ label: `${task.name}（${task.tag}）`, value: task.tag })
  }
  // 历史遗留 tag（无对应任务）：来自累积集合（筛选后不缩水），去重
  const known = new Set(options.map((option) => option.value))
  for (const tag of legacyTags.value) {
    if (!known.has(tag)) {
      known.add(tag)
      options.push({ label: tag, value: tag })
    }
  }
  return options
})

/** Tab 动态生成（唯一分类维度由 groupBy 决定）：
 *  - task：E34 全量任务 tag（顺序同任务列表）∪ 观测到的历史/已删 tag（回退原始 tag）
 *    ∪ 末尾「无任务标签」专位。只用观测集合会在首屏 20 条未覆盖时丢任务 Tab（能力回退），
 *    故以 E34 为准、观测集合只补历史项；
 *  - host：累积主机标识（knownHosts 来自 rawSnapshots，切主机后不缩水）。 */
const tabItems = computed<SegmentedItem[]>(() => {
  if (groupBy.value === 'host') {
    return knownHosts.value.map((host) => ({ id: host, label: host }))
  }
  const items: SegmentedItem[] = []
  const seen = new Set<string>()
  for (const task of taskItems.value) {
    if (!seen.has(task.tag)) {
      seen.add(task.tag)
      items.push({ id: task.tag, label: task.name })
    }
  }
  for (const tag of taskTagTabs.value) {
    if (!seen.has(tag)) {
      seen.add(tag)
      items.push({ id: tag, label: taskNameFromTags([tag], taskItems.value, tag) })
    }
  }
  if (hasUntaggedSnapshots.value) {
    items.push({ id: NO_TASK_TAG_TAB, label: t('snapshot.noTaskTag') })
  }
  return items
})

/** 分组类型下拉选项（页面唯一筛选控件；选中即生效，无「应用」按钮）。 */
const groupTypeOptions = computed(() => [
  { label: t('snapshot.groupTypeOptionTask'), value: 'task' },
  { label: t('snapshot.groupTypeOptionHost'), value: 'host' },
])

/** 每页条数选项：naive 纯数字 label 会显示「10 / 页」，这里统一自定义中英文案。 */
const pageSizeOptions = computed(() => [
  ...[5, 10, 20, 50, 100].map((size) => ({
    label: t('snapshot.pageSizeOption', { n: size }),
    value: size,
  })),
  { label: t('snapshot.pageSizeAll'), value: ALL_SENTINEL },
])

/** 当前分组类型文案：与「重置」同一行，随 groupBy 更新。 */
const currentGroupTypeText = computed(() =>
  groupBy.value === 'host' ? t('snapshot.currentGroupTypeHost') : t('snapshot.currentGroupTypeTask'),
)

/** 切换分组类型：立即回第 1 页并默认选中新维度第一个 Tab（读 computed 得新维度集合）。 */
function onGroupTypeChange(value: string): void {
  groupBy.value = value === 'host' ? 'host' : 'task'
  page.value = 1
  activeTab.value = tabItems.value.length > 0 ? tabItems.value[0].id : ''
}

/** 重置：回默认任务名维度并选第一个（等价首次进入）。 */
function resetGroupType(): void {
  onGroupTypeChange('task')
}

/** 点 Tab 只改 activeTab（维度不变），并回第 1 页避免深页沿用旧 offset。 */
function onTabChange(id: string): void {
  activeTab.value = id
  page.value = 1
}

/** 切换每页条数：与切筛选同构，回第 1 页避免深页 offset 与新 limit 错配。 */
function onPageSizeChange(value: number): void {
  pageSize.value = value
  page.value = 1
}

/** Tab 集合变化（首屏加载 / 新任务或新主机出现 / 切换维度）时：失效选中回落第一个。
 *  **首屏数据到达前不抢先选首 Tab**：否则任务列表先到时立刻按 task-1 过滤，E34 之外的
 *  历史/已删 tag 永远没机会被观测到（首屏那次无 tag 请求是唯一的发现窗口）。
 *  与 onGroupTypeChange 的显式首 Tab 选择互补：异步数据到达后仍能自愈。 */
watch(
  [tabItems, () => snapshotsQuery.data.value],
  ([items, data]) => {
    if (items.length === 0) {
      // 首屏数据未到时保留 URL 指定的 tab：提前清空会让深链 Tab 永远回不来；
      // 数据已到但仍无 Tab 才清空（与 data===undefined guard 同一口径）。
      if (data !== undefined) {
        activeTab.value = ''
      }
      return
    }
    if (data === undefined) {
      return
    }
    if (!items.some((item) => item.id === activeTab.value)) {
      activeTab.value = items[0].id
    }
  },
  { immediate: true },
)

/** 分页状态写回 URL：page/pageSize/groupBy/tab 四者变化时 replace（不污染历史），
 *  spread 现有 query 以保留 repo / restore 等深链参数；值未变则不写，避免路由循环。 */
watch(
  [page, pageSize, groupBy, activeTab],
  () => {
    const query = { ...route.query }
    const nextPage = String(page.value)
    const nextPageSize = pageSize.value === ALL_SENTINEL ? 'all' : String(pageSize.value)
    const nextTab = activeTab.value || undefined
    const unchanged =
      query.page === nextPage &&
      query.pageSize === nextPageSize &&
      query.groupBy === groupBy.value &&
      (nextTab === undefined ? query.tab === undefined : query.tab === nextTab)
    if (unchanged) {
      return
    }
    query.page = nextPage
    query.pageSize = nextPageSize
    query.groupBy = groupBy.value
    if (nextTab === undefined) {
      delete query.tab
    } else {
      query.tab = nextTab
    }
    void router.replace({ name: 'snapshots', query })
  },
  // all+深页时 immediate 一次，把 URL 的 page=3 净化为 page=1；其余情况不主动补参数。
  { flush: 'post', immediate: allWithDeepPage },
)

/** 分组头（当前 Tab 摘要）：task 显示任务名（无标签专位显示其文案）、host 显示主机名。
 *  task 名称与 Tab 同一口径：`taskNameFromTags`（任务已删回退原始 tag），不再用
 *  `unknownTag`——否则同一个已删任务在 Tab 与分组头显示成两个名字。
 *  无任务标签专位是前端当前页筛出的子集，计数必须用 `snapshots.length` 并标注「当前页」。 */
const groupHeaderText = computed(() => {
  if (!activeTab.value) {
    return ''
  }
  const isNoTaskTab = activeTab.value === NO_TASK_TAG_TAB
  const name =
    groupBy.value === 'host'
      ? activeTab.value
      : isNoTaskTab
        ? t('snapshot.noTaskTag')
        : taskNameFromTags([activeTab.value], taskItems.value, activeTab.value)
  const latest = formatDateTimeOr(snapshots.value[0]?.time ?? null, t('common.none'))
  if (isNoTaskTab) {
    return t('snapshot.groupHeaderCurrentPage', { name, n: snapshots.value.length, time: latest })
  }
  return t('snapshot.groupHeader', { name, n: total.value, time: latest })
})

// ---------------------------------------------------------------- 文件树抽屉
const treeShow = ref(false)
const activeSnapshot = ref<SnapshotOut | null>(null)
/** E18 输出上限截断标记：任一层命中即在抽屉顶部明示，避免「看着像全的」误判。 */
const treeTruncated = ref(false)

function openTree(snapshot: SnapshotOut): void {
  activeSnapshot.value = snapshot
  treeTruncated.value = false
  treeShow.value = true
}

// ---------------------------------------------------------------- 恢复流程抽屉（2026-10-28 并入快照页）
// 原 `/restore` 入页与三步向导的独立路由已整体删除：三步流程组件（select-files /
// options / progress）原样复用，容器换成快照页右侧宽抽屉，由**列表行内「恢复」**与
// **文件树抽屉「恢复此快照」**两个入口唤醒。深链 `?restore=<id>` 同时是旧 `/restore*`
// 地址的转址落点（见 router/index.ts 的两条 redirect）。

const restoreShow = ref(false)
/** 打开抽屉时的预选快照 id；null = 面板回落最新版本。 */
const restoreSeedId = ref<string | null>(null)
const restorePanelRef = ref<InstanceType<typeof RestorePanel> | null>(null)
/** 抽屉宽度：桌面 1080（三步流程本身要 1000px 满宽列），移动端全屏。 */
const isMobile = useMediaQuery('(max-width: 959px)')
const restoreDrawerWidth = computed(() => (isMobile.value ? '100%' : '1080px'))

function openRestore(snapshotId: string): void {
  // 归档仓库视图只读：恢复会落到「当前仓库」，误操作代价太大 → 明确拒绝并指路
  if (repoOverride.value) {
    message.warning(t('archive.readOnlyRestore'))
    return
  }
  restoreSeedId.value = snapshotId
  restoreShow.value = true
  // 从文件树抽屉点「恢复此快照」时先收起它，避免两层抽屉叠遮罩
  treeShow.value = false
  if (route.query.restore !== snapshotId) {
    void router.replace({ name: 'snapshots', query: { ...route.query, restore: snapshotId } })
  }
}

/** 关闭（遮罩 / ESC / 右上角 X / 面板内「关闭」都汇到此处）：脏态先确认。
 *  脏判定在面板内部（只有面板知道自己选了什么），这里只消费 `isDirty()`。 */
function requestCloseRestore(): void {
  if (restorePanelRef.value?.isDirty() && !window.confirm(t('restore.flow.leaveConfirm'))) {
    return
  }
  restoreShow.value = false
  restoreSeedId.value = null
  if (route.query.restore) {
    const query = { ...route.query }
    delete query.restore
    void router.replace({ name: 'snapshots', query })
  }
}

/** n-drawer 的 show 统一经此：mask / ESC / X 都会触发 update:show(false)。 */
function onRestoreShowUpdate(value: boolean): void {
  if (value) {
    restoreShow.value = true
    return
  }
  requestCloseRestore()
}

/** 深链落点：`?restore=<id>`（含旧 `/restore*` 转址）自动开抽屉并预选。 */
watch(
  () => route.query.restore,
  (value) => {
    if (typeof value === 'string' && value) {
      restoreSeedId.value = value
      restoreShow.value = true
    }
  },
  { immediate: true },
)

/** 「恢复此快照」（文件树抽屉内）：打开恢复面板（内部会收起文件树抽屉）。 */
function restoreActiveSnapshot(): void {
  const snapshotId = activeSnapshot.value?.id
  if (!snapshotId) {
    return
  }
  openRestore(snapshotId)
}

/** 配置恢复入口（原恢复入口页「从配置恢复」卡）：跳到设置页「全站备份 / 恢复」分区。 */
function goSettingsSiteBackup(): void {
  void router.push({ path: '/settings', hash: '#sec-siteBackup' })
}

/** 其他仓库恢复入口（原入口页「从其他仓库恢复」卡）：先换激活仓库，回本页再选快照。 */
function goRepo(): void {
  void router.push({ name: 'repo' })
}

function treeLoader(path: string, cursor?: string): Promise<TreePage> {
  const snapshotId = activeSnapshot.value?.id ?? ''
  return listSnapshotFiles(snapshotId, path, cursor, 200, repoOverride.value || undefined).then((data) => {
    if (data.truncated) {
      treeTruncated.value = true
    }
    return {
      items: data.items.map((item) => ({
        key: item.path,
        name: item.name,
        type: item.type,
        path: item.display_path,
        // 浏览页核心价值：E18 已返回 size/mtime，原实现整段丢弃
        meta: fileMeta(item.size, item.mtime),
      })),
      nextCursor: data.next_cursor,
    }
  })
}

/** 行末元信息：size（1024 进制）+ 修改时间，二者皆空则不渲染 meta 区。 */
function fileMeta(size: number | null, mtime: string | null): string | undefined {
  const parts: string[] = []
  if (size !== null && size !== undefined) {
    parts.push(formatBytes(size))
  }
  if (mtime) {
    const text = formatDateTimeOr(mtime, '')
    if (text) {
      parts.push(text)
    }
  }
  return parts.length > 0 ? parts.join(' · ') : undefined
}

/** 从快照 tags 中取 task-<id> 反查任务名（任务已删除时回退显示原始 tag，无任务标签显示 —）。
 *  实现收口在 `@/utils/taskFormat.taskNameFromTags`（恢复向导下拉与本列共用同一口径）。 */
function taskNameForRow(row: SnapshotOut): string {
  return taskNameFromTags(row.tags, taskItems.value, '—')
}

const columns = computed<DataTableColumns<SnapshotOut>>(() => [
  {
    title: t('snap.task'),
    key: 'task',
    width: 180,
    render: (row) => taskNameForRow(row),
  },
  {
    title: t('snap.id'),
    key: 'id',
    width: 120,
    render: (row) => row.id.slice(0, 8),
  },
  {
    title: t('snap.time'),
    key: 'time',
    width: 180,
    // 缺陷 C：ISO 原始串（含纳秒/UTC 偏移）收口为本地可读时间，空/解析失败回落 —
    render: (row) => formatDateTimeOr(row.time, '—'),
  },
  {
    title: t('snap.host'),
    key: 'host',
    width: 110,
    render: (row) => row.host ?? '—',
  },
  {
    title: t('snap.tags'),
    key: 'tags',
    render: (row) =>
      row.tags.length === 0
        ? '—'
        : h(NSpace, { size: 4 }, () => row.tags.map((tag) => h(NTag, { size: 'tiny', round: true }, () => tag))),
  },
  {
    title: t('snap.paths'),
    key: 'paths',
    render: (row) => (row.paths.length === 0 ? '—' : row.paths.join(', ')),
  },
  {
    // E17 size 取 snapshot summary.total_bytes_processed；老快照无 summary → null，优雅显示为 —
    // P5 后续修复（原 90px → 110px）：td padding 8→9 后内容宽 74→72px，9 位数字
    // （约 72.9px）被换行成两行、行高 40→61；加宽后内容宽 92px 容 11 位数字，
    // 并列级 ellipsis（nowrap + 溢出省略）兜底防回归。
    title: t('snap.size'),
    key: 'size',
    width: 110,
    ellipsis: true,
    // 与恢复向导版本下拉同口径（utils/format 单一实现点），不再裸显字节数
    render: (row) => formatBytesOr(row.size, '—'),
  },
  {
    title: '',
    key: 'actions',
    // 110 → 190：2026-10-28 恢复流程并入本页，行内新增「恢复」按钮。
    // 两个 tiny 按钮并排后宽度不足会被挤成两行、行高 40→61，故必须同步加宽。
    width: 190,
    render: (row) =>
      h(NSpace, { size: 8, wrap: false, justify: 'end' }, () => [
        h(
          NButton,
          { size: 'tiny', secondary: true, onClick: () => openTree(row) },
          () => t('snap.browse'),
        ),
        h(
          NButton,
          { size: 'tiny', type: 'primary', secondary: true, onClick: () => openRestore(row.id) },
          () => t('snap.restore'),
        ),
      ]),
  },
])

const errorText = computed(() => {
  const error = snapshotsQuery.error.value
  if (!error) {
    return ''
  }
  // AppError.message 是后端给的中文可操作原因（锁残留/凭据缺失…），
  // String(error) 会带前缀「Error: 」稀释文案
  return error instanceof Error ? error.message : String(error)
})

// ---------------------------------------------------------------- E21 forget 预览-确认流（R-016）

const forgetTag = ref<string | null>(null)
/** 「保留最近 N 个」——restic --keep-last，**不受日/周/月分桶影响**的全局计数档。
 *  删到只剩 N 个只能用这一档：keep_daily=N 是「每天各留 N 个」，语义完全不同。 */
const forgetKeepLast = ref<number | null>(null)
const forgetKeepDaily = ref<number | null>(null)
const forgetKeepWeekly = ref<number | null>(null)
const forgetKeepMonthly = ref<number | null>(null)
/** A2 时间线档（restic duration，如 30d）与标签档（--keep-tag，逗号分隔）；空 = 未启用。 */
const forgetKeepWithin = ref('')
const forgetKeepTagsText = ref('')
/** 分组维度（restic --group-by）：决定保留规则的作用范围——restic 按**组**分别
 *  应用 keep-*，不是按仓库。想「整个仓库只留 N 个」必须选「不分组」（空串），
 *  否则每个分组各自留 N 个（默认分组下 3 个主机×路径组合 → keep_last=1 只剩到 3 个）。 */
const forgetGroupBy = ref('host,paths,tags')
const forgetPrune = ref(true)
const forgetPreview = ref<ForgetPreviewResponse | null>(null)
const forgetShow = ref(false)
const forgetLoading = ref(false)
const forgetExecuting = ref(false)

/** 选中的 tag 匹配到任务时，回填该任务的保留档位（E34 卡片不带 keep 字段，取详情）；
 * 历史遗留 tag 无回填来源，维持手填值。A2 起时长档/标签档一并回填。 */
watch(forgetTag, async (tag) => {
  const card = (tasksQuery.data.value?.items ?? []).find((item) => item.tag === tag)
  if (!card) {
    return
  }
  try {
    const task = await getBackupTask(card.id)
    // 0 → null：任务里 keep_* 的 0 表示**该档未启用**（后端 `_as_keep_rule` 同口径，
    // 且 E21 请求 schema 是 `ge=1`）。原样把 0 填进输入框的话，界面上「有值」、
    // 后端却当非法参数 → 用户只是选了 tag、什么都没改，一点预览就 422。
    forgetKeepLast.value = task.keep_last || null
    forgetKeepDaily.value = task.keep_daily || null
    forgetKeepWeekly.value = task.keep_weekly || null
    forgetKeepMonthly.value = task.keep_monthly || null
    forgetKeepWithin.value = task.keep_within
    forgetKeepTagsText.value = task.keep_tags.join(', ')
  } catch {
    // 回填失败不打断手填路径（AppError 已有全局提示）
  }
})

/** G3 三门并列（A2）：计数档任一 > 0，或时长档非空，或标签档非空 → 可预览。
 *
 * 计数档用 **> 0** 而非 `!== null`：E21 请求 schema 是 `ge=1`，0 会被后端 422。
 * 界面必须在同一口径上拦，否则 0 能让按钮亮起来、一点就报错。 */
const forgetReady = computed(
  () =>
    forgetTag.value !== null &&
    ((forgetKeepLast.value ?? 0) > 0 ||
      (forgetKeepDaily.value ?? 0) > 0 ||
      (forgetKeepWeekly.value ?? 0) > 0 ||
      (forgetKeepMonthly.value ?? 0) > 0 ||
      forgetKeepWithin.value.trim() !== '' ||
      forgetKeepTagsText.value.trim() !== ''),
)

/** 分组维度三档：**只给已知合法取值**——后端拼装层只防注入（`_assert_safe_value`
 *  挡 '-'/NUL/换行）、**不校验维度合法性**，自由填非法维度会迟到 restic 500。
 *  空串是合法值（restic `--group-by ""` = 不分组，全部快照同组）。 */
const forgetGroupByOptions = computed(() => [
  { label: t('snapshot.forget.groupByDefault'), value: 'host,paths,tags' },
  { label: t('snapshot.forget.groupByPaths'), value: 'paths' },
  { label: t('snapshot.forget.groupByNone'), value: '' },
])

const removeColumns = computed<DataTableColumns<ForgetPreviewSnapshot>>(() => [
  { title: t('snap.id'), key: 'id', width: 110, render: (row) => row.id.slice(0, 8) },
  { title: t('snap.time'), key: 'time', width: 170, render: (row) => formatDateTimeOr(row.time, '—') },
  { title: t('snap.paths'), key: 'paths', render: (row) => row.paths.join(', ') || '—' },
])

async function runForgetPreview(): Promise<void> {
  if (!forgetTag.value) {
    return
  }
  forgetLoading.value = true
  try {
    forgetPreview.value = await previewForget({
      tag: forgetTag.value,
      // 计数档用 `||` 而非 `??`：0 表示**该档未启用**（后端 `_as_keep_rule` 同口径、
      // E21 schema 是 `ge=1`）。`??` 只挡 null/undefined，手输或回填的 0 会原样发出 → 422。
      keep_last: forgetKeepLast.value || undefined,
      keep_daily: forgetKeepDaily.value || undefined,
      keep_weekly: forgetKeepWeekly.value || undefined,
      keep_monthly: forgetKeepMonthly.value || undefined,
      // 分组维度：原样传（含空串——空串是「不分组」的合法取值，不能用 || 吞掉）
      group_by: forgetGroupBy.value,
      // A2：时长档原样传（服务端校验 duration 形态）；标签档逗号分隔文本 → 数组
      keep_within: forgetKeepWithin.value.trim() || undefined,
      keep_tags: forgetKeepTagsText.value
        .split(',')
        .map((item) => item.trim())
        .filter((item) => item !== ''),
      prune: forgetPrune.value,
    })
    forgetShow.value = true
  } catch (error) {
    // AppError 已有全局错误提示；这里只兜底网络层之外的意外类型
    if (!isAppError(error)) {
      message.error(t('errors.UNKNOWN'))
    }
  } finally {
    forgetLoading.value = false
  }
}

async function confirmForget(): Promise<void> {
  const preview = forgetPreview.value
  if (!preview) {
    // 防御：正常路径不可能（门开着必有预览数据）；静默 return 会把故障表现成
    // 「点了确认没任何反应」——用户报告过的症状，必须显式报错而不是吞掉。
    message.error(t('snapshot.forget.previewLost'))
    return
  }
  forgetExecuting.value = true
  try {
    // params 为 E21 响应回显（服务端保证与预览同源），原样透传保证「预览与实际结果一致」
    const job = await createJob('forget', { params: preview.params })
    message.success(t('snapshot.forget.submitted'))
    forgetPreview.value = null
    // forget 是**异步作业**：留在快照页列表不会自己变（用户会以为没生效）。
    // 复用 A6 既有模式跳任务页 `?job=<id>`（jobs 页按 query 自动开日志抽屉），
    // 让「是否真的删了 / 失败原因」立刻可见。
    void router.push({ name: 'jobs', query: { job: job.id } })
  } catch (error) {
    if (isAppError(error)) {
      message.error(error.message)
    } else {
      message.error(t('errors.UNKNOWN'))
    }
  } finally {
    forgetExecuting.value = false
  }
}

// ---------------------------------------------------------------- R-016 独立回收（restic prune）
// 补漏 forget 未勾选 --prune 的遗留空间：预览（--dry-run 只读）→ 确认门 → 提交 prune 作业。

const prunePreview = ref<PrunePreviewResponse | null>(null)
const pruneShow = ref(false)
const pruneLoading = ref(false)
const pruneExecuting = ref(false)

async function runPrunePreview(): Promise<void> {
  pruneLoading.value = true
  try {
    prunePreview.value = await previewPrune()
    pruneShow.value = true
  } catch (error) {
    if (!isAppError(error)) {
      message.error(t('errors.UNKNOWN'))
    }
  } finally {
    pruneLoading.value = false
  }
}

async function confirmPrune(): Promise<void> {
  pruneExecuting.value = true
  try {
    // prune 无 tag/keep 概念，params 恒空；异步作业同样跳任务页跟踪（与 forget 同口径）
    const job = await createJob('prune', {})
    message.success(t('snapshot.prune.submitted'))
    prunePreview.value = null
    void router.push({ name: 'jobs', query: { job: job.id } })
  } catch (error) {
    if (isAppError(error)) {
      message.error(error.message)
    } else {
      message.error(t('errors.UNKNOWN'))
    }
  } finally {
    pruneExecuting.value = false
  }
}

// ---------------------------------------------------------------- A3 快照版本标签（restic tag --add/--remove）
const tagAddText = ref('')
const tagRemoveText = ref('')
const tagSnapshotIdsText = ref('')
const tagApplying = ref(false)
const tagResultText = ref<string | null>(null)
/** AC5：改标签会生成新快照对象，原→新 id 映射必须回显（否则用户不知旧 id 已失效）。 */
const tagChanged = ref<TagChanged[]>([])

/** 逗号/中文逗号分隔 → 去空白去空。 */
function splitTags(text: string): string[] {
  return text
    .split(/[,，]/)
    .map((item) => item.trim())
    .filter((item) => item !== '')
}

/** 当前分组下的批量打标签作用范围（ids 留空时生效）：
 *  - task 维度且选中具体任务 → tag_filter=[activeTab]；
 *  - host 维度且选中具体主机 → host=activeTab；
 *  - 「无任务标签」专位 / 无选中 → 无范围（服务端无法表达"不含 task-*"，不得假装可批量）。 */
const tagScopeTag = computed(() =>
  groupBy.value === 'task' && activeTab.value && activeTab.value !== NO_TASK_TAG_TAB ? activeTab.value : null,
)
const tagScopeHost = computed(() =>
  groupBy.value === 'host' && activeTab.value ? activeTab.value : null,
)

/** 打标签卡片可见的作用范围提示：让用户明确批量操作会命中哪些数据。 */
const tagScopeText = computed(() => {
  if (tagScopeHost.value) {
    return t('snapshot.tag.scopeHost', { name: tagScopeHost.value })
  }
  if (tagScopeTag.value) {
    const name = taskItems.value.find((item) => item.tag === tagScopeTag.value)?.name ?? tagScopeTag.value
    return t('snapshot.tag.scopeTask', { name })
  }
  return t('snapshot.tag.scopeNone')
})

async function applyTag(): Promise<void> {
  const add = splitTags(tagAddText.value)
  const remove = splitTags(tagRemoveText.value)
  if (add.length === 0 && remove.length === 0) {
    message.warning(t('snapshot.tag.needTag'))
    return
  }
  const ids = splitTags(tagSnapshotIdsText.value)
  // 作用范围口径：有 ID 时由 ID 决定；ID 留空时只能落到当前分组选中的具体值上。
  // 无任务标签专位 / 无选中 = 没有可表达的作用范围 → 不发请求（restic 无"不含 task-*"）。
  const scopeTag = ids.length === 0 ? tagScopeTag.value : null
  const scopeHost = ids.length === 0 ? tagScopeHost.value : null
  if (ids.length === 0 && !scopeTag && !scopeHost) {
    message.warning(t('snapshot.tag.needTarget'))
    return
  }
  tagApplying.value = true
  tagResultText.value = null
  tagChanged.value = []
  try {
    const resp: TagSnapshotsResponse = await tagSnapshots({
      snapshot_ids: ids,
      add,
      remove,
      tag_filter: scopeTag ? [scopeTag] : null,
      host: scopeHost,
    })
    tagResultText.value = t('snapshot.tag.success', { n: resp.changed_count })
    tagChanged.value = resp.changed
    message.success(tagResultText.value)
    void snapshotsQuery.refetch() // 刷新快照列表（标签已变）
  } catch (error) {
    if (!isAppError(error)) {
      message.error(t('errors.UNKNOWN'))
    }
  } finally {
    tagApplying.value = false
  }
}
</script>

<template>
  <n-space vertical :size="16">
    <!-- 加载失败：无数据时由卡片内「原因 + 重试」承担；仅有旧数据时在这里提示，
         两处条件互斥，避免同一错误文案同屏出现两次。 -->
    <n-alert v-if="errorText && snapshots.length > 0" type="error" :show-icon="false">{{ errorText }}</n-alert>

    <n-card :title="t('nav.snapshots')" size="small" class="snapshots__card">
      <!-- 2026-10-28：原「恢复入口页」删除后，它的两张备选卡（从配置恢复 / 从其他仓库恢复）
           收敛为本页顶部的两个轻量入口——不再单独占一页。
           2026-11-26：分组类型控件并入同一行（两入口 → 类型框 → 重置 → 当前类型文案），
           flex + wrap 保证窄屏换行不重叠；选中类型即生效，无「应用筛选」按钮。 -->
      <template #header-extra>
        <div class="snapshots__header-extra">
          <n-button size="tiny" quaternary @click="goSettingsSiteBackup">
            <template #icon>
              <n-icon :size="14"><IconUpload /></n-icon>
            </template>
            {{ t('snap.fromConfig') }}
          </n-button>
          <n-button size="tiny" quaternary @click="goRepo">
            <template #icon>
              <n-icon :size="14"><IconServer /></n-icon>
            </template>
            {{ t('snap.fromOtherRepo') }}
          </n-button>
          <n-select
            :value="groupBy"
            :options="groupTypeOptions"
            size="tiny"
            class="snapshots__group-type"
            :aria-label="t('snapshot.groupType')"
            @update:value="onGroupTypeChange"
          />
          <n-button size="tiny" secondary @click="resetGroupType">{{ t('common.reset') }}</n-button>
          <n-text depth="2" class="snapshots__current-group">{{ currentGroupTypeText }}</n-text>
        </div>
      </template>
      <!-- 归档仓库只读视图提示（删除保护方案 D13）：`?repo=<id>` 进来的场景。
           放在卡片内而非 n-space 直接子节点——n-space 展平子节点按索引发 key，
           多一个条件兄弟会让索引相撞（本项目既有纪律）。 -->
      <n-alert v-if="repoOverride" type="warning" :show-icon="false" style="margin-bottom: 12px">
        {{ t('snap.archivedView', { id: repoOverride }) }}
      </n-alert>
      <!-- 分组 Tab：维度由 header 的分组类型决定（task → 任务名 / host → 主机），
           复用共用 SegmentedTabs（顶部分段 + 单面板范式，选中态由 aria-pressed 表达）。
           具体过滤值由 activeTab 承载，页面只有这一个筛选值。 -->
      <div class="snapshots__tabs">
        <SegmentedTabs
          v-if="tabItems.length > 0"
          :items="tabItems"
          :model-value="activeTab"
          :aria-label="t('snapshot.taskTabsAria')"
          @update:model-value="onTabChange"
        />
        <n-text v-else depth="3" class="snapshots__tabs-empty">{{ t('snapshot.taskTabsEmpty') }}</n-text>
      </div>
      <n-text v-if="activeTab === NO_TASK_TAG_TAB" depth="3" class="snapshots__no-tag-hint">
        {{ t('snapshot.noTaskTagHint') }}
      </n-text>

      <n-space vertical :size="12" class="snapshots__filter">
        <n-text v-if="groupHeaderText" depth="2" class="snapshots__group">
          {{ groupHeaderText }}
        </n-text>
      </n-space>

      <!-- 加载失败（无数据）：卡片内同时给原因与重试出口；有旧数据时改由顶部 n-alert
           提示，两处条件互斥，同一错误只出现一次。 -->
      <n-alert v-if="errorText && snapshots.length === 0" type="error" :show-icon="false" class="snapshots__list-error">
        <n-space align="center" :size="8">
          <n-text>{{ t('dashboard.loadFailed', { message: errorText }) }}</n-text>
          <n-button size="tiny" secondary @click="() => snapshotsQuery.refetch()">{{ t('common.retry') }}</n-button>
        </n-space>
      </n-alert>
      <n-alert v-else-if="!snapshotsQuery.isLoading.value && snapshots.length === 0 && !errorText" type="default" :show-icon="false">
        <n-empty
          :description="activeTab === NO_TASK_TAG_TAB ? t('snapshot.noTaskTagEmpty') : t('snap.empty')"
        />
      </n-alert>
      <template v-else>
        <n-data-table
          size="small"
          :scroll-x="940"
          :columns="columns"
          :data="snapshots"
          :loading="snapshotsQuery.isFetching.value"
          :row-key="(row: SnapshotOut) => row.id"
        />
        <n-space justify="end" class="snapshots__pager">
          <n-pagination
            :page="page"
            :page-size="pageSize"
            :item-count="total"
            :disabled="snapshotsQuery.isFetching.value"
            show-size-picker
            :page-sizes="pageSizeOptions"
            @update:page="(value: number) => (page = value)"
            @update:page-size="onPageSizeChange"
          >
            <template #prefix>{{ t('common.totalCount', { n: total }) }}</template>
          </n-pagination>
        </n-space>
      </template>
    </n-card>

    <!-- E21 forget 预览-确认流（R-016）：预览只读，实际裁剪必须过三重确认门 -->
    <n-card :title="t('snapshot.forget.title')" size="small">
      <template #header-extra>
        <n-text depth="3" class="snapshots__forget-note">{{ t('snapshot.forget.note') }}</n-text>
      </template>
      <n-space vertical :size="12">
        <n-alert type="warning" :show-icon="false">{{ t('snapshot.forget.desc') }}</n-alert>
        <n-space align="center" :size="8" class="snapshots__forget-form">
          <n-select
            v-model:value="forgetTag"
            :options="tagOptions.filter((option) => option.value !== '')"
            size="small"
            class="snapshots__forget-tag"
            :placeholder="t('snapshot.forget.tagPlaceholder')"
          />
          <!-- 分组维度：restic 按**组**应用 keep-*，不是按仓库。要「整个仓库只留 N 个」
               必须选「不分组」；默认分组下每个 host×paths×tags 组合各留 N 个。 -->
          <n-select
            v-model:value="forgetGroupBy"
            :options="forgetGroupByOptions"
            size="small"
            class="snapshots__forget-group"
            :aria-label="t('snapshot.forget.groupByLabel')"
          />
          <n-input-number
            v-model:value="forgetKeepLast"
            size="small"
            :min="0"
            class="snapshots__forget-num"
            :placeholder="t('snapshot.forget.keepLast')"
          />
          <n-input-number
            v-model:value="forgetKeepDaily"
            size="small"
            :min="0"
            class="snapshots__forget-num"
            :placeholder="t('snapshot.forget.keepDaily')"
          />
          <n-input-number
            v-model:value="forgetKeepWeekly"
            size="small"
            :min="0"
            class="snapshots__forget-num"
            :placeholder="t('snapshot.forget.keepWeekly')"
          />
          <n-input-number
            v-model:value="forgetKeepMonthly"
            size="small"
            :min="0"
            class="snapshots__forget-num"
            :placeholder="t('snapshot.forget.keepMonthly')"
          />
          <!-- A2：时长档（restic duration）与标签档（--keep-tag，逗号分隔） -->
          <n-input
            v-model:value="forgetKeepWithin"
            size="small"
            class="snapshots__forget-num"
            :placeholder="t('snapshot.forget.keepWithin')"
          />
          <n-input
            v-model:value="forgetKeepTagsText"
            size="small"
            class="snapshots__forget-num"
            :placeholder="t('snapshot.forget.keepTags')"
          />
          <n-space align="center" :size="8" :wrap="false">
            <n-switch v-model:value="forgetPrune" size="small" :aria-label="t('snapshot.forget.prune')" />
            <n-text depth="2" class="snapshots__forget-note">{{ t('snapshot.forget.prune') }}</n-text>
          </n-space>
          <n-text depth="3" class="snapshots__forget-note">{{ t('snapshot.forget.pruneHint') }}</n-text>
        </n-space>
        <!-- 预览按钮挪到独立行，与回收空间（prune）卡片同构（用户 2026-10-25 指令） -->
        <n-space align="center" :size="8">
          <n-button
            size="small"
            type="warning"
            secondary
            :loading="forgetLoading"
            :disabled="!forgetReady"
            @click="runForgetPreview"
          >
            <template #icon>
              <n-icon :size="16"><IconSearch /></n-icon>
            </template>
            {{ t('snapshot.forget.preview') }}
          </n-button>
          <n-text depth="3" class="snapshots__forget-note">{{ t('snapshot.forget.previewHint') }}</n-text>
        </n-space>
        <n-text v-if="!forgetReady" depth="3" class="snapshots__forget-note">
          {{ t('snapshot.forget.needKeep') }}
        </n-text>
        <!-- 分组维度口径说明：三档下拉只给合法取值（拼装层只防注入、不校验维度
             合法性，自由输入非法维度会迟到 restic 500）。 -->
        <n-text depth="3" class="snapshots__forget-note">
          {{ t('snapshot.forget.groupByHint') }}
        </n-text>
      </n-space>
    </n-card>

    <!-- R-016 独立回收（restic prune）：补漏 forget 未勾选 --prune 的遗留空间。
         preview（--dry-run 只读）→ 确认门 → 提交 prune 异步作业（跳任务页跟踪）。 -->
    <n-card :title="t('snapshot.prune.title')" size="small">
      <template #header-extra>
        <n-text depth="3" class="snapshots__prune-note">{{ t('snapshot.prune.note') }}</n-text>
      </template>
      <n-space vertical :size="12">
        <n-alert type="warning" :show-icon="false">{{ t('snapshot.prune.desc') }}</n-alert>
        <n-space align="center" :size="8">
          <n-button
            size="small"
            type="warning"
            secondary
            :loading="pruneLoading"
            @click="runPrunePreview"
          >
            <template #icon>
              <n-icon :size="16"><IconSearch /></n-icon>
            </template>
            {{ t('snapshot.prune.preview') }}
          </n-button>
          <n-text depth="3" class="snapshots__prune-note">{{ t('snapshot.prune.previewHint') }}</n-text>
        </n-space>
      </n-space>
    </n-card>

    <!-- A3 快照版本标签：restic tag --add/--remove（打/去标签） -->
    <n-card :title="t('snapshot.tag.title')" size="small">
      <template #header-extra>
        <n-text depth="3" class="snapshots__tag-note">{{ t('snapshot.tag.note') }}</n-text>
      </template>
      <n-space vertical :size="12">
        <n-alert type="info" :show-icon="false">{{ t('snapshot.tag.desc') }}</n-alert>
        <n-space align="center" :size="8" :wrap="false" class="snapshots__tag-form">
          <n-input
            v-model:value="tagAddText"
            size="small"
            clearable
            class="snapshots__tag-input"
            :placeholder="t('snapshot.tag.addPlaceholder')"
          />
          <n-input
            v-model:value="tagRemoveText"
            size="small"
            clearable
            class="snapshots__tag-input"
            :placeholder="t('snapshot.tag.removePlaceholder')"
          />
          <n-input
            v-model:value="tagSnapshotIdsText"
            size="small"
            class="snapshots__tag-input"
            :placeholder="t('snapshot.tag.idsPlaceholder')"
          />
          <n-button
            size="small"
            type="primary"
            secondary
            :loading="tagApplying"
            :disabled="tagApplying"
            @click="applyTag"
          >
            <template #icon>
              <n-icon :size="16"><IconEdit /></n-icon>
            </template>
            {{ t('snapshot.tag.apply') }}
          </n-button>
        </n-space>
        <n-text depth="3" class="snapshots__tag-note">{{ t('snapshot.tag.targetHint') }}</n-text>
        <!-- 作用范围可见化：显示当前分组 + Tab 命中范围，未指定时明示需填 ID。 -->
        <n-text depth="2" class="snapshots__tag-scope">
          {{ t('snapshot.tag.scopeHint', { scope: tagScopeText }) }}
        </n-text>
        <n-alert v-if="tagResultText" type="success" :show-icon="false">{{ tagResultText }}</n-alert>
        <!-- AC5：新旧 id 映射回显（改标签生成新快照对象，旧 id 立即失效） -->
        <n-space v-if="tagChanged.length > 0" vertical :size="4" class="snapshots__tag-changed">
          <n-text depth="2">{{ t('snapshot.tag.changedTitle') }}</n-text>
          <div v-for="pair in tagChanged" :key="pair.old_snapshot_id" class="snapshots__tag-pair">
            {{ pair.old_snapshot_id.slice(0, 8) }} → {{ pair.new_snapshot_id.slice(0, 8) }}
          </div>
        </n-space>
      </n-space>
    </n-card>

    <ConfirmGate
      v-model:show="forgetShow"
      :title="t('snapshot.forget.gateTitle')"
      keyword="FORGET"
      :description="t('snapshot.forget.gateDesc')"
      :loading="forgetExecuting"
      :confirm-label="t('snapshot.forget.confirmLabel')"
      @confirm="confirmForget"
    >
      <template #preview>
        <n-space vertical :size="8">
          <n-text>
            {{ t('snapshot.forget.summary', {
              n: forgetPreview?.remove_count ?? 0,
              m: forgetPreview?.keep_count ?? 0,
              g: forgetPreview?.group_count ?? 0,
            }) }}
          </n-text>
          <n-alert v-if="forgetPreview?.truncated" type="warning" :show-icon="false">
            {{ t('snapshot.forget.truncated') }}
          </n-alert>
          <template v-if="(forgetPreview?.remove_count ?? 0) === 0">
            <n-empty :description="t('snapshot.forget.nothing')" />
          </template>
          <template v-else>
            <n-data-table
              size="small"
              :scroll-x="560"
              :columns="removeColumns"
              :data="forgetPreview?.remove ?? []"
              :max-height="260"
              :row-key="(row: ForgetPreviewSnapshot) => row.id"
            />
          </template>
        </n-space>
      </template>
    </ConfirmGate>

    <!-- R-016 独立回收确认门（preview 只读 → keyword 确认 → 提交 prune 作业） -->
    <ConfirmGate
      v-model:show="pruneShow"
      :title="t('snapshot.prune.gateTitle')"
      keyword="PRUNE"
      :description="t('snapshot.prune.gateDesc')"
      :loading="pruneExecuting"
      :confirm-label="t('snapshot.prune.confirmLabel')"
      @confirm="confirmPrune"
    >
      <template #preview>
        <n-space vertical :size="8">
          <n-alert v-if="prunePreview?.clean" type="success" :show-icon="false">
            {{ t('snapshot.prune.clean') }}
          </n-alert>
          <n-alert v-else type="warning" :show-icon="false">
            {{ t('snapshot.prune.summary', {
              packs: prunePreview?.would_remove_packs ?? 0,
              freed: prunePreview?.freed_text ?? '—',
            }) }}
          </n-alert>
          <n-collapse v-if="(prunePreview?.lines ?? []).length > 0">
            <n-collapse-item :title="t('snapshot.prune.rawTitle')" name="raw">
              <pre class="snapshots__prune-raw">{{ (prunePreview?.lines ?? []).join('\n') }}</pre>
            </n-collapse-item>
          </n-collapse>
        </n-space>
      </template>
    </ConfirmGate>

    <!-- 文件树抽屉：懒加载 + 虚拟滚动 + 游标只透传 -->
    <n-drawer v-model:show="treeShow" :width="720" placement="right">
      <n-drawer-content :title="`${t('snap.filesTitle')} ${activeSnapshot?.id.slice(0, 8) ?? ''}`" closable>
        <n-space vertical :size="12">
          <n-alert v-if="treeTruncated" type="warning" :show-icon="false">
            {{ t('snap.filesTruncated') }}
          </n-alert>
          <n-space align="center" justify="space-between">
            <n-text depth="3">{{ activeSnapshot?.paths.join(', ') }}</n-text>
            <n-button size="small" secondary type="primary" @click="restoreActiveSnapshot">
              <template #icon>
                <n-icon :size="16"><IconRestore /></n-icon>
              </template>
              {{ t('snap.restoreThis') }}
            </n-button>
          </n-space>
          <VirtualTree v-if="treeShow" root-path="/" :load-children="treeLoader" :height="520" />
        </n-space>
      </n-drawer-content>
    </n-drawer>

    <!-- 恢复流程抽屉：三步流程组件（选文件 → 恢复选项 → 执行与结果）复用原独立页的全部实现。
         入口 = 列表行内「恢复」/ 文件树抽屉「恢复此快照」/ 深链 `?restore=<id>`（旧 `/restore*` 转址落点）。
         `v-if="restoreShow"` 让每次打开都重建面板：预选快照与步骤从 1 开始（关闭即弃状态）。 -->
    <n-drawer
      :show="restoreShow"
      :width="restoreDrawerWidth"
      placement="right"
      @update:show="onRestoreShowUpdate"
    >
      <n-drawer-content
        class="snap-restore-drawer"
        :title="t('snap.restoreDrawerTitle', { id: (restoreSeedId ?? '').slice(0, 8) })"
        closable
      >
        <RestorePanel
          v-if="restoreShow"
          ref="restorePanelRef"
          :initial-snapshot-id="restoreSeedId"
          @close="requestCloseRestore"
        />
      </n-drawer-content>
    </n-drawer>
  </n-space>
</template>

<style scoped>
.snapshots__pager {
  margin-top: 12px;
}

.snapshots__filter {
  margin-bottom: 4px;
}

/* 卡片标题行：标题不被右侧控件挤压（窄屏下曾把「快照管理」压成竖排单字），
   右侧控件组超宽时整体换到下一行。 */
.snapshots__card :deep(.n-card-header) {
  flex-wrap: wrap;
  row-gap: 8px;
}

.snapshots__card :deep(.n-card-header__main) {
  flex-shrink: 0;
}

/* 卡片标题行右侧控件组：两入口按钮 → 分组类型框 → 重置 → 当前类型文案。
   允许换行（窄屏不挤压重叠），整体右对齐；gap 统一 8px。 */
.snapshots__header-extra {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  flex-wrap: wrap;
  gap: 8px;
  flex: 1 1 auto;
  min-width: 0;
  max-width: 100%;
}

/* 窄屏：控件组独占一行（flex-basis 100% 触发 .n-card-header 的 wrap），
   标题保持横排显示。 */
@media (max-width: 720px) {
  .snapshots__header-extra {
    flex-basis: 100%;
    justify-content: flex-start;
  }
}

/* 固定宽度而非 max-width：flex 容器里没有 min-width 时 max-width 会被同行按钮挤成 0 宽
   （本项目快照页首版实证，两个页面各踩过一次）。 */
.snapshots__group-type {
  width: 150px;
}

.snapshots__current-group {
  font-size: 12px;
  white-space: nowrap;
}

.snapshots__group {
  font-size: 12px;
}

/* 分组 Tab：与筛选器拉开一档间距；无 Tab / 无标签视图的辅助文案弱化显示。 */
.snapshots__tabs {
  margin-bottom: 12px;
}

.snapshots__tabs-empty,
.snapshots__no-tag-hint {
  font-size: 12px;
}

.snapshots__no-tag-hint {
  display: block;
  margin-bottom: 8px;
}

.snapshots__list-error {
  margin-bottom: 12px;
}

.snapshots__forget-form {
  flex-wrap: wrap;
}

.snapshots__forget-tag {
  min-width: 220px;
}

.snapshots__forget-num {
  width: 150px;
}

/* 分组档位标签较长（「默认分组（主机 + 路径 + 标签）」），150px 会截断成「主机...」 */
.snapshots__forget-group {
  width: 240px;
}

.snapshots__forget-note {
  font-size: 12px;
}

/* A3 作用范围提示：加一点强调，避免用户在批量打标签前忽略命中范围。 */
.snapshots__tag-scope {
  display: block;
  font-size: 12px;
  padding: 6px 10px;
  background: #f8fafc;
  border: 1px solid #e5e7eb;
  border-radius: 6px;
}

/* A3 新旧 id 映射：等宽对齐（tokens.ts fontFamilyMono 经全局变量），
   批量打标签时列表可能很长 → 夹高度内部滚动，不撑破卡片。 */
.snapshots__tag-changed {
  max-height: 160px;
  overflow-y: auto;
}

.snapshots__tag-pair {
  font-family: var(--font-family-mono);
  font-size: 12px;
}

/* R-016 prune 原始输出：等宽 + 限高滚动，避免长输出撑破确认门 */
.snapshots__prune-raw {
  font-family: var(--font-family-mono);
  font-size: 12px;
  margin: 0;
  max-height: 220px;
  overflow: auto;
  white-space: pre-wrap;
  word-break: break-all;
}
</style>
