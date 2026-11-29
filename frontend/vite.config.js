import { defineConfig } from 'vite';
import { svelte } from '@sveltejs/vite-plugin-svelte';

// `npm run build` writes the app into the Python package, so the server needs no Node.js.
// `npm run dev` serves it with hot reload and forwards /api to `archivist dev` on port 8470.
export default defineConfig({
  plugins: [svelte()],
  build: {
    outDir: '../archivist/web/static',
    emptyOutDir: true,
    assetsDir: 'assets',
    sourcemap: false,
    target: 'es2020',
  },
  server: {
    proxy: { '/api': { target: 'http://127.0.0.1:8470' } },
  },
});
