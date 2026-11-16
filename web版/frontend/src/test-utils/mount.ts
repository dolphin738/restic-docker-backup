/**
 * spec 共用挂载宿主（P2-13）——把 i18n / Pinia / VueQuery / router / naive provider
 * 这五件套收成一处，供**页面级** spec 复用。组件级 spec 仍各自内联：它们缺的不是
 * 整套 provider 而是其中一两件，且组合各不相同（见 spec 文档「不做」第 1 条）。
 *
 * 为什么是「选项驱动」而不是一个固定签名的 mountPage：现存 16 份的差异只有 5 维——
 *   ① 被挂组件是参数还是写死；② 路由表不同；③ 是否把 pinia / router 句柄交回用例；
 *   ④ 是否先 push + isReady 再挂载；⑤ 是否多包一层 NDialogProvider。
 * 只统一其中「装配」这一半，每份 spec 仍保留自己的 1-3 行适配器（返回裸 wrapper
 * 还是 { wrapper, router }），调用点因此不需要改动。
 *
 * 导航为什么不放在这里：isReady() 只在**有导航在跑**时才 resolve。要在 mount 之前取
 * 就绪态，必须先 push 再 isReady（panel.spec.ts 实证：无 push 直接 await 会永久 pending，
 * 表现为每个用例 5s 超时）；mount 之后才等则无需 push——vue-router 的 install() 自身
 * 会发起首次导航并 markAsReady。故需预导航的用例自行 createRouter + push + isReady，
 * 再把 router 传进来复用。
 */
import { QueryClient, VueQueryPlugin } from '@tanstack/vue-query'
import { mount, type VueWrapper } from '@vue/test-utils'
import { NConfigProvider, NDialogProvider, NMessageProvider } from 'naive-ui'
import { createPinia, type Pinia } from 'pinia'
import { createMemoryHistory, createRouter, type RouteRecordRaw, type Router } from 'vue-router'
import { h, type Component } from 'vue'

import { i18n } from '@/i18n'
import { lightThemeOverrides } from '@/theme/tokens'

export interface MountPageOptions {
  /** 被挂载的页面/组件。 */
  component: Component
  /** 传给组件的 props（`null` 等同不传）。 */
  props?: Record<string, unknown> | null
  /** 路由表；缺省为指向 `component` 的 catch-all 单条。 */
  routes?: RouteRecordRaw[]
  /** 已 createRouter 且已 push + isReady 的 router；给了就复用，不再新建。 */
  router?: Router
  /** 额外包一层 NDialogProvider（naive 的 useDialog 需要它）。 */
  wrapDialog?: boolean
  /** 用例自持的 pinia（要 `setActivePinia` 后直接改 store 时传入）。 */
  pinia?: Pinia
  /** 自定义 queryClient（要改 defaultOptions 时传入）。 */
  queryClient?: QueryClient
}

export interface MountedPage {
  wrapper: VueWrapper
  router: Router
  pinia: Pinia
  queryClient: QueryClient
}

/** 建一个与页面同形的 queryClient：关掉重试，避免失败请求在断言里重放三轮。
 *  暂不导出——目前只有本模块用；等真有第二个消费者（如断言缓存行为的用例）再开。 */
function createTestQueryClient(): QueryClient {
  return new QueryClient({ defaultOptions: { queries: { retry: false } } })
}

/**
 * 挂载页面并返回全部句柄。同步函数——需要预导航的调用方先自建 router，再传 `router`。
 */
export function mountPageWithProviders(options: MountPageOptions): MountedPage {
  const {
    component,
    props = null,
    routes = [{ path: '/:pathMatch(.*)*', component }],
    wrapDialog = false,
    pinia = createPinia(),
    queryClient = createTestQueryClient(),
  } = options
  const router =
    options.router ?? createRouter({ history: createMemoryHistory(), routes })

  // 逐层用独立 const 包裹：若写成 `let node = …; node = h(X, null, { default: () => node })`，
  // 插槽闭包按引用捕获同名变量，会指回它自身 → 渲染无限递归（stack overflow）。
  const withMessage = h(NMessageProvider, null, { default: () => h(component, props) })
  const withDialog = wrapDialog
    ? h(NDialogProvider, null, { default: () => withMessage })
    : withMessage
  const root = h(
    NConfigProvider,
    { themeOverrides: lightThemeOverrides },
    { default: () => withDialog },
  )

  const wrapper = mount(root, {
    global: {
      plugins: [i18n, pinia, [VueQueryPlugin, { queryClient }], router],
    },
  })
  return { wrapper, router, pinia, queryClient }
}