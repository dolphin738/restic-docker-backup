/**
 * Vitest 全局基建（唯一真源）：关闭 naive-ui 消息的自动消失定时器。
 *
 * 真因：naive-ui 2.45.3 `es/message/src/MessageEnvironment.mjs:35` 在 onMounted 里执行
 * `if (duration) timerId = window.setTimeout(hide, duration)`；用例结束后 vitest 拆掉
 * happy-dom 的 window，残留回调访问 window 抛 `ReferenceError: window is not defined`，
 * 形成 unhandled error 让 CI exit=1。把 provider 的 duration 默认值设为 0，
 * `if (duration)` 直接为假，从源头不排任何定时器（不是 mock window 掩盖问题）。
 *
 * 为什么一处就能覆盖全局：`es/index.mjs` 把 `NMessageProvider` 与 `messageProviderProps`
 * 从同一个 `es/message/src/MessageProvider.mjs` 模块导出，且组件定义的
 * `props: messageProviderProps` 就是同一个对象引用；修改其 `duration.default`，
 * 所有 `h(NMessageProvider, null, …)`（含 test-utils/mount.ts 与 12 处内联 provider）
 * 无需改调用点即拿到 0。
 *
 * 注意：ESM 命名导出绑定本身只读，但导出对象是普通可变对象（未 freeze），改属性合法。
 * 本文件通过 vitest `setupFiles` 在测试文件 import 之前执行，早于任何组件挂载。
 */
import { messageProviderProps, NMessageProvider } from 'naive-ui'

messageProviderProps.duration.default = 0

/**
 * 反向护栏：任何让 patch 失效的改动（升级 naive-ui 改了 props 结构 / 对象被 freeze /
 * NMessageProvider 不再复用该对象 / setup 顺序被挪到组件挂载之后）都会让全部测试文件
 * 在 setup 阶段直接失败，避免治理被无声回退。
 */
if (messageProviderProps.duration.default !== 0) {
  throw new Error(
    `[test-setup] naive-ui messageProviderProps.duration.default 必须为 0，实测：${String(
      messageProviderProps.duration.default,
    )}；请检查 naive-ui 版本与 patch 是否被覆盖。`,
  )
}

const providerPropsRef = (NMessageProvider as unknown as { props?: unknown }).props
if (providerPropsRef !== messageProviderProps) {
  throw new Error(
    '[test-setup] NMessageProvider.props 与 messageProviderProps 不再是同一对象，duration patch 可能未生效；请检查 naive-ui 模块解析。',
  )
}
