import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import path from 'node:path';

export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: {
      '@app': path.resolve(__dirname, 'src/app'),
      '@store': path.resolve(__dirname, 'src/store'),
      '@services': path.resolve(__dirname, 'src/services'),
      '@ui-kit': path.resolve(__dirname, '../frontend/packages/ui-kit/src'),
      // Ensure deps inside ui-kit resolve correctly
      'clsx': path.resolve(__dirname, 'node_modules/clsx')
    }
  },
  server: {
    port: 5181,
    host: '0.0.0.0',
    proxy: {
      '/ai-model-ops': {
        // Direct to AI Model Ops backend for local development
        target: 'http://127.0.0.1:8106',
        changeOrigin: true
      },
      '/news-service': {
        target: 'http://127.0.0.1:8107',
        changeOrigin: true,
        ws: true
      },
      '/ws/events': {
        target: 'ws://127.0.0.1:8000',
        ws: true,
        changeOrigin: true
      }
    }
  },
});
