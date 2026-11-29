// Shows the maintenance page when the server cannot be reached at all (for example while the
// whole PhotoHost environment is stopped). It never caches the app or any API response.
//
// Scope is /photos, not /photos/, so the bookmark without a trailing slash is covered too. That makes
// the scope a string prefix, so it also reaches /photosfoo: this worker answers only /photos,
// /photos/... and its own directory, and leaves every other path to the network.
'use strict';
const PREFIX = 'photohost-unavailable-';
const CACHE = `${PREFIX}v1`;
const BASE = '/photos/_unavailable/';
const SHELL = [BASE, `${BASE}unavailable.css`, `${BASE}unavailable.js`];
const NAVIGATION_TIMEOUT = 12000;
const REFRESH_TIMEOUT = 8000;
const NOT_PAGES = /^\/photos\/(api|media|assets)\//;

const inScope = (path) => path === '/photos' || path.startsWith('/photos/');
const appRequest = (event, path) => path.startsWith(BASE) || (event.request.mode === 'navigate' && inScope(path));
// Only this worker's own cache is read or pruned: the origin's storage is shared with other sites.
const fromOwnCache = async (key) => (await caches.open(CACHE)).match(key);

// The page's own files come from the cache first, so a server that accepts connections but never answers
// cannot leave the page unstyled and inert. They are refreshed in the background, within a time limit.
async function serveShell(event, request, path) {
  const cache = await caches.open(CACHE);
  const cached = await cache.match(path);
  if (!cached) return fetch(request);
  event.waitUntil((async () => {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), REFRESH_TIMEOUT);
    try {
      const response = await fetch(request.url, { cache: 'no-cache', signal: controller.signal });
      if (response.ok) await cache.put(path, response);
    } catch {
      // The cached copy keeps serving.
    } finally {
      clearTimeout(timer);
    }
  })());
  return cached;
}

self.addEventListener('install', (event) => {
  // Where supported, only pages and this directory wake the worker; photo and API
  // requests go straight to the network.
  try {
    event.addRoutes({
      condition: {
        not: {
          or: [
            { requestMode: 'navigate', urlPattern: '/photos' },
            { requestMode: 'navigate', urlPattern: '/photos/*' },
            { urlPattern: `${BASE}*` },
          ],
        },
      },
      source: 'network',
    });
  } catch {
    // Without static routing every request in scope passes through the fetch handler below.
  }
  event.waitUntil((async () => {
    const cache = await caches.open(CACHE);
    await Promise.all(SHELL.map(async (url) => {
      const response = await fetch(url, { cache: 'reload' });
      if (!response.ok) throw new Error(`${url} ${response.status}`);
      await cache.put(url, response);
    }));
  })());
});

self.addEventListener('activate', (event) => {
  // Older versions of this worker's cache only.
  event.waitUntil(caches.keys().then((keys) => Promise.all(
    keys.filter((key) => key.startsWith(PREFIX) && key !== CACHE).map((key) => caches.delete(key)))));
});

const withTimeout = (promise, ms) => new Promise((resolve, reject) => {
  const timer = setTimeout(() => reject(new Error('timeout')), ms);
  promise.then((value) => { clearTimeout(timer); resolve(value); }, (error) => { clearTimeout(timer); reject(error); });
});

self.addEventListener('fetch', (event) => {
  const { request } = event;
  const url = new URL(request.url);
  if (request.method !== 'GET' || url.origin !== location.origin || !appRequest(event, url.pathname)) return;
  if (url.pathname.startsWith(BASE)) {
    if (!SHELL.includes(url.pathname)) return;
    event.respondWith(serveShell(event, request, url.pathname));
    return;
  }
  if (NOT_PAGES.test(url.pathname)) return;
  event.respondWith((async () => {
    try {
      return await withTimeout(fetch(request), NAVIGATION_TIMEOUT);
    } catch (error) {
      return (await fromOwnCache(BASE)) || Promise.reject(error);
    }
  })());
});
