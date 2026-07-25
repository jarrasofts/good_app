/// <reference types="vitest" />
import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import path from 'node:path';

/**
 * Vite configuration.
 *
 * Two environments to keep straight:
 *
 * - `npm run dev` -- Vite's dev server on :5173 proxies API traffic to the
 *   backend on :8000. The proxy (rather than a cross-origin call) means the
 *   browser sees a same-origin app in development, so CORS behaves identically
 *   to production and cannot mask a misconfiguration.
 *
 * - `npm run build` -- a static bundle served by nginx, which does the same
 *   proxying (see docker/nginx.conf). `VITE_API_BASE_URL` therefore defaults to
 *   the empty string: same-origin relative URLs.
 */
export default defineConfig(({ mode }) => ({
  plugins: [react()],

  resolve: {
    alias: {
      // `@/components/Foo` instead of `../../../components/Foo`. Deep relative
      // imports are the first thing that rots when files move.
      '@': path.resolve(__dirname, './src'),
    },
  },

  server: {
    port: 5173,
    // Bind on all interfaces so the dev server is reachable from a container.
    host: true,
    strictPort: true,
    proxy: {
      '/api': {
        target: process.env.VITE_DEV_API_TARGET ?? 'http://localhost:8000',
        changeOrigin: true,
      },
      // The redirect endpoint, so a short link can be tested end to end from
      // the dev server without leaving localhost:5173.
      '^/[a-zA-Z0-9_-]{3,32}$': {
        target: process.env.VITE_DEV_API_TARGET ?? 'http://localhost:8000',
        changeOrigin: true,
      },
    },
  },

  build: {
    outDir: 'dist',
    // Source maps in production: they make Sentry/console stack traces readable.
    // Served by nginx behind an internal-only location -- see nginx.conf.
    sourcemap: mode !== 'production' ? true : 'hidden',
    // Warn early if a bundle grows past what a 3G first paint can afford.
    chunkSizeWarningLimit: 500,
    rollupOptions: {
      output: {
        // Split the framework out of the app chunk: React changes rarely, so a
        // returning visitor re-downloads only our code after a deploy.
        manualChunks: {
          'react-vendor': ['react', 'react-dom', 'react-router-dom'],
          'http-vendor': ['axios'],
        },
      },
    },
  },

  test: {
    globals: true,
    environment: 'jsdom',
    setupFiles: ['./src/test/setup.ts'],
    css: false,
    restoreMocks: true,
    coverage: {
      provider: 'v8',
      reporter: ['text', 'lcov'],
      exclude: ['src/test/**', 'src/main.tsx', 'src/types/**', '**/*.d.ts'],
      thresholds: {
        lines: 70,
        functions: 70,
        branches: 70,
        statements: 70,
      },
    },
  },
}));
