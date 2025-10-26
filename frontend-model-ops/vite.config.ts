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
      '@ui-kit': path.resolve(__dirname, '../packages/ui-kit/src')
    }
  },
  server: {
    port: 5181,
    host: '0.0.0.0'
  }
});
