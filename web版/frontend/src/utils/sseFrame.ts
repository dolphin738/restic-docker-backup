/** SSE 帧 data 解析（E10 Q2）：JSON 对象守卫，两个订阅层共用。
 *  data 必须是字符串且解析为「非数组对象」才返回，其余（裸 Event 的 undefined、
 *  非法 JSON、数组、字面量原语）一律 null。纯函数、无 IO、无 EventSource 依赖。 */
export function parseSseFrameData(data: unknown): Record<string, unknown> | null {
  if (typeof data !== 'string') return null
  try {
    const parsed: unknown = JSON.parse(data)
    return parsed !== null && typeof parsed === 'object' && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)
      : null
  } catch {
    return null
  }
}
