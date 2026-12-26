import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

// https://vitejs.dev/config/
export default defineConfig({
  plugins: [vue()],
  server: {
    host: '0.0.0.0',
    port: 5173,
    strictPort: true,
    // 开发环境同样提供 /api 与 /static 代理，保持与生产 Nginx 行为一致
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:18000',
        changeOrigin: true,
        ws: true,
        rewrite: (path) => path.replace(/^\/api/, ''),
      },
      '/static': {
        target: 'http://127.0.0.1:18000',
        changeOrigin: true,
      },
    },
  },
  build: {
    // 将重型第三方可视化/编辑器/文档预览库独立拆包，降低首屏体积并提升浏览器缓存命中率
    rollupOptions: {
      output: {
        manualChunks(id) {
          const normalized = id.replace(/\\/g, '/')
          const idx = normalized.lastIndexOf('/node_modules/')
          if (idx === -1) return
          const pkgPath = normalized.slice(idx + '/node_modules/'.length)
          if (pkgPath.startsWith('@antv/')) return 'vendor-g6'
          if (pkgPath.startsWith('echarts')) return 'vendor-echarts'
          if (pkgPath.startsWith('aieditor')) return 'vendor-aieditor'
          if (pkgPath.startsWith('@vue-office/')) return 'vendor-office'
          if (pkgPath.startsWith('marked') || pkgPath.startsWith('dompurify')) return 'vendor-markdown'
        },
      },
    },
  },
})
