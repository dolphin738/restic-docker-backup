/// <reference types="vitest/config" />
import { URL, fileURLToPath } from 'node:url'
import vue from '@vitejs/plugin-vue'
import { defineConfig } from 'vite'

export default defineConfig({
  plugins: [vue()],
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url)),
    },
  },
  test: {
    // happy-dom 提供 window/setTimeout —— useJobStream 的心跳与退避计时器依赖它。
    // 注意：composable 只用定时器，不依赖真实 SSE 网络，故不需要 fetch mock 之外的环境。
    environment: 'happy-dom',
    // 全局治理：在测试文件 import 之前把 naive-ui NMessageProvider 的 duration 默认值
    // 改成 0，杜绝 MessageEnvironment 挂载时排下 window.setTimeout 悬空定时器。
    // 唯一真源在 setup 文件，任何 spec 都不应再单独传 `duration: 0`。
    setupFiles: ['./src/test-setup.ts'],
    // 本机 24 逻辑核但内存有限；每文件一个 happy-dom worker + setup 加载 naive-ui 时，
    // 默认并发会在 worker 启动阶段打满内存，偶发 Timeout waiting for worker to respond。
    // 限制并发上限只影响调度，不改变任何用例隔离性或断言。
    maxWorkers: 8,
    include: ['src/**/*.{test,spec}.ts'],
    globals: false,
    // 2026-11-18 依赖升级（vitest 2→5 / happy-dom 15→21）后实测：重型组件用例（50 行
    // DataTable 全量渲染、happy-dom 21 新增 crypto.subtle 使指纹计算从同步回落变为真异步）
    // 在并发 worker 下单用例耗时从 ~1.5s 升到 5–6s，逼近默认 5s 上限 → 偶发
    // TestTimeoutError（单独跑必过）。放宽到 15s：只提高容忍度，不降低任何断言强度。
    testTimeout: 15_000,
    // Windows 路径别名在 vitest 下的解析需与 vite 一致（已由 resolve.alias 提供）。
    clearMocks: true,
  },
  server: {
    port: 5173,
    // WSL 挂载 Windows 盘（/mnt/d）无 inotify：默认 watch 收不到文件变更事件，
    // 模块缓存永远陈旧（HMR 失效、浏览器一直显示旧代码）。改用轮询。
    // node_modules 默认已在 watcher 忽略列表内，轮询开销仅限 src/ 配置文件。
    watch: {
      usePolling: true,
      interval: 300,
    },
    proxy: {
      // 后端 FastAPI 统一 /api 前缀；SSE（/api/jobs/{id}/stream）同样命中本规则。
      // ws: false —— SSE 是普通 HTTP 长连接，禁止走 websocket 升级路径。
      '/api': {
        target: 'http://127.0.0.1:8000',
        changeOrigin: false,
        ws: false,
        configure: (proxy) => {
          proxy.on('proxyReq', (proxyReq) => {
            // 去掉 accept-encoding：避免任何中间层压缩把 SSE 帧缓冲起来，导致进度不实时。
            proxyReq.removeHeader('accept-encoding')
          })
        },
      },
    },
  },
  build: {
    outDir: 'dist',
    sourcemap: false,
    chunkSizeWarningLimit: 1200,
  },
})
