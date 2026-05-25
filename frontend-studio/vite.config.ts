import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import path from 'node:path';

const devProxyTarget = process.env.VITE_DEV_PROXY_TARGET ?? 'http://localhost:8112';

export default defineConfig({
  plugins: [react()],
  cacheDir: '.vite',
  resolve: {
    alias: {
      '@pages': path.resolve(__dirname, 'src/pages'),
      '@router': path.resolve(__dirname, 'src/router'),
      '@store': path.resolve(__dirname, 'src/store'),
      '@services': path.resolve(__dirname, 'src/services'),
      '@styles': path.resolve(__dirname, 'src/styles')
    }
  },
  server: {
    port: 5174,
    host: '0.0.0.0',
    proxy: {
      '/agents': {
        target: devProxyTarget,
        changeOrigin: true
      },
      '/risk': {
        target: devProxyTarget,
        changeOrigin: true
      },
      '/sim': {
        target: devProxyTarget,
        changeOrigin: true
      },
      '/strategy-studio': {
        target: devProxyTarget,
        changeOrigin: true
      },
      '/studio': {
        target: devProxyTarget,
        changeOrigin: true
      },
      '/ws/events': {
        target: devProxyTarget,
        changeOrigin: true,
        ws: true
      }
    }
  }
});
