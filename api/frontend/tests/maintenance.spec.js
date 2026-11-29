import { test, expect } from '@playwright/test';
import { textContrast } from './contrast.js';

// The fixture serves the same app on 18083 behind a switch (api/tests/browser_server.py): "stopped" refuses
// connections like a stopped environment, "stalled" accepts them and never answers, "unavailable" answers 503
// like the proxy with the API drained.
const control = 'http://127.0.0.1:18080/__test__/outage';
const lan = 'http://lan.test:18083';
const cannotReach = "PhotoHost can't be reached";

test.use({ baseURL: 'http://127.0.0.1:18083', serviceWorkers: 'allow', hasTouch: true, isMobile: true, viewport: { width: 390, height: 844 } });
test.describe.configure({ timeout: 60000 });

async function outage(request, state) {
  expect((await request.post(control, { data: state })).ok()).toBe(true);
}
test.afterEach(({ request }) => outage(request, { mode: 'up', build: null, notice: null }));

const appShell = page => page.locator('.app-shell');
const staticTitle = page => page.locator('#title');

// A browser that has used the app has the worker; it registers once the page has loaded.
async function prime(page) {
  await page.goto('/photos/');
  await expect(appShell(page)).toBeAttached();
  expect(await page.evaluate(async () => (await navigator.serviceWorker.ready).scope)).toBe('http://127.0.0.1:18083/photos');
}

async function expectStaticPage(page, title = cannotReach) {
  await expect(staticTitle(page)).toHaveText(title);
  await expect(staticTitle(page)).toBeInViewport({ ratio: 1 });
  await expect(page.getByRole('button', { name: 'Check now' })).toBeInViewport({ ratio: 1 });
  await expect(page.locator('#retry')).toHaveCSS('min-height', '44px');
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  expect(await page.locator('#status').evaluate(textContrast)).toBeGreaterThanOrEqual(4.5);
}

async function openPeople(page) {
  await page.getByRole('button', { name: 'Toggle navigation' }).click();
  await page.getByRole('navigation', { name: 'Main navigation' }).getByRole('button', { name: 'People' }).click();
}

const outageScreen = page => page.getByRole('alertdialog');
const peopleLoaded = page => page.waitForResponse(response => response.url().includes('/photos/api/people?named_only') && response.ok());

test('a browser that has used PhotoHost shows the page at /photos and /photos/ while everything is stopped', async ({ page, request }) => {
  await prime(page);
  await outage(request, { mode: 'stopped' });
  for (const path of ['/photos/', '/photos']) {
    await page.goto(path);
    await expectStaticPage(page);
    await expect(page.locator('#message')).toBeHidden();
  }
  await outage(request, { mode: 'up' });
  await expect(appShell(page)).toBeAttached({ timeout: 20000 });
  expect(new URL(page.url()).pathname).toBe('/photos/');
});

test('a listener that accepts connections but never answers still shows the styled page, and Check now is never stuck', async ({ page, request }) => {
  test.setTimeout(120000);
  await prime(page);
  await outage(request, { mode: 'stalled' });
  // The page's own files come from the worker's cache; only the navigation waits for its time limit, and the
  // load event only fires once the stylesheet and script have arrived.
  await page.goto('/photos', { timeout: 40000 });
  await expectStaticPage(page);
  const retry = page.getByRole('button', { name: 'Check now' });
  const status = page.locator('#status');
  await expect(status).toHaveText(/Last checked \d{1,2}:\d{2}/, { timeout: 25000 });
  await expect(retry).toBeEnabled();

  await retry.click();
  await expect(retry).toBeDisabled();
  await expect(retry).toBeEnabled({ timeout: 20000 });

  await outage(request, { mode: 'up' });
  await expect(appShell(page)).toBeAttached({ timeout: 40000 });
});

test('a page open when the listener stalls recovers by itself once it answers', async ({ page, request }) => {
  await outage(request, { mode: 'unavailable' });
  await page.goto('/photos/');
  await expectStaticPage(page);
  await outage(request, { mode: 'stalled' });
  await expect(page.locator('#status')).toHaveText(/Last checked/, { timeout: 25000 });
  await expect(page.getByRole('button', { name: 'Check now' })).toBeEnabled();
  await outage(request, { mode: 'up' });
  await expect(appShell(page)).toBeAttached({ timeout: 40000 });
});

test('a browser that never used PhotoHost cannot be helped while everything is stopped', async ({ page, request }) => {
  await outage(request, { mode: 'stopped' });
  await expect(page.goto('/photos/')).rejects.toThrow(/ERR_CONNECTION_REFUSED/);
});

test('the worker answers only /photos pages, never photos or API calls or other paths', async ({ page, request }) => {
  await prime(page);
  await outage(request, { mode: 'stopped' });
  await page.goto('/photos/');
  const outcomes = await page.evaluate(() => Promise.all(
    ['/photos/api/ready', '/photos/media/1/original', '/photos/assets/missing.js'].map(path => fetch(path).then(r => r.status, e => e.name))));
  expect(outcomes).toEqual(['TypeError', 'TypeError', 'TypeError']);
  await expect(page.goto('/photosfoo')).rejects.toThrow(/ERR_CONNECTION_REFUSED/);
});

test('installing the worker keeps other caches on the origin and never serves them', async ({ page, request }) => {
  await page.goto('/photos/api/health');
  await page.evaluate(async () => {
    for (const name of ['unrelated-app', 'photohost-unavailable-v0']) {
      await (await caches.open(name)).put('/photos/_unavailable/', new Response('POISON', { headers: { 'Content-Type': 'text/html' } }));
    }
  });
  await prime(page);
  await expect.poll(() => page.evaluate(async () => (await caches.keys()).sort()))
    .toEqual(['photohost-unavailable-v1', 'unrelated-app']);
  await outage(request, { mode: 'stopped' });
  await page.goto('/photos/');
  await expectStaticPage(page);
  await expect(page.locator('body')).not.toContainText('POISON');
});

test('API stopped: pages get the 503 page, then the owner notice, then the app returns by itself', async ({ page, request }) => {
  await outage(request, { mode: 'unavailable' });
  const response = await page.goto('/photos');
  expect(response.status()).toBe(503);
  expect(response.headers()).toMatchObject({ 'x-photohost-unavailable': '1', 'retry-after': '30', 'content-type': 'text/html', 'cache-control': 'no-store' });
  await expectStaticPage(page);

  const now = Date.now();
  await outage(request, {
    notice: { kind: 'maintenance', message: 'Moving the library to a larger disk.', since: new Date(now).toISOString(), until: new Date(now + 3600e3).toISOString() },
  });
  await page.getByRole('button', { name: 'Check now' }).click();
  await expectStaticPage(page, 'Down for maintenance');
  await expect(page.getByText('Moving the library to a larger disk.')).toBeVisible();
  await expect(page.getByText(/^Back around /)).toBeVisible();

  await outage(request, { mode: 'up', notice: null });
  await expect(appShell(page)).toBeAttached({ timeout: 20000 });
});

test('unavailable answers keep their declared type whatever the URL ends in or the client accepts', async ({ request }) => {
  await outage(request, { mode: 'unavailable' });
  const cases = [
    ['/photos/', 'text/html', 'text/html'],
    ['/photos/people', 'text/html,*/*', 'text/html'],
    ['/photos/api/ready', 'text/html', 'application/json'],
    ['/photos/assets/missing.js', '*/*', 'application/json'],
    ['/photos/media/1/original', 'text/html', 'application/json'],
    ['/photos/media/1/photo.jpg', 'image/*', 'application/json'],
    ['/photos/anything.png', '*/*', 'application/json'],
  ];
  for (const [path, accept, type] of cases) {
    const response = await request.get(path, { headers: { Accept: accept }, maxRedirects: 0 });
    expect([path, response.status(), response.headers()['content-type'], response.headers()['x-photohost-unavailable']])
      .toEqual([path, 503, type, '1']);
  }
});

test('plain-HTTP LAN tab: no worker, but a network failure shows one screen that clears itself', async ({ page, request }) => {
  await page.goto(`${lan}/photos/`);
  expect(await page.evaluate(() => [isSecureContext, 'serviceWorker' in navigator])).toEqual([false, false]);
  await expect(appShell(page)).toBeAttached();
  await page.evaluate(() => { window.sameDocument = true; });

  await outage(request, { mode: 'stopped' });
  await openPeople(page);
  const screen = outageScreen(page);
  await expect(screen.getByRole('heading', { name: cannotReach })).toBeFocused({ timeout: 20000 });
  await expect(screen.getByRole('heading')).toBeInViewport({ ratio: 1 });
  await expect(screen.getByRole('button', { name: 'Check now' })).toBeInViewport({ ratio: 1 });
  await expect(appShell(page)).toHaveAttribute('inert', '');
  await expect(screen.locator('.outage-status')).toHaveText(/^Checking again automatically\. Last checked \d{1,2}:\d{2}/);
  expect(await screen.locator('.outage-status').evaluate(textContrast)).toBeGreaterThanOrEqual(4.5);

  await outage(request, { mode: 'up' });
  const loaded = peopleLoaded(page);
  await screen.getByRole('button', { name: 'Check now' }).click();
  await loaded;
  await expect(screen).toHaveCount(0);
  await expect(appShell(page)).not.toHaveAttribute('inert');
  await expect(page.getByText('PhotoHost is unavailable.')).toHaveCount(0);
  expect(await page.evaluate(() => window.sameDocument)).toBe(true);
});

test('open tab: a proxy 503 shows the notice, and recovery says when PhotoHost was updated meanwhile', async ({ page, request }) => {
  await outage(request, { build: 'build-1' });
  await prime(page);
  await outage(request, { mode: 'unavailable' });
  await openPeople(page);
  const screen = outageScreen(page);
  await expect(screen.getByRole('heading', { name: cannotReach })).toBeVisible({ timeout: 20000 });

  await outage(request, { notice: { kind: 'maintenance', message: 'Back soon.', since: new Date().toISOString(), until: null } });
  await screen.getByRole('button', { name: 'Check now' }).click();
  await expect(screen.getByRole('heading', { name: 'Down for maintenance' })).toBeVisible();
  await expect(screen.getByText('Back soon.')).toBeVisible();

  await outage(request, { mode: 'up', build: 'build-2', notice: null });
  await screen.getByRole('button', { name: 'Check now' }).click();
  await expect(screen).toHaveCount(0);
  await expect(page.getByText('PhotoHost was updated.')).toBeVisible();
});

test('open tab: a hiccup that clears is retried quietly and never shows the outage screen', async ({ page }) => {
  await page.addInitScript(() => {
    window.outageSeen = false;
    new MutationObserver(() => { if (document.querySelector('.outage')) window.outageSeen = true; })
      .observe(document, { childList: true, subtree: true });
  });
  await prime(page);
  let failures = 0;
  await page.route('**/photos/api/people?named_only*', route => (failures++ < 1 ? route.abort() : route.continue()));
  const loaded = peopleLoaded(page);
  await openPeople(page);
  await loaded;
  expect(failures).toBeGreaterThan(1);
  expect(await page.evaluate(() => window.outageSeen)).toBe(false);
});
