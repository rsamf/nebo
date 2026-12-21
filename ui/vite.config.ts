import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'
import path from 'path'

// The daemon the dev server proxies to. Port 7861 is the nebo gateway
// unless a daemon was started with `--port 7861`, so name a project:
//   NEBO_DEV_TARGET=http://localhost:7861/p/<project> npm run dev
// or run a daemon on its own port (`nebo serve --port 7862`) and point at it.
const target = process.env.NEBO_DEV_TARGET ?? 'http://localhost:7861'

export default defineConfig({
  // Relative asset URLs: the built bundle is served at the site root by a
  // daemon and under /p/<project>/ by the gateway, and must load in both.
  base: './',
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: {
      '@': path.resolve(__dirname, './src'),
    },
  },
  server: {
    proxy: {
      '/health': target,
      '/events': target,
      '/runs': target,
      '/graph': target,
      '/text': target,
      '/nodes': target,
      '/tree': target,
      '/groups': target,
      '/resolve': target,
      '/stream': {
        target,
        ws: true,
        changeOrigin: true,
      },
    },
  },
})
