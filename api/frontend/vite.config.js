import { defineConfig } from 'vite';
import { svelte } from '@sveltejs/vite-plugin-svelte';

export default defineConfig({
  base: '/photos/',
  plugins: [svelte()],
  server: { proxy: { '/photos/api': 'http://127.0.0.1:8000', '/photos/media': 'http://127.0.0.1:8000' } },
});
