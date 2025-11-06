import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import path from 'node:path';

// 默认将代理目标指向本地回测服务（8108），可通过环境变量覆盖
const devProxyTarget = process.env.VITE_DEV_PROXY_TARGET ?? 'http://localhost:8108';

export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: {
      '@pages': path.resolve(__dirname, 'src/pages'),
      '@router': path.resolve(__dirname, 'src/router'),
      '@store': path.resolve(__dirname, 'src/store'),
      '@styles': path.resolve(__dirname, 'src/styles'),
      '@features': path.resolve(__dirname, 'src/features'),
      '@services': path.resolve(__dirname, 'src/services'),
      '@ui-kit': path.resolve(__dirname, '../packages/ui-kit/src'),
      'clsx': path.resolve(__dirname, 'node_modules/clsx')
    }
  },
  server: {
    port: 5173,
    host: '0.0.0.0',
    proxy: {
      '/auth': {
        target: devProxyTarget,
        changeOrigin: true,
        ws: true
      },
      '/api': {
        target: devProxyTarget,
        changeOrigin: true,
        ws: true
      }
    }
  }
});