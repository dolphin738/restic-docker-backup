/**
 * 快照浏览页行为回归（真挂载 + API 全 mock）。
 *
 * 存在理由：本页此前**零前端 spec**（`page-render-smoke` 只覆盖 dashboard/repo），
 * 而下列缺陷全部是「挂载后才暴露」的运行时行为：
 *   ① 切筛选必须回到第 1 页（否则深页切筛选 → 旧 offset 命中不足 → 空列表误导）；
 *   ② tag 下拉不得自噬（历史 tag 累积归并，筛选后不能消失，否则切不回去）；
 *   ③ A3 打/去标签必须回显新旧 id 映射（PRD US-E2 AC5，改标签会生成新快照对象）；
 *   ④ E18 输出上限截断必须明示（否则用户以为看全了）；
 *   ⑤ size 走 utils/format 单一口径（不裸显字节数）+ 文件树行末 size/mtime 元信息。
 *
 * DOM 查询纪律：文件树抽屉由 naive `n-drawer` teleport 到 body，故抽屉内断言
 * 一律走 `document.body`（每个用例结束 unmount，避免跨用例残留）。
 */

import { flushPromises } from '@vue/test-utils'
import { NButton, NInput, NInputNumber, NPagination, NSelect } from 'naive-ui'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { listSnapshots, previewForget, tagSnapshots } from '@/api/snapshots'
import { getBackupTask } from '@/api/backupTasks'
import { createJob } from '@/api/jobs'
import { previewPrune } from '@/api/prune'
import ConfirmGate from '@/components/ConfirmGate.vue'
import SegmentedTabs from '@/components/dashboard/SegmentedTabs.vue'
import SnapshotsPage from '@/pages/snapshots/index.vue'
import { i18n } from '@/i18n'
import { mountPageWithProviders } from '@/test-utils/mount'

/** 可变 mock 数据 + 调用记录（vi.hoisted：工厂 hoist 后仍可被测试改写）。 */
const mocks = vi.hoisted(() => ({
  tasks: [] as Array<{ id: number; name: string; tag: string; snapshot_count?: number | null }>,
  /** 快照列表响应；`total` 决定分页器页数。 */
  snapshots: { items: [] as Array<Record<string, unknown>>, total: 0 },
  /** E17 调用记录（断言 offset 是否被正确重置）。 */
  listCalls: [] as Array<{ limit: number; offset: number; tag?: string; host?: string; all?: boolean }>,
  /** E18 文件页响应。 */
  files: {
    snapshot_id: 'snap1',
    path: '/',
    items: [] as Array<Record<string, unknown>>,
    next_cursor: null as string | null,
    truncated: false,
  },
  tagResult: {
    changed_count: 0,
    changed: [] as Array<{ old_snapshot_id: string; new_snapshot_id: string }>,
    truncated: false,
  },
}))

vi.mock('@/api/backupTasks', () => ({
  listBackupTasks: vi.fn(async () => ({ items: mocks.tasks, total: mocks.tasks.length })),
  getBackupTask: vi.fn(async (id: number) => ({
    id,
    name: 't',
    tag: `task-${id}`,
    keep_daily: null,
    keep_weekly: null,
    keep_monthly: null,
    keep_within: '',
    keep_tags: [],
  })),
}))

vi.mock('@/api/snapshots', () => ({
  listSnapshots: vi.fn(
    async (limit: number, offset: number, tag?: string, host?: string, _repo?: string, all?: boolean) => {
      mocks.listCalls.push({ limit, offset, tag, host, all })
      return mocks.snapshots
    },
  ),
  listSnapshotFiles: vi.fn(async () => mocks.files),
  previewForget: vi.fn(async () => ({
    remove: [],
    remove_count: 0,
    keep_count: 0,
    group_count: 0,
    params: {},
    truncated: false,
  })),
  tagSnapshots: vi.fn(async () => mocks.tagResult),
}))

vi.mock('@/api/jobs', () => ({
  createJob: vi.fn(async () => ({ id: 'job-1' })),
}))

vi.mock('@/api/prune', () => ({
  previewPrune: vi.fn(async () => ({
    would_remove_packs: 3,
    freed_bytes: 1024 * 1024 * 100,
    freed_text: '100 MiB',
    clean: false,
    lines: ['will delete 3 packs', 'total prune: 100 blobs / 100 MiB'],
  })),
}))

/** E34b 任务详情最小形（只填 forget 回填读到的字段）。
 *  刻意不补全 BackupTask 的 30+ 字段：本页只读这五个，补全会掩盖真实依赖面。 */
function stubTaskDetail(over: Record<string, unknown> = {}): void {
  const detail = {
    id: 1,
    name: 't',
    tag: 'task-1',
    keep_daily: null,
    keep_weekly: null,
    keep_monthly: null,
    keep_within: '',
    keep_tags: [] as string[],
    ...over,
  }
  vi.mocked(getBackupTask).mockImplementation((async () => detail) as never)
}

function snapshot(over: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    id: 'snap1',
    time: '2026-10-20T10:00:00Z',
    host: 'nas',
    tags: [] as string[],
    paths: ['/etc'],
    size: null,
    ...over,
  }
}

/** 最近一次挂载所用的 router（断言页内跳转结果，如 forget 提交后 `?job=`）。 */
let lastRouter: ReturnType<typeof createRouter> | null = null

function createSnapshotsRouter() {
  return createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/snapshots', name: 'snapshots', component: SnapshotsPage },
      // 2026-10-28：`/restore` 已并入本页（原独立向导路由删除），此处不再设同名路由
      { path: '/jobs', name: 'jobs', component: { template: '<div />' } },
    ],
  })
}

function mountPage() {
  const router = createSnapshotsRouter()
  lastRouter = router
  return mountPageWithProviders({ component: SnapshotsPage, router }).wrapper
}

/** 带初始 query 的挂载：必须先 navigate 再 mount，setup 才能读到 route.query。 */
async function mountPageAt(path: string) {
  const router = createSnapshotsRouter()
  lastRouter = router
  await router.push(path)
  await router.isReady()
  return mountPageWithProviders({ component: SnapshotsPage, router }).wrapper
}

/** 分组类型下拉（页面唯一筛选控件；按 aria-label 定位，不依赖 NSelect 索引）。 */
function groupTypeSelect(w: ReturnType<typeof mountPage>) {
  const select = w
    .findAllComponents(NSelect)
    .find((item) => item.classes().includes('snapshots__group-type'))
  expect(select).toBeTruthy()
  return select!
}

/** 选择分组类型：onchange 立即生效，无「应用筛选」按钮。 */
async function changeGroupType(w: ReturnType<typeof mountPage>, value: 'task' | 'host') {
  groupTypeSelect(w).vm.$emit('update:value', value)
  await flushPromises()
}

/** forget 卡片的标签下拉（按 placeholder 定位，避免索引漂移）。 */
function forgetTagSelect(w: ReturnType<typeof mountPage>) {
  const select = w.findAllComponents(NSelect).find((item) => item.props('placeholder') === '选择要清理的标签')
  expect(select).toBeTruthy()
  return select!
}

/** forget 卡片的分组维度下拉（按 aria-label 定位）。 */
function forgetGroupSelect(w: ReturnType<typeof mountPage>) {
  const select = w
    .findAllComponents(NSelect)
    .find((item) => item.classes().includes('snapshots__forget-group'))
  expect(select).toBeTruthy()
  return select!
}

/** 取 SegmentedTabs 内的按钮（复用共用组件自身，避免按全页 NButton 索引猜测）。 */
function tabButtons(w: ReturnType<typeof mountPage>) {
  return w.findComponent(SegmentedTabs).findAllComponents(NButton)
}

/** 找一个按钮组件（按可见文案匹配）。 */
function buttonByText(w: ReturnType<typeof mountPage>, text: string) {
  return w.findAllComponents(NButton).find((btn) => btn.text().includes(text))
}

/** 精确匹配按钮文案（避免前缀误命中）。 */
function buttonExact(w: ReturnType<typeof mountPage>, text: string) {
  return w.findAllComponents(NButton).find((btn) => btn.text().trim() === text)
}

/** 在「快照标签」卡填一个要添加的标签并点「应用」（走组件 update:value，
 *  naive Input 内部输入链在 VTU 下不回传 v-model）。 */
async function submitTagAdd(w: ReturnType<typeof mountPage>, tag: string) {
  const addInput = w
    .findAllComponents(NInput)
    .find((input) => input.props('placeholder') === '添加标签（逗号分隔）')
  expect(addInput).toBeTruthy()
  await addInput!.vm.$emit('update:value', tag)
  await flushPromises()
  const apply = buttonExact(w, '应用')
  expect(apply).toBeTruthy()
  await apply!.find('button').trigger('click')
  await flushPromises()
}


beforeEach(() => {
  i18n.global.locale.value = 'zh-CN'
  mocks.tasks = []
  mocks.snapshots = { items: [], total: 0 }
  mocks.listCalls = []
  mocks.files = {
    snapshot_id: 'snap1',
    path: '/',
    items: [],
    next_cursor: null,
    truncated: false,
  }
  mocks.tagResult = { changed_count: 0, changed: [], truncated: false }
})

afterEach(() => {
  document.body.innerHTML = ''
})

describe('快照浏览页：分组类型与分页', () => {
  it('深页切 Tab 后回到第 1 页（不得沿用旧 offset）', async () => {
    mocks.tasks = [
      { id: 1, name: '日报备份', tag: 'task-1' },
      { id: 2, name: '照片备份', tag: 'task-2' },
    ]
    mocks.snapshots = {
      items: [snapshot({ id: 's1', tags: ['task-1'] }), snapshot({ id: 's2', tags: ['task-2'] })],
      total: 45,
    }
    const w = mountPage()
    await flushPromises()

    // 翻到第 2 页：默认每页 5，offset 应为 5
    w.findComponent(NPagination).vm.$emit('update:page', 2)
    await flushPromises()
    expect(mocks.listCalls.at(-1)?.offset).toBe(5)

    // 切第二个 Tab：offset 必须回到 0
    await tabButtons(w)[1].trigger('click')
    await flushPromises()
    expect(mocks.listCalls.at(-1)?.offset).toBe(0)
    expect(mocks.listCalls.at(-1)?.tag).toBe('task-2')
    w.unmount()
  })

  it('选择分组类型立即生效（无「应用筛选」按钮）：切 host 维度即按第一个主机查询', async () => {
    mocks.snapshots = {
      items: [snapshot({ id: 's1', host: 'nas-a' }), snapshot({ id: 's2', host: 'nas-b' })],
      total: 2,
    }
    const w = mountPage()
    await flushPromises()
    expect(buttonExact(w, '应用筛选')).toBeUndefined()
    const before = mocks.listCalls.length

    await changeGroupType(w, 'host')
    expect(mocks.listCalls.length).toBeGreaterThan(before)
    expect(mocks.listCalls.at(-1)?.host).toBe('nas-a')
    expect(mocks.listCalls.at(-1)?.tag).toBeUndefined()
    w.unmount()
  })

  it('历史遗留 tag 在切换 Tab / 维度后仍留在 forget 下拉里（不得随结果缩水）', async () => {
    mocks.snapshots = {
      items: [snapshot({ id: 's1', host: 'nas-a', tags: ['legacy-a'] }), snapshot({ id: 's2', host: 'nas-b', tags: ['legacy-b'] })],
      total: 2,
    }
    const w = mountPage()
    await flushPromises()

    const values = () => (forgetTagSelect(w).props('options') as Array<{ value: string }>).map((o) => o.value)
    expect(values()).toContain('legacy-a')
    expect(values()).toContain('legacy-b')

    // 切 host 维度后本页只剩 nas-a（仅含 legacy-a），选项集合不得丢失 legacy-b
    mocks.snapshots = { items: [snapshot({ id: 's1', host: 'nas-a', tags: ['legacy-a'] })], total: 1 }
    await changeGroupType(w, 'host')
    expect(values()).toContain('legacy-b')
    w.unmount()
  })
})

describe('快照浏览页：主机维度 Tab', () => {
  it('主机 Tab 从 rawSnapshots 累积，切 Tab 后其它主机不消失', async () => {
    mocks.snapshots = {
      items: [snapshot({ id: 's1', host: 'nas-a' }), snapshot({ id: 's2', host: 'nas-b' })],
      total: 2,
    }
    const w = mountPage()
    await flushPromises()

    await changeGroupType(w, 'host')
    expect(tabButtons(w).map((btn) => btn.text())).toEqual(['nas-a', 'nas-b'])
    expect(tabButtons(w)[0].attributes('aria-pressed')).toBe('true')

    // 切到 nas-b：服务端只返回 nas-b，Tab 集合不得因此只剩 nas-b
    mocks.snapshots = { items: [snapshot({ id: 's2', host: 'nas-b' })], total: 1 }
    await tabButtons(w)[1].trigger('click')
    await flushPromises()
    expect(mocks.listCalls.at(-1)?.host).toBe('nas-b')
    expect(tabButtons(w).map((btn) => btn.text())).toEqual(['nas-a', 'nas-b'])
    expect(tabButtons(w)[1].attributes('aria-pressed')).toBe('true')
    w.unmount()
  })
})

describe('快照浏览页：A3 打/去标签回显', () => {
  it('回显新旧快照 id 映射（AC5）', async () => {
    // 默认任务名维度 + 第一个 Tab（task-1）就是合法作用范围
    mocks.snapshots = { items: [snapshot({ tags: ['task-1'] })], total: 1 }
    mocks.tagResult = {
      changed_count: 2,
      changed: [
        { old_snapshot_id: 'aaaaaaaabbbb', new_snapshot_id: 'cccccccdddd' },
        { old_snapshot_id: '111111112222', new_snapshot_id: '333333334444' },
      ],
      truncated: false,
    }
    const w = mountPage()
    await flushPromises()

    // 填「添加标签」：按 placeholder prop 精确定位（避开 forget 区同族输入框与索引猜测）。
    // 走组件 `update:value`——naive Input 的内部输入链在 VTU 下不回传 v-model（实证）。
    const addInput = w
      .findAllComponents(NInput)
      .find((input) => input.props('placeholder') === '添加标签（逗号分隔）')
    expect(addInput).toBeTruthy()
    await addInput!.vm.$emit('update:value', 'prod')
    await flushPromises()
    const apply = buttonExact(w, '应用')
    expect(apply).toBeTruthy()
    await apply!.find('button').trigger('click')
    await flushPromises()

    expect(tagSnapshots).toHaveBeenCalled()
    const text = w.text()
    expect(text).toContain('已更新 2 个快照的标签')
    expect(text).toContain('aaaaaaaa')
    expect(text).toContain('cccccccd')
    expect(text).toContain('11111111')
    w.unmount()
  })
})

describe('快照浏览页：文件树抽屉', () => {
  it('E18 输出被截断时明示提示', async () => {
    mocks.snapshots = { items: [snapshot()], total: 1 }
    mocks.files = {
      snapshot_id: 'snap1',
      path: '/',
      items: [],
      next_cursor: null,
      truncated: true,
    }
    const w = mountPage()
    await flushPromises()

    const browse = buttonByText(w, '浏览文件')
    expect(browse).toBeTruthy()
    await browse!.trigger('click')
    await flushPromises()

    expect(document.body.textContent).toContain('因输出上限被截断')
    w.unmount()
  })

  it('文件树行末展示 size 与 mtime 元信息（E18 已返回，不得丢弃）', async () => {
    mocks.snapshots = { items: [snapshot()], total: 1 }
    mocks.files = {
      snapshot_id: 'snap1',
      path: '/',
      items: [
        { name: 'nginx.conf', type: 'file', path: '/sources/etc/nginx.conf', display_path: '/etc/nginx.conf', size: 1024, mtime: '2026-10-20T10:00:00Z' },
      ],
      next_cursor: null,
      truncated: false,
    }
    const w = mountPage()
    await flushPromises()

    const browse = buttonByText(w, '浏览文件')
    await browse!.trigger('click')
    await flushPromises()

    const meta = document.body.querySelector('.vtree__meta')
    expect(meta).toBeTruthy()
    expect(meta?.textContent).toContain('1.0 KiB')
    w.unmount()
  })
})

// ---------------------------------------------------------------- R-016 独立回收（prune）

describe('快照浏览页：R-016 独立回收（prune）', () => {
  it('预览 → 显示待删 pack 数与释放量；确认门提交 prune 作业并跳任务页跟踪', async () => {
    mocks.snapshots = { items: [snapshot()], total: 1 }
    const w = mountPage()
    await flushPromises()

    const previewBtn = w.findAllComponents(NButton).find((btn) => btn.text().includes('预览可回收空间'))
    expect(previewBtn).toBeTruthy()
    await previewBtn!.trigger('click')
    await flushPromises()

    // 页面有两道 ConfirmGate（forget 在前、prune 在后），须按标题精准命中 prune 门
    const gate = w.findAllComponents(ConfirmGate).find((g) => (g.props('title') ?? '').includes('回收'))!
    expect(gate).toBeTruthy()
    // 预览摘要含待删 pack 数与释放量（modal teleport 到 body，须查 document.body）
    expect(document.body.textContent ?? '').toContain('100 MiB')

    // memory history 未 isReady 时 currentRoute 不一定同步，故用 push spy 断言去向（对齐 forget 测试）
    const push = vi.spyOn(lastRouter!, 'push')
    await gate.vm.$emit('confirm')
    await flushPromises()
    expect(vi.mocked(createJob).mock.calls.at(-1)?.[0]).toBe('prune')
    expect(push).toHaveBeenCalledWith(expect.objectContaining({ query: { job: 'job-1' } }))
    w.unmount()
  })

  it('仓库已干净（clean）时预览给绿色提示而非释放量', async () => {
    vi.mocked(previewPrune).mockResolvedValueOnce({
      would_remove_packs: 0,
      freed_bytes: null,
      freed_text: null,
      clean: true,
      lines: ['nothing to remove'],
    })
    mocks.snapshots = { items: [snapshot()], total: 1 }
    const w = mountPage()
    await flushPromises()

    const previewBtn = w.findAllComponents(NButton).find((btn) => btn.text().includes('预览可回收空间'))
    await previewBtn!.trigger('click')
    await flushPromises()

    // 预览摘要给绿色「仓库已干净」提示（modal teleport 到 body，须查 document.body）
    expect(document.body.textContent ?? '').toContain('仓库已干净')
    w.unmount()
  })
})

describe('快照浏览页：forget 提交后去向', () => {
  it('确认清理后跳任务页并带 ?job=<id>（异步作业去任务页看结果，不在快照页干等）', async () => {
    mocks.snapshots = { items: [snapshot()], total: 1 }
    const w = mountPage()
    await flushPromises()
    // 用 spy 断言跳转（memory history 未 isReady 时 currentRoute 不一定同步）
    const push = vi.spyOn(lastRouter!, 'push')

    // 走通预览门：选标签 + 填保留日档 + 点预览（previewForget mock 恒成功）
    forgetTagSelect(w).vm.$emit('update:value', 'task-1')
    w.findAllComponents(NInputNumber)[0].vm.$emit('update:value', 1)
    await flushPromises()
    const previewBtn = buttonByText(w, '预览将被清理的快照')
    expect(previewBtn).toBeTruthy()
    await previewBtn!.find('button').trigger('click')
    await flushPromises()

    // 确认门：直接 emit confirm（关键词门是 UI 层校验，本例只验提交后去向）
    await w.findComponent(ConfirmGate).vm.$emit('confirm')
    await flushPromises()

    expect(push).toHaveBeenCalledWith(expect.objectContaining({ query: { job: 'job-1' } }))
    w.unmount()
  })
})

describe('快照浏览页：A3 目标范围前置拦截', () => {
  it('ID 与筛选都空时不发请求（避免作用于仓库内全部快照）', async () => {
    mocks.snapshots = { items: [snapshot()], total: 1 }
    vi.mocked(tagSnapshots).mockClear()
    const w = mountPage()
    await flushPromises()

    const addInput = w
      .findAllComponents(NInput)
      .find((input) => input.props('placeholder') === '添加标签（逗号分隔）')
    await addInput!.vm.$emit('update:value', 'prod')
    await flushPromises()

    const apply = buttonExact(w, '应用')
    await apply!.find('button').trigger('click')
    await flushPromises()
    expect(tagSnapshots).not.toHaveBeenCalled()
    w.unmount()
  })
})

describe('快照浏览页：forget 保留档位 0 值口径', () => {
  /** 任务 keep_* 全为 0（DDL 缺省）时回填 0 → 界面必须当作「未启用」，
   *  不得让预览按钮亮起来：E21 请求 schema 是 ge=1，0 提交上去必 422。 */
  it('选中任务后回填 0：不填入 0，且预览按钮保持禁用', async () => {
    mocks.snapshots = { items: [snapshot()], total: 1 }
    mocks.tasks = [{ id: 1, name: 't', tag: 'task-1' }]
    stubTaskDetail({ keep_last: 0, keep_daily: 0, keep_weekly: 0, keep_monthly: 7 })
    const w = mountPage()
    await flushPromises()

    forgetTagSelect(w).vm.$emit('update:value', 'task-1')
    await flushPromises()

    // 输入框顺序：[keep_last, daily, weekly, monthly]
    // 0 被转成 null → 输入框留空（不是 0）；未回填的 keep_last 也是 null
    const nums = w.findAllComponents(NInputNumber)
    expect(nums[0].props('value')).toBeNull() // keep_last（任务里没有此档）
    expect(nums[1].props('value')).toBeNull() // daily=0 → null
    expect(nums[2].props('value')).toBeNull() // weekly=0 → null
    // 只有 monthly=7 生效 → 按钮可点
    expect(nums[3].props('value')).toBe(7)
    expect(buttonByText(w, '预览将被清理的快照')).toBeTruthy()
    w.unmount()
  })

  it('手输 0：请求体里不带该档（不把 0 发给 ge=1 的后端）', async () => {
    mocks.snapshots = { items: [snapshot()], total: 1 }
    mocks.tasks = [{ id: 1, name: 't', tag: 'task-1' }]
    stubTaskDetail({ keep_daily: 0, keep_weekly: 0, keep_monthly: 0 })
    vi.mocked(previewForget).mockClear()
    const w = mountPage()
    await flushPromises()

    forgetTagSelect(w).vm.$emit('update:value', 'task-1')
    // 先让回填跑完，否则下面手输的值会被异步回填覆盖（回填是 watch + await 详情）
    await flushPromises()
    // 用户手动把日档塞成 0（脏值：清空会回 null，这里模拟 0 漏进 payload 的路径），
    // 周档填 1 让按钮可点。顺序：[keep_last, daily, weekly, monthly]
    w.findAllComponents(NInputNumber)[1].vm.$emit('update:value', 0) // daily
    w.findAllComponents(NInputNumber)[2].vm.$emit('update:value', 1) // weekly
    await flushPromises()

    const btn = buttonByText(w, '预览将被清理的快照')
    await btn!.find('button').trigger('click')
    await flushPromises()

    expect(previewForget).toHaveBeenCalled()
    const payload = vi.mocked(previewForget).mock.calls[0]![0] as Record<string, unknown>
    // 0 必须被吃掉（不发），有效值照常发
    expect(payload.keep_last).toBeUndefined()
    expect(payload.keep_daily).toBeUndefined()
    expect(payload.keep_weekly).toBe(1)
    expect(payload.keep_monthly).toBeUndefined()
    w.unmount()
  })

  it('填「保留最近 N 个」即 keep_last：进请求体，且单独一档就能过门', async () => {
    mocks.snapshots = { items: [snapshot()], total: 1 }
    mocks.tasks = [{ id: 1, name: 't', tag: 'task-1' }]
    stubTaskDetail({ keep_last: 0, keep_daily: 0, keep_weekly: 0, keep_monthly: 0 })
    vi.mocked(previewForget).mockClear()
    const w = mountPage()
    await flushPromises()

    forgetTagSelect(w).vm.$emit('update:value', 'task-1')
    await flushPromises()
    // 输入框顺序：[keep_last, daily, weekly, monthly]——只填最后一档
    w.findAllComponents(NInputNumber)[0].vm.$emit('update:value', 1)
    await flushPromises()

    const btn = buttonByText(w, '预览将被清理的快照')
    await btn!.find('button').trigger('click')
    await flushPromises()

    expect(previewForget).toHaveBeenCalled()
    const payload = vi.mocked(previewForget).mock.calls[0]![0] as Record<string, unknown>
    expect(payload.keep_last).toBe(1)
    // 其余档位未填 → 不该出现在请求体（否则会误伤保留范围）
    expect(payload.keep_daily).toBeUndefined()
    expect(payload.keep_weekly).toBeUndefined()
    expect(payload.keep_monthly).toBeUndefined()
    w.unmount()
  })

  it('任务三档全 0：预览按钮禁用（不发请求，也就不会 422）', async () => {
    mocks.snapshots = { items: [snapshot()], total: 1 }
    mocks.tasks = [{ id: 1, name: 't', tag: 'task-1' }]
    stubTaskDetail({ keep_daily: 0, keep_weekly: 0, keep_monthly: 0 })
    vi.mocked(previewForget).mockClear()
    const w = mountPage()
    await flushPromises()

    forgetTagSelect(w).vm.$emit('update:value', 'task-1')
    await flushPromises()

    const btn = buttonByText(w, '预览将被清理的快照')
    if (btn) {
      await btn.find('button').trigger('click')
      await flushPromises()
    }
    expect(previewForget).not.toHaveBeenCalled()
    w.unmount()
  })
})

describe('快照浏览页：forget 分组维度', () => {
  /** restic 按**组**应用 keep-*，默认分组下 keep_last=1 是「每组留 1 个」而不是
   *  「整个仓库留 1 个」。三种取值里只有空串是「不分组」，且空串必须原样进请求体
   *  ——payload 若用 `||` 兜底就会把它吞掉，能力静默失效。 */
  it('默认送 host,paths,tags，并给出三档合法取值（不给自由输入）', async () => {
    mocks.snapshots = { items: [snapshot()], total: 1 }
    mocks.tasks = [{ id: 1, name: 't', tag: 'task-1' }]
    stubTaskDetail({ keep_last: 1 })
    vi.mocked(previewForget).mockClear()
    const w = mountPage()
    await flushPromises()

    forgetTagSelect(w).vm.$emit('update:value', 'task-1')
    await flushPromises()
    const btn = buttonByText(w, '预览将被清理的快照')
    await btn!.find('button').trigger('click')
    await flushPromises()

    expect(previewForget).toHaveBeenCalled()
    const payload = vi.mocked(previewForget).mock.calls[0]![0] as Record<string, unknown>
    expect(payload.group_by).toBe('host,paths,tags')

    // 三档下拉（索引 3：0/1 是筛选器、2 是标签）只有合法取值，无自由输入
    const groupSelect = forgetGroupSelect(w)
    const values = (groupSelect.props('options') as Array<{ value: string }>).map((o) => o.value)
    expect(values).toEqual(['host,paths,tags', 'paths', ''])
    w.unmount()
  })

  it('选「不分组」：空串必须进请求体（不能被 || 吞成默认值）', async () => {
    mocks.snapshots = { items: [snapshot()], total: 1 }
    mocks.tasks = [{ id: 1, name: 't', tag: 'task-1' }]
    stubTaskDetail({ keep_last: 1 })
    vi.mocked(previewForget).mockClear()
    const w = mountPage()
    await flushPromises()

    forgetTagSelect(w).vm.$emit('update:value', 'task-1')
    await flushPromises()
    forgetGroupSelect(w).vm.$emit('update:value', '')
    await flushPromises()

    const btn = buttonByText(w, '预览将被清理的快照')
    await btn!.find('button').trigger('click')
    await flushPromises()

    expect(previewForget).toHaveBeenCalled()
    const payload = vi.mocked(previewForget).mock.calls[0]![0] as Record<string, unknown>
    expect(payload.group_by).toBe('')
    w.unmount()
  })

  it('选「按路径」：group_by 送 paths', async () => {
    mocks.snapshots = { items: [snapshot()], total: 1 }
    mocks.tasks = [{ id: 1, name: 't', tag: 'task-1' }]
    stubTaskDetail({ keep_last: 1 })
    vi.mocked(previewForget).mockClear()
    const w = mountPage()
    await flushPromises()

    forgetTagSelect(w).vm.$emit('update:value', 'task-1')
    await flushPromises()
    forgetGroupSelect(w).vm.$emit('update:value', 'paths')
    await flushPromises()

    const btn = buttonByText(w, '预览将被清理的快照')
    await btn!.find('button').trigger('click')
    await flushPromises()

    const payload = vi.mocked(previewForget).mock.calls[0]![0] as Record<string, unknown>
    expect(payload.group_by).toBe('paths')
    w.unmount()
  })
})

describe('快照浏览页：展示口径', () => {
  it('size 列走 formatBytes 单一口径（不裸显字节数）', async () => {
    mocks.snapshots = { items: [snapshot({ size: 1536 })], total: 1 }
    const w = mountPage()
    await flushPromises()

    const text = w.text()
    expect(text).toContain('1.5 KiB')
    expect(text).not.toContain('1536')
    w.unmount()
  })
})

// ---------------------------------------------------------------- 分组类型 Tab 联动

describe('快照浏览页：分组类型 Tab 联动', () => {
  it('Tab 从快照的 task-<id> 动态生成（标签名走任务列表），默认选中第一个并按它查询', async () => {
    mocks.tasks = [
      { id: 1, name: '日报备份', tag: 'task-1' },
      { id: 2, name: '照片备份', tag: 'task-2' },
    ]
    mocks.snapshots = {
      items: [
        snapshot({ id: 'aaaa1111', tags: ['task-1'] }),
        snapshot({ id: 'bbbb2222', tags: ['task-2'] }),
      ],
      total: 2,
    }
    const w = mountPage()
    await flushPromises()

    const buttons = tabButtons(w)
    expect(buttons.map((btn) => btn.text())).toEqual(['日报备份', '照片备份'])
    expect(buttons[0].attributes('aria-pressed')).toBe('true')
    expect(buttons[1].attributes('aria-pressed')).toBe('false')
    expect(mocks.listCalls.at(-1)?.tag).toBe('task-1')
    w.unmount()
  })

  it('切换 Tab 后按新标签重新查询，列表只展示该标签的快照', async () => {
    mocks.tasks = [
      { id: 1, name: '日报备份', tag: 'task-1' },
      { id: 2, name: '照片备份', tag: 'task-2' },
    ]
    mocks.snapshots = {
      items: [
        snapshot({ id: 'aaaa1111', tags: ['task-1'] }),
        snapshot({ id: 'bbbb2222', tags: ['task-2'] }),
      ],
      total: 2,
    }
    const w = mountPage()
    await flushPromises()

    // 服务端按 tag 过滤：切换后只返回 task-2 的快照
    mocks.snapshots = { items: [snapshot({ id: 'bbbb2222', tags: ['task-2'] })], total: 1 }
    await tabButtons(w)[1].trigger('click')
    await flushPromises()

    expect(mocks.listCalls.at(-1)?.tag).toBe('task-2')
    expect(w.text()).toContain('bbbb2222')
    expect(w.text()).not.toContain('aaaa1111')
    expect(tabButtons(w)[1].attributes('aria-pressed')).toBe('true')
    w.unmount()
  })

  it('Task Tab 补全 E34 全量任务（首屏未覆盖的任务也有 Tab），空任务不缩水', async () => {
    mocks.tasks = [
      { id: 1, name: '日报备份', tag: 'task-1' },
      { id: 2, name: '照片备份', tag: 'task-2' },
      { id: 3, name: '归档备份', tag: 'task-3' },
    ]
    // 快照只覆盖 task-1：task-2/3 不能因首屏 20 条未出现而丢 Tab
    mocks.snapshots = { items: [snapshot({ id: 'aaaa1111', tags: ['task-1'] })], total: 1 }
    const w = mountPage()
    await flushPromises()
    expect(tabButtons(w).map((btn) => btn.text())).toEqual(['日报备份', '照片备份', '归档备份'])

    // task-3 无快照：返回空列表，Tab 集合不得缩水（空态由 snap.empty 兜底）
    mocks.snapshots = { items: [], total: 0 }
    await tabButtons(w)[2].trigger('click')
    await flushPromises()
    expect(mocks.listCalls.at(-1)?.tag).toBe('task-3')
    expect(tabButtons(w).map((btn) => btn.text())).toEqual(['日报备份', '照片备份', '归档备份'])
    expect(w.text()).toContain('还没有任何快照')
    w.unmount()
  })

  it('任务已删：Tab 与分组头都用原始 tag（不出现「未知标签」）', async () => {
    mocks.tasks = []
    mocks.snapshots = { items: [snapshot({ id: 'eeee5555', tags: ['task-99'] })], total: 1 }
    const w = mountPage()
    await flushPromises()

    expect(tabButtons(w)[0].text()).toBe('task-99')
    expect(w.text()).toContain('task-99 · 1 个快照')
    expect(w.text()).not.toContain('未知标签')
    w.unmount()
  })

  it('无任务标签分组头用当前页计数并标注「当前页」', async () => {
    mocks.tasks = [{ id: 1, name: '日报备份', tag: 'task-1' }]
    // total=4，但无任务标签在当前页只有 1 行；分组头不能显示 4
    mocks.snapshots = {
      items: [
        snapshot({ id: 's1', tags: ['task-1'] }),
        snapshot({ id: 's2', tags: ['task-1'] }),
        snapshot({ id: 's3', tags: ['task-1'] }),
        snapshot({ id: 's4', tags: [] }),
      ],
      total: 4,
    }
    const w = mountPage()
    await flushPromises()

    const noTaskTab = tabButtons(w).find((btn) => btn.text() === '无任务标签')
    expect(noTaskTab).toBeTruthy()
    await noTaskTab!.trigger('click')
    await flushPromises()

    expect(w.text()).toContain('当前页 1 个快照')
    expect(w.text()).toContain('s4')
    expect(w.text()).not.toContain('当前页 4 个快照')
    w.unmount()
  })

  it('无任务标签快照：生成「无任务标签」Tab、默认选中并给出服务端过滤限制提示', async () => {
    mocks.snapshots = { items: [snapshot({ id: 'cccc3333', tags: [] })], total: 1 }
    const w = mountPage()
    await flushPromises()

    const buttons = tabButtons(w)
    expect(buttons).toHaveLength(1)
    expect(buttons[0].text()).toBe('无任务标签')
    expect(buttons[0].attributes('aria-pressed')).toBe('true')
    expect(w.text()).toContain('服务端不支持')
    expect(w.text()).toContain('cccc3333')
    w.unmount()
  })

  it('无数据：空态显示且不渲染 Tab', async () => {
    mocks.snapshots = { items: [], total: 0 }
    const w = mountPage()
    await flushPromises()

    expect(w.findComponent(SegmentedTabs).exists()).toBe(false)
    expect(w.text()).toContain('还没有任何快照')
    w.unmount()
  })

  it('加载失败：面板内显示原因与重试，重试成功后恢复列表', async () => {
    vi.mocked(listSnapshots).mockRejectedValueOnce(new Error('boom'))
    mocks.snapshots = { items: [snapshot({ id: 'dddd4444' })], total: 1 }
    const w = mountPage()
    await flushPromises()

    expect(w.text()).toContain('加载失败')
    // 同一错误只出现一次（顶部 alert 与卡片内 alert 条件互斥，QA 曾见同屏重复）
    expect(w.text().split('boom').length - 1).toBe(1)
    const retry = buttonExact(w, '重试')
    expect(retry).toBeTruthy()
    await retry!.find('button').trigger('click')
    await flushPromises()

    expect(w.text()).toContain('dddd4444')
    w.unmount()
  })

  it('A3 作用范围跟随当前任务 Tab：tag_filter=[activeTab]、host 不传', async () => {
    mocks.tasks = [
      { id: 1, name: '日报备份', tag: 'task-1' },
      { id: 2, name: '照片备份', tag: 'task-2' },
    ]
    mocks.snapshots = {
      items: [snapshot({ id: 'aaaa1111', tags: ['task-1'] }), snapshot({ id: 'bbbb2222', tags: ['task-2'] })],
      total: 2,
    }
    const w = mountPage()
    await flushPromises()
    await tabButtons(w)[1].trigger('click')
    await flushPromises()
    expect(w.text()).toContain('当前作用范围：任务「照片备份」')
    vi.mocked(tagSnapshots).mockClear()

    await submitTagAdd(w, 'prod')
    const payload = vi.mocked(tagSnapshots).mock.calls.at(-1)?.[0] as Record<string, unknown>
    expect(payload.tag_filter).toEqual(['task-2'])
    expect(payload.host).toBeNull()
    w.unmount()
  })

  it('A3 作用范围跟随主机 Tab：host=<activeTab>、tag_filter 不传', async () => {
    mocks.snapshots = {
      items: [snapshot({ id: 's1', host: 'nas-a' }), snapshot({ id: 's2', host: 'nas-b' })],
      total: 2,
    }
    const w = mountPage()
    await flushPromises()
    await changeGroupType(w, 'host')
    await tabButtons(w)[1].trigger('click')
    await flushPromises()
    expect(w.text()).toContain('当前作用范围：主机「nas-b」')
    vi.mocked(tagSnapshots).mockClear()

    await submitTagAdd(w, 'prod')
    const payload = vi.mocked(tagSnapshots).mock.calls.at(-1)?.[0] as Record<string, unknown>
    expect(payload.host).toBe('nas-b')
    expect(payload.tag_filter).toBeNull()
    w.unmount()
  })

  it('A3 在「无任务标签」Tab 下被拦截，不冒充可批量操作', async () => {
    mocks.snapshots = { items: [snapshot({ id: 's1', tags: [] })], total: 1 }
    const w = mountPage()
    await flushPromises()
    expect(tabButtons(w)[0].text()).toBe('无任务标签')
    expect(w.text()).toContain('当前作用范围：未指定')
    vi.mocked(tagSnapshots).mockClear()

    await submitTagAdd(w, 'prod')
    expect(tagSnapshots).not.toHaveBeenCalled()
    w.unmount()
  })

  it('重置：回到任务名维度并选中第一个 Tab', async () => {
    mocks.tasks = [
      { id: 1, name: '日报备份', tag: 'task-1' },
      { id: 2, name: '照片备份', tag: 'task-2' },
    ]
    mocks.snapshots = {
      items: [snapshot({ id: 's1', host: 'nas-a', tags: ['task-1'] }), snapshot({ id: 's2', host: 'nas-b', tags: ['task-2'] })],
      total: 2,
    }
    const w = mountPage()
    await flushPromises()
    await changeGroupType(w, 'host')
    await tabButtons(w)[1].trigger('click')
    await flushPromises()

    const reset = buttonExact(w, '重置')
    expect(reset).toBeTruthy()
    await reset!.find('button').trigger('click')
    await flushPromises()

    expect(groupTypeSelect(w).props('value')).toBe('task')
    expect(tabButtons(w).map((btn) => btn.text())).toEqual(['日报备份', '照片备份'])
    expect(tabButtons(w)[0].attributes('aria-pressed')).toBe('true')
    expect(mocks.listCalls.at(-1)?.tag).toBe('task-1')
    w.unmount()
  })

  it('分组头在主机维度显示主机名（格式保持 X · N 个快照 · 最新）', async () => {
    mocks.snapshots = { items: [snapshot({ id: 's1', host: 'nas-a' })], total: 1 }
    const w = mountPage()
    await flushPromises()
    await changeGroupType(w, 'host')
    expect(w.text()).toContain('nas-a · 1 个快照 · 最新')
    w.unmount()
  })

  it('header-extra 保留两个恢复入口按钮（与分组类型控件同一行）', async () => {
    mocks.snapshots = { items: [snapshot()], total: 1 }
    const w = mountPage()
    await flushPromises()
    expect(buttonByText(w, '从配置恢复')).toBeTruthy()
    expect(buttonByText(w, '从其他仓库恢复')).toBeTruthy()
    expect(w.find('.snapshots__header-extra').exists()).toBe(true)
    w.unmount()
  })
})

// ---------------------------------------------------------------- 每页条数选择器（默认 5 + 全部）

/** 与页面 ALL_SENTINEL 同值：selector 的「全部」档靠它表达，不能用 0（pageCount 会变 Infinity）。 */
const ALL_PAGE_SIZE = Number.MAX_SAFE_INTEGER

describe('快照浏览页：每页条数选择器', () => {
  it('默认每页 5 条：首请求 limit=5/offset=0，选项 label 为自定义中文档', async () => {
    mocks.snapshots = { items: [snapshot({ id: 's1' })], total: 7 }
    const w = mountPage()
    await flushPromises()

    expect(mocks.listCalls[0]).toMatchObject({ limit: 5, offset: 0, all: false })
    const pager = w.findComponent(NPagination)
    expect(pager.props('pageSize')).toBe(5)
    const options = pager.props('pageSizes') as Array<{ label: string; value: number }>
    expect(options.map((option) => option.label)).toEqual(['5 条/页', '10 条/页', '20 条/页', '50 条/页', '100 条/页', '全部'])
    expect(options.at(-1)?.value).toBe(ALL_PAGE_SIZE)
    // 默认值 5 必须在选项集合里，size-picker 初始才有可见选中标签
    expect(options.map((option) => option.value)).toContain(pager.props('pageSize'))
    expect(w.text()).toContain('共 7 条')
    w.unmount()
  })

  it('选 10/20/50/100：各自按新 limit 从 offset=0 重新请求', async () => {
    mocks.snapshots = { items: [snapshot({ id: 's1' })], total: 45 }
    const w = mountPage()
    await flushPromises()

    for (const size of [10, 20, 50, 100]) {
      w.findComponent(NPagination).vm.$emit('update:page-size', size)
      await flushPromises()
      expect(mocks.listCalls.at(-1)).toMatchObject({ limit: size, offset: 0, all: false })
      expect(w.findComponent(NPagination).props('pageSize')).toBe(size)
    }
    w.unmount()
  })

  it('深页切每页条数：page 回到第 1 页，不得沿用旧 offset', async () => {
    mocks.snapshots = { items: [snapshot({ id: 's1' })], total: 45 }
    const w = mountPage()
    await flushPromises()

    w.findComponent(NPagination).vm.$emit('update:page', 3)
    await flushPromises()
    expect(mocks.listCalls.at(-1)?.offset).toBe(10)

    w.findComponent(NPagination).vm.$emit('update:page-size', 20)
    await flushPromises()
    expect(mocks.listCalls.at(-1)).toMatchObject({ limit: 20, offset: 0 })
    expect(w.findComponent(NPagination).props('page')).toBe(1)
    w.unmount()
  })

  it('「全部」档：发 all=true + 合法占位 limit，返回全量行且文案/计数不回退', async () => {
    mocks.tasks = [{ id: 1, name: '日报备份', tag: 'task-1' }]
    mocks.snapshots = {
      items: [
        snapshot({ id: 'allrow1', tags: ['task-1'] }),
        snapshot({ id: 'allrow2', tags: ['task-1'] }),
        snapshot({ id: 'allrow3', tags: ['task-1'] }),
      ],
      total: 3,
    }
    const w = mountPage()
    await flushPromises()

    w.findComponent(NPagination).vm.$emit('update:page-size', ALL_PAGE_SIZE)
    await flushPromises()

    // all=true 时服务端忽略分页：仍必须传合法 limit（后端 le=200），offset 归零
    expect(mocks.listCalls.at(-1)).toMatchObject({ limit: 5, offset: 0, all: true })
    expect(w.text()).toContain('allrow1')
    expect(w.text()).toContain('allrow2')
    expect(w.text()).toContain('allrow3')
    expect(w.text()).toContain('共 3 条')
    expect(w.text()).toContain('日报备份 · 3 个快照')
    w.unmount()
  })

  it('从「全部」切回普通档：all 关闭并恢复按 limit 分页', async () => {
    mocks.snapshots = {
      items: [snapshot({ id: 's1' }), snapshot({ id: 's2' })],
      total: 2,
    }
    const w = mountPage()
    await flushPromises()

    w.findComponent(NPagination).vm.$emit('update:page-size', ALL_PAGE_SIZE)
    await flushPromises()
    expect(mocks.listCalls.at(-1)?.all).toBe(true)

    w.findComponent(NPagination).vm.$emit('update:page-size', 20)
    await flushPromises()
    expect(mocks.listCalls.at(-1)).toMatchObject({ limit: 20, offset: 0, all: false })
    expect(w.findComponent(NPagination).props('pageSize')).toBe(20)
    w.unmount()
  })
})

// ---------------------------------------------------------------- 分页状态 URL 持久化

describe('快照浏览页：分页状态 URL 持久化', () => {
  it('URL 带 page/pageSize/groupBy/tab：挂载即还原四个状态并按 host=alpha 请求', async () => {
    mocks.snapshots = { items: [snapshot({ id: 'hostrow', host: 'alpha' })], total: 50 }
    const w = await mountPageAt('/snapshots?page=3&pageSize=10&groupBy=host&tab=alpha')
    await flushPromises()

    expect(mocks.listCalls[0]).toMatchObject({ limit: 10, offset: 20, host: 'alpha', all: false })
    const pager = w.findComponent(NPagination)
    expect(pager.props('page')).toBe(3)
    expect(pager.props('pageSize')).toBe(10)
    expect(groupTypeSelect(w).props('value')).toBe('host')
    expect(tabButtons(w)[0].text()).toBe('alpha')
    expect(tabButtons(w)[0].attributes('aria-pressed')).toBe('true')
    w.unmount()
  })

  it('切 Tab / 切维度 / 切每页条数：URL query 同步更新且 page 回 1', async () => {
    mocks.tasks = [
      { id: 1, name: '日报备份', tag: 'task-1' },
      { id: 2, name: '照片备份', tag: 'task-2' },
    ]
    mocks.snapshots = {
      items: [
        snapshot({ id: 's1', host: 'nas-a', tags: ['task-1'] }),
        snapshot({ id: 's2', host: 'nas-b', tags: ['task-2'] }),
      ],
      total: 45,
    }
    const w = await mountPageAt('/snapshots?page=2&pageSize=10&groupBy=task&tab=task-1')
    await flushPromises()
    const replace = vi.spyOn(lastRouter!, 'replace')

    await tabButtons(w)[1].trigger('click')
    await flushPromises()
    expect(lastRouter!.currentRoute.value.query).toMatchObject({
      page: '1',
      pageSize: '10',
      groupBy: 'task',
      tab: 'task-2',
    })

    await changeGroupType(w, 'host')
    await flushPromises()
    expect(lastRouter!.currentRoute.value.query).toMatchObject({
      page: '1',
      groupBy: 'host',
      tab: 'nas-a',
    })

    w.findComponent(NPagination).vm.$emit('update:page-size', 100)
    await flushPromises()
    expect(lastRouter!.currentRoute.value.query.pageSize).toBe('100')
    expect(replace).toHaveBeenCalledWith(expect.objectContaining({ name: 'snapshots' }))
    w.unmount()
  })

  it('URL ?pageSize=all：映射为 ALL_SENTINEL 且请求带 all=true', async () => {
    mocks.snapshots = { items: [snapshot({ id: 's1' })], total: 1 }
    const w = await mountPageAt('/snapshots?pageSize=all')
    await flushPromises()

    expect(w.findComponent(NPagination).props('pageSize')).toBe(Number.MAX_SAFE_INTEGER)
    // page 缺失时行为不变：all 档仍从第 1 页开始
    expect(w.findComponent(NPagination).props('page')).toBe(1)
    expect(mocks.listCalls[0]).toMatchObject({ limit: 5, offset: 0, all: true })
    expect(lastRouter!.currentRoute.value.query.pageSize).toBe('all')
    w.unmount()
  })

  it('URL ?pageSize=all&page=3：all 档强制 page=1、请求 offset=0，URL 净化为 page=1', async () => {
    mocks.snapshots = { items: [snapshot({ id: 's1' })], total: 3 }
    const w = await mountPageAt('/snapshots?pageSize=all&page=3')
    await flushPromises()

    expect(w.findComponent(NPagination).props('page')).toBe(1)
    expect(mocks.listCalls[0]).toMatchObject({ limit: 5, offset: 0, all: true })
    expect(lastRouter!.currentRoute.value.query).toMatchObject({ page: '1', pageSize: 'all' })
    w.unmount()
  })

  it('URL 非法值：page/pageSize/groupBy 回落默认值且请求合法', async () => {
    mocks.snapshots = { items: [snapshot({ id: 's1' })], total: 3 }
    const w = await mountPageAt('/snapshots?page=-1&pageSize=999&groupBy=xxx')
    await flushPromises()

    expect(mocks.listCalls[0]).toMatchObject({ limit: 5, offset: 0, all: false })
    expect(mocks.listCalls[0]?.tag).toBeUndefined()
    expect(w.findComponent(NPagination).props('page')).toBe(1)
    expect(w.findComponent(NPagination).props('pageSize')).toBe(5)
    expect(groupTypeSelect(w).props('value')).toBe('task')
    w.unmount()
  })

  it('切换分页不丢 repo / restore 等既有 query 参数', async () => {
    mocks.snapshots = { items: [snapshot({ id: 's1' })], total: 45 }
    const w = await mountPageAt('/snapshots?repo=archived&restore=abc')
    await flushPromises()
    const replace = vi.spyOn(lastRouter!, 'replace')

    w.findComponent(NPagination).vm.$emit('update:page', 2)
    await flushPromises()
    expect(lastRouter!.currentRoute.value.query).toMatchObject({
      repo: 'archived',
      restore: 'abc',
      page: '2',
      pageSize: '5',
      groupBy: 'task',
    })
    expect(replace).toHaveBeenCalledWith(expect.objectContaining({ name: 'snapshots' }))
    w.unmount()
  })

  it('URL 失效 tab 回落第一个 Tab 后，query.tab 同步更新', async () => {
    mocks.tasks = [{ id: 1, name: '日报备份', tag: 'task-1' }]
    mocks.snapshots = { items: [snapshot({ id: 's1', tags: ['task-1'] })], total: 1 }
    const w = await mountPageAt('/snapshots?tab=ghost')
    await flushPromises()

    expect(tabButtons(w)[0].text()).toBe('日报备份')
    expect(tabButtons(w)[0].attributes('aria-pressed')).toBe('true')
    expect(lastRouter!.currentRoute.value.query.tab).toBe('task-1')
    w.unmount()
  })

  it('深链 E34 之外的历史/已删 tag：不回落 task-1，URL 与首请求都保持 task-99', async () => {
    // E34 只有 task-1；task-99 只能从首屏数据的 observed tag 累积出来。
    mocks.tasks = [{ id: 1, name: '日报备份', tag: 'task-1' }]
    mocks.snapshots = { items: [snapshot({ id: 'hist99', tags: ['task-99'] })], total: 1 }
    const w = await mountPageAt('/snapshots?tab=task-99')
    await flushPromises()

    // 首请求必须直接按深链 tag 过滤（URL 的 tab 在首屏 data 未到时不被清空）
    expect(mocks.listCalls[0]).toMatchObject({ tag: 'task-99', offset: 0 })
    // 不得因累积集合尚未更新而回落 task-1，进而发出 task-1 的额外请求
    expect(mocks.listCalls.some((call) => call.tag === 'task-1')).toBe(false)

    const historyTab = tabButtons(w).find((btn) => btn.text() === 'task-99')
    expect(historyTab).toBeTruthy()
    expect(historyTab!.attributes('aria-pressed')).toBe('true')
    expect(lastRouter!.currentRoute.value.query.tab).toBe('task-99')
    expect(w.text()).toContain('hist99')
    w.unmount()
  })
})