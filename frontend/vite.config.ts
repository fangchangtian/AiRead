import react from '@vitejs/plugin-react'
import { defineConfig, loadEnv } from 'vite'

export default defineConfig(({ mode, command, isPreview }) => {
  if (command !== 'serve' || isPreview || mode !== 'development') return { plugins: [react()] }
  const env = loadEnv(mode, process.cwd(), '')
  return {
    plugins: [react()],
    server: {
      proxy: {
        '/api/v1': {
          rewrite: path => path.replace(/^\/api\/v1/, ''),
          target: env.API_TARGET || 'http://127.0.0.1:8000',
          headers: env.DEV_USER_ID ? { 'X-User-Id': env.DEV_USER_ID } : undefined,
        },
      },
    },
  }
})
