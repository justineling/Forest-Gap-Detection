import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// Tauri 桌面端会把 dist/ 作为 WebView 的静态资源；开发期直接用浏览器调试。
export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    strictPort: false,
  },
  build: {
    outDir: 'dist',
    // maplibre-gl 单包约 800 KB，拆为独立缓存分包后主入口包保持轻量
    chunkSizeWarningLimit: 1000,
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (!id.includes('node_modules')) return
          if (id.includes('maplibre-gl')) return 'vendor-maplibre'
          if (id.includes('terra-draw')) return 'vendor-draw'
          if (id.includes('react') || id.includes('scheduler') || id.includes('zustand')) {
            return 'vendor-react'
          }
        },
      },
    },
  },
})
