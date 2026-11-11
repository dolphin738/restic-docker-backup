/**
 * E77 SSE 进度加速（批次 3 / §12.6 #7；设计 §10.9.5：GET /runs 才是刷新唯一真源）。
 *
 * 纪律：组件不直接持有 EventSource、SSE 帧不直接进响应式树——本 composable 是唯一
 * 持有者，只把解析后的字段交给回调；轮询仍在 PanelPlan 里保留，SSE 断开即由轮询兜底
 * （不重连、不把断链当错误）。S4/S5：cookie 鉴权、同源，URL 里绝不带 token。
 */
import { onScopeDispose } from 'vue'

export interface SiteRunStreamCallbacks {
  onProgress?: (progress: Record<string, unknown>, status: string) => void
  onReport?: (report: Record<string, unknown>) => void
  onTerminal?: (status: string) => void
}

export interface SiteRunStreamHandle {
  start: (runId: string) => void
  stop: () => void
}

/** 只认带字符串 data 的帧（MessageEvent）；连接错误是裸 Event，直接忽略。 */
function frameData(raw: Event): string | null {
  const data = (raw as { data?: unknown }).data
  return typeof data === 'string' ? data : null
}

function payload(raw: Event): Record<string, unknown> | null {
  const data = frameData(raw)
  if (data === null) return null
  try {
    const parsed: unknown = JSON.parse(data)
    return parsed !== null && typeof parsed === 'object' && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)
      : null
  } catch {
    return null
  }
}

export function useSiteRunStream(callbacks: SiteRunStreamCallbacks): SiteRunStreamHandle {
  let source: EventSource | null = null
  let disposed = false

  function stop(): void {
    if (source !== null) {
      source.close()
      source = null
    }
  }

  function start(runId: string): void {
    stop()
    // 无 SSE 能力（测试 / 老浏览器）时静默降级到轮询，不影响任何功能。
    if (disposed || !runId || typeof EventSource === 'undefined') return
    const es = new EventSource(
      `/api/site-backup/runs/${encodeURIComponent(runId)}/stream`,
      { withCredentials: true },
    )
    source = es

    es.addEventListener('report', (raw) => {
      const data = payload(raw)
      if (data) callbacks.onReport?.(data)
    })
    es.addEventListener('progress', (raw) => {
      const data = payload(raw)
      if (!data) return
      const progress = data['progress']
      if (progress !== null && typeof progress === 'object' && !Array.isArray(progress)) {
        callbacks.onProgress?.(progress as Record<string, unknown>, String(data['status'] ?? ''))
      }
    })
    const terminal = (raw: Event): void => {
      const data = payload(raw)
      stop()
      callbacks.onTerminal?.(String(data?.['status'] ?? ''))
    }
    es.addEventListener('done', terminal)
    es.addEventListener('error', (raw) => {
      // 服务端 `event: error` 是终态通知（带 data）；连接错误是裸 Event（无 data）。
      if (frameData(raw) !== null) {
        terminal(raw)
      } else {
        stop() // 交回轮询
      }
    })
  }

  onScopeDispose(() => {
    disposed = true
    stop()
  })

  return { start, stop }
}
