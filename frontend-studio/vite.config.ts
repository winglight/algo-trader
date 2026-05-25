import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import path from 'node:path';

const studioProxyTarget = process.env.VITE_DEV_STUDIO_PROXY_TARGET ?? process.env.VITE_DEV_PROXY_TARGET ?? 'http://localhost:8112';
const backendProxyTarget = process.env.VITE_DEV_BACKEND_PROXY_TARGET ?? 'http://localhost:8000';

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
        target: backendProxyTarget,
        changeOrigin: true
      },
      '/strategy-studio': {
        target: studioProxyTarget,
        changeOrigin: true
      },
      '/studio': {
        target: studioProxyTarget,
        changeOrigin: true
      },
      '/risk/spec-summary': {
        target: studioProxyTarget,
        changeOrigin: true
      },
      '/sim/templates': {
        target: studioProxyTarget,
        changeOrigin: true
      },
      '/ws/events': {
        target: backendProxyTarget,
        changeOrigin: true,
        ws: true
      }
    }
  }
});
