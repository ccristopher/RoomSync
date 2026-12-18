import { resolve } from 'node:path';
import react from '@vitejs/plugin-react';
import { defineConfig } from 'vite';

export default defineConfig({
  root: resolve(import.meta.dirname, '../../showcase'),
  publicDir: resolve(import.meta.dirname, 'public'),
  plugins: [react()],
  base: './',
  build: {
    outDir: resolve(import.meta.dirname, '../../dist/showcase'),
    emptyOutDir: true,
  },
});
