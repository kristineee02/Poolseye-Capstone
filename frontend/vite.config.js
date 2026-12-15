import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  plugins: [react()],
  // config.js uses top-level await to resolve the stream URL at runtime
  build: { target: 'es2022' },
})
