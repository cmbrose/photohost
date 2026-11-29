import { mount } from 'svelte';
import App from './App.svelte';
import './style.css';

mount(App, { target: document.getElementById('app') });

// Lets a browser that has used the app show the maintenance page even when the
// whole server is off. Secure origins only (localhost, Tailscale HTTPS); on the
// plain-HTTP LAN address navigator.serviceWorker does not exist. Scope /photos
// without a slash also covers the bookmark /photos.
if ('serviceWorker' in navigator) {
  addEventListener('load', () => {
    navigator.serviceWorker
      .register('/photos/_unavailable/sw.js', { scope: '/photos' })
      .catch(() => {});
  });
}
