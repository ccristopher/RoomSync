import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

const apiProxy = {
  '^/api/v1/(state|control-session|mode|master|power|chill|autopilot|fixture-trim|fixture-color|fixture-connection|dev/simulator)$':
    {
      target: 'http://127.0.0.1:8765',
      changeOrigin: false,
    },
};

export default defineConfig({
  plugins: [react()],
  base: './',
  build: {
    outDir: '../roomsync/_ui',
    emptyOutDir: true,
  },
  preview: {
    host: '127.0.0.1',
    port: 4173,
    strictPort: true,
    proxy: apiProxy,
  },
  server: {
    host: '127.0.0.1',
    strictPort: true,
    proxy: apiProxy,
  },
});
