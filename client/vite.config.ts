import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import path from 'path'

export default defineConfig({
  plugins: [react()],
  base: './',
  server: {
    port: 5173,
    strictPort: true,
    // Frontend uses absolute API_BASE_URL (http://127.0.0.1:8010) directly.
    // Keep dev server free of route-overlapping proxies so SPA paths like
    // /training and /device are always handled by Vite history fallback.
  },
  resolve: {
    alias: {
      '@': path.resolve(__dirname, './src')
    }
  },
  optimizeDeps: {
    // Only crawl the application entry. Generated Storybook output may live
    // beside it and must not participate in the development dependency scan.
    entries: ['index.html']
  },
  build: {
    cssCodeSplit: true,
    chunkSizeWarningLimit: 1400,
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (!id.includes('node_modules')) return undefined

          // React core (react, react-dom, scheduler, react/jsx-runtime) MUST be
          // grouped before react-markdown etc. Otherwise Rollup's default chunking
          // pulls react/jsx-runtime into vendor-markdown, which forces the entry
          // to modulepreload the 46KiB-gz markdown chunk on first paint.
          if (id.includes('/react/') || id.includes('/react-dom/') || id.includes('/scheduler/')) return 'vendor-react'
          if (id.includes('antd') || id.includes('@ant-design') || id.includes('/rc-')) return 'vendor-ui'
          if (id.includes('echarts') || id.includes('recharts')) return 'vendor-charts'
          if (id.includes('react-markdown') || id.includes('remark-gfm')) return 'vendor-markdown'
          // KaTeX is used by both the chat renderer and the dormant legacy
          // markdown renderer. Keep its large font/table payload out of the
          // ChatNew route chunk when the legacy renderer is removed from the
          // production Agent route.
          if (id.includes('/katex/') || id.includes('\\katex\\')) return 'vendor-katex'
          if (id.includes('zustand')) return 'vendor-store'

          return undefined
        }
      }
    }
  },
})
