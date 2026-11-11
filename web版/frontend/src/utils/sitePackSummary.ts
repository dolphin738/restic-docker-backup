/**
 * 阶段二包摘要（批次 3 / 核查报告 §12.6 #6）：七项全部取自**明文清单**，不需要包口令。
 * 格式 / 导出时间 / 应用版本 / 指纹 / 单元数 / 块数 / 是否签名。
 *
 * 指纹口径与后端 P0-8 同源：短码 = sha256(canonical_json(剥离
 * units[].blocks[].ct_sha256 后的 manifest))[:12]（后端
 * pack_v3.manifest_sha256）。前端只读 manifest 明文，不解密任何块、不解释块内容；
 * canonical 序列化与后端 json.dumps(sort_keys=True, separators, ensure_ascii=False)
 * 等价，由单测用后端产出的固定值对拍守护。
 *
 * 浏览器无 Web Crypto（非安全上下文）时 computeManifestShort 返回 null，UI 降级显示
 * 上传回执的整包 sha256 前 12 位，并标注「整包」，不与清单短码混淆。
 */

export interface SitePackSummary {
  version: number | null
  createdAt: string
  appVersion: string
  units: number
  blocks: number
  signed: boolean
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null
}

export function parsePackSummary(pack: Record<string, unknown>): SitePackSummary {
  const manifest = asRecord(pack['manifest']) ?? {}
  const unitsField = manifest['units']
  const totals = asRecord(manifest['totals'])
  const blocksField = pack['blocks']
  const signature = pack['signature']
  return {
    version: typeof pack['version'] === 'number' ? pack['version'] : null,
    createdAt: typeof manifest['created_at'] === 'string' ? manifest['created_at'] : '',
    appVersion: typeof manifest['app_version'] === 'string' ? manifest['app_version'] : '',
    units: Array.isArray(unitsField)
      ? unitsField.length
      : typeof totals?.['units'] === 'number' ? totals['units'] : 0,
    blocks: Array.isArray(blocksField) ? blocksField.length : 0,
    signed: signature !== undefined && signature !== null,
  }
}

/** Python json.dumps(sort_keys=True, separators=(',', ':'), ensure_ascii=False) 等价。 */
export function canonicalJson(value: unknown): string {
  if (value === null || typeof value !== 'object') {
    return JSON.stringify(value) ?? 'null'
  }
  if (Array.isArray(value)) {
    return `[${value.map(canonicalJson).join(',')}]`
  }
  const obj = value as Record<string, unknown>
  const keys = Object.keys(obj).sort()
  return `{${keys.map((key) => `${JSON.stringify(key)}:${canonicalJson(obj[key])}`).join(',')}}`
}

/** 与后端 pack_v3._hashable_manifest 同源：剥离每个块索引里的 ct_sha256。 */
function hashableManifest(manifest: Record<string, unknown>): Record<string, unknown> {
  const view = JSON.parse(JSON.stringify(manifest)) as Record<string, unknown>
  const units = view['units']
  if (!Array.isArray(units)) return view
  for (const unit of units) {
    const row = asRecord(unit)
    const blocks = row?.['blocks']
    if (!row || !Array.isArray(blocks)) continue
    for (const block of blocks) {
      const entry = asRecord(block)
      if (entry) delete entry['ct_sha256']
    }
  }
  return view
}

/** 12 位清单短码；无法计算时返回 null（调用方须降级，不得伪造）。 */
export async function computeManifestShort(pack: Record<string, unknown>): Promise<string | null> {
  const manifest = asRecord(pack['manifest'])
  if (!manifest || typeof crypto === 'undefined' || !crypto.subtle) return null
  try {
    const bytes = new TextEncoder().encode(canonicalJson(hashableManifest(manifest)))
    const digest = await crypto.subtle.digest('SHA-256', bytes)
    const hex = [...new Uint8Array(digest)]
      .map((byte) => byte.toString(16).padStart(2, '0'))
      .join('')
    return hex.slice(0, 12)
  } catch {
    return null
  }
}
