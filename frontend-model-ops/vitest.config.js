/// <reference path="./types/node-shims.d.ts" />
import { defineConfig } from 'vitest/config';
import react from '@vitejs/plugin-react';
import path from 'node:path';
export default defineConfig({
    plugins: [react()],
    resolve: {
        alias: {
            '@app': path.resolve(__dirname, 'src/app'),
            '@store': path.resolve(__dirname, 'src/store'),
            '@services': path.resolve(__dirname, 'src/services'),
            '@ui-kit': path.resolve(__dirname, '../packages/ui-kit/src'),
            // Ensure deps inside ui-kit resolve correctly
            'clsx': path.resolve(__dirname, 'node_modules/clsx')
        }
    },
    test: {
        environment: 'jsdom',
        setupFiles: path.resolve(__dirname, 'src/test/setup.ts'),
        globals: true
    }
});
