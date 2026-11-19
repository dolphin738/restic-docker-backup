/**
 * 剪贴板复制（全站统一口径：Clipboard API → execCommand 兼容路径 → 成败 toast）。
 *
 * 单一实现点（S-4）：ConfirmGate（关键词复制）、SecretReveal（一次性明文）、
 * RcloneConfigPanel（找回命令示例）、PanelExport（导出口令）以及 bootstrap 引导页
 * 「复制密码」按钮，全部经 `copyText` 落地，不再各自直接调用 `navigator.clipboard`。
 *
 * 为什么必须有 execCommand 回退：`navigator.clipboard` 仅在安全上下文（HTTPS 或
 * localhost）可用；首启引导常见于 `http://<NAS 局域网 IP>:<port>`，此时该属性为
 * undefined，直接 `navigator.clipboard.writeText()` 会同步抛 TypeError。若调用方
 * 用空 catch 吞掉，用户看到的就是「点了复制密码没反应」。兼容路径保证这类部署
 * 下仍能复制，失败时调用方给出可见提示。
 *
 * S3（凭据零泄漏）：本模块只在内存中传递待复制文本，不写日志、不写 DOM 之外的
 * 存储；临时 textarea 在 finally 中立即移除，异常对象也不外抛给调用方日志。
 */
export interface CopyMessageApi {
  success: (content: string) => void
  warning: (content: string) => void
}

/** 传统复制路径：临时 textarea + document.execCommand('copy')。
 *  返回是否复制成功；任何环境差异（无 DOM / 无 execCommand / 权限拒绝）都收敛为 false。 */
function copyViaExecCommand(text: string): boolean {
  if (typeof document === 'undefined' || typeof document.execCommand !== 'function') {
    return false
  }

  const previousFocus: Element | null = document.activeElement
  const textarea = document.createElement('textarea')
  textarea.value = text
  textarea.setAttribute('readonly', '')
  // 必须可见且可选中：display:none 的 textarea 在部分浏览器无法被 execCommand 复制。
  textarea.style.cssText = 'position:fixed;top:0;left:-9999px;opacity:0;'
  document.body.appendChild(textarea)

  try {
    textarea.select()
    if (typeof textarea.setSelectionRange === 'function') {
      textarea.setSelectionRange(0, text.length)
    }
    return document.execCommand('copy')
  } catch {
    return false
  } finally {
    textarea.remove()
    if (previousFocus instanceof HTMLElement && previousFocus.isConnected) {
      previousFocus.focus()
    }
  }
}

/**
 * 把文本复制到剪贴板，成功返回 true，所有策略均失败返回 false（不抛异常）。
 *
 * 策略顺序：Clipboard API（异步、现代浏览器）→ execCommand（非安全上下文 / 旧浏览器）。
 * Clipboard API 存在但被拒绝（权限 / 用户手势缺失）时同样降级，而不是直接判失败。
 */
export async function copyText(text: string): Promise<boolean> {
  if (!text) {
    return false
  }

  const clipboard: Clipboard | undefined =
    typeof navigator === 'undefined' ? undefined : navigator.clipboard
  if (clipboard && typeof clipboard.writeText === 'function') {
    try {
      await clipboard.writeText(text)
      return true
    } catch {
      // 继续走 execCommand 兼容路径
    }
  }

  return copyViaExecCommand(text)
}

/**
 * 带提示的复制封装：成功后 success(copiedKey)，彻底失败后 warning(copyFailedKey)。
 * message 由调用方注入（useMessage 实例）；文案 key 由调用方经 i18n 解析后传入。
 */
export async function copyWithNotify(
  text: string,
  message: CopyMessageApi,
  copiedKey: string,
  copyFailedKey: string,
): Promise<void> {
  if (await copyText(text)) {
    message.success(copiedKey)
  } else {
    message.warning(copyFailedKey)
  }
}
