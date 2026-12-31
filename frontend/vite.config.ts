import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

const apiTarget = 'http://127.0.0.1:8000'

// 开发环境由 Vite 代理 API，让控制台和 API 请求同源。
export default defineConfig({
  plugins: [react()],
  base: '/',
  build: {
    outDir: 'dist',
    sourcemap: false,
    chunkSizeWarningLimit: 900,
  },
  server: {
    port: 5173,
    fs: { allow: ['.', '../clients/typescript/src'] },
    // Windows 的原子写入临时目录可能短暂锁住文件，监听这些目录会导致 EBUSY 退出。
    watch: { ignored: ['**/.*.tmpdir', '**/.*.tmpdir/**'] },
    proxy: {
      '/v1': { target: apiTarget, changeOrigin: true },
      '/readyz': { target: apiTarget, changeOrigin: true },
    },
  },
})
