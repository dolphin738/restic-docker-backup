/**
 * 批次 3 #7 的 SSE 加速层（E77）：帧型解析、终态收流、断链交回轮询、卸载关闭。
 *
 * 纪律：组件不持有 EventSource；URL 只带 run_id，绝不带 token（S4/S5）。
 * GET /runs 轮询仍是唯一真源，故本层断链不重连——这条也用反向断言钉住。
 */
import { effectScope } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  useSiteRunStream,
  type SiteRunStreamCallbacks,
  type SiteRunStreamHandle,
} from '@/composables/useSiteRunStream'

class FakeEventSource {
  static instances: FakeEventSource[] = []
  readonly url: string
  readonly init: EventSourceInit | undefined
  readonly listeners = new Map<string, Array<(e: Event) => void>>()
  closed = false

  constructor(url: string, init?: EventSourceInit) {
    this.url = url
    this.init = init
    FakeEventSource.instances.push(this)
  }
  addEventListener(name: string, cb: (e: Event) => void): void {
    const list = this.listeners.get(name) ?? []
    list.push(cb)
    this.listeners.set(name, list)
  }
  emit(name: string, data?: unknown): void {
    const raw = (data === undefined ? {} : { data: JSON.stringify(data) }) as unknown as Event
    for (const cb of this.listeners.get(name) ?? []) cb(raw)
  }
  close(): void {
    this.closed = true
  }
}

function latest(): FakeEventSource {
  const es = FakeEventSource.instances[FakeEventSource.instances.length - 1]
  if (!es) throw new Error('尚未创建 EventSource')
  return es
}

function harness() {
  const calls = {
    progress: [] as Array<[Record<string, unknown>, string]>,
    report: [] as Array<Record<string, unknown>>,
    terminal: [] as string[],
  }
  const callbacks: SiteRunStreamCallbacks = {
    onProgress: (p, s) => { calls.progress.push([p, s]) },
    onReport: (r) => { calls.report.push(r) },
    onTerminal: (s) => { calls.terminal.push(s) },
  }
  const scope = effectScope()
  const handle = scope.run(() => useSiteRunStream(callbacks)) as SiteRunStreamHandle
  return { calls, scope, handle }
}

beforeEach(() => {
  FakeEventSource.instances = []
  vi.stubGlobal('EventSource', FakeEventSource)
})
afterEach(() => {
  vi.unstubAllGlobals()
})

describe('useSiteRunStream（批次 3 #7 / E77）', () => {
  it('URL 只带 run_id 且按 cookie 鉴权，不拼任何 query token', () => {
    const { handle, scope } = harness()
    handle.start('r/1')
    expect(latest().url).toBe('/api/site-backup/runs/r%2F1/stream')
    expect(latest().init).toEqual({ withCredentials: true })
    expect(latest().url).not.toMatch(/token|password|sig=/i)
    scope.stop()
  })

  it('progress / report 帧按帧型回调，损坏 JSON 不触发回调（反向断言）', () => {
    const { handle, calls, scope } = harness()
    handle.start('r1')
    latest().emit('progress', { progress: { current: 2, total: 3, label: '单元 2/3' }, status: 'running' })
    latest().emit('report', { run_id: 'r1', status: 'running' })
    latest().emit('progress', { progress: 'not-json' })
    // 直接塞非法 JSON 的裸帧
    const raw = { data: '{broken' } as unknown as Event
    for (const cb of latest().listeners.get('progress') ?? []) cb(raw)

    expect(calls.progress).toEqual([[{ current: 2, total: 3, label: '单元 2/3' }, 'running']])
    expect(calls.report).toEqual([{ run_id: 'r1', status: 'running' }])
    scope.stop()
  })

  it('done / 服务端 error 终态收流；裸连接错误只关闭不重连（轮询兜底）', () => {
    const done = harness()
    done.handle.start('r1')
    latest().emit('done', { status: 'success' })
    expect(done.calls.terminal).toEqual(['success'])
    expect(latest().closed).toBe(true)
    done.scope.stop()

    const failed = harness()
    failed.handle.start('r2')
    latest().emit('error', { status: 'failed' })
    expect(failed.calls.terminal).toEqual(['failed'])
    failed.scope.stop()

    const dropped = harness()
    dropped.handle.start('r3')
    const before = FakeEventSource.instances.length
    latest().emit('error')
    expect(dropped.calls.terminal).toEqual([])
    expect(latest().closed).toBe(true)
    expect(FakeEventSource.instances.length).toBe(before) // 不重连
    dropped.scope.stop()
  })

  it('卸载（scope.stop）关闭流；无 EventSource 能力时静默降级', () => {
    const { handle, scope } = harness()
    handle.start('r1')
    scope.stop()
    expect(latest().closed).toBe(true)

    vi.stubGlobal('EventSource', undefined)
    const degraded = harness()
    expect(() => degraded.handle.start('r2')).not.toThrow()
    expect(degraded.calls.progress).toEqual([])
    degraded.scope.stop()
  })
})
