import { defineConfig, mergeConfig } from 'vite'

import baseConfig from '../vite.config'

// 阶段 A 浏览器验收专用配置：默认开发配置保持不变，仅把端口和 /api 代理
// 指向本次验收的隔离后端，避免占用或干扰 5000/5173 上可能存在的实际服务。
const apiTarget = process.env.PHASEA_API_TARGET ?? 'http://127.0.0.1:5000'
const port = Number(process.env.PHASEA_CLIENT_PORT ?? 5173)

export default mergeConfig(
  baseConfig,
  defineConfig({
    // 独立缓存目录，避免与 5173 上可能运行的开发服务共用 .vite 缓存而互相触发
    // “Outdated Optimize Dep” 重载。
    cacheDir: 'node_modules/.vite-phasea',
    server: {
      port,
      strictPort: true,
      proxy: {
        '/api': {
          target: apiTarget,
          changeOrigin: true,
        },
      },
    },
  }),
)
