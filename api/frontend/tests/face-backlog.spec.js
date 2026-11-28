import { test, expect } from '@playwright/test';
import { mockPeople } from './people-fixture.js';

const alex = { person_id: 1, name: 'Alex', photo_count: 1 };
const groups = count => Array.from({ length: count }, (_, i) => ({
  person_id: null, cluster_id: i + 1, cover_face_id: i + 1, photo_count: 1,
}));

test.describe('phone People page during cutover', () => {
  test.use({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });

  test('both page reads recover after a five-second gateway outage without showing an alert', async ({ page }) => {
    await mockPeople(page, () => [alex, ...groups(1)]);
    const calls = new Map();
    let start;
    await page.route(/\/photos\/api\/people(?:\/unknown)?\?/, route => {
      const { pathname } = new URL(route.request().url());
      calls.set(pathname, (calls.get(pathname) || 0) + 1);
      start ??= Date.now();
      if (Date.now() - start < 5000) return route.fulfill({ status: 502, contentType: 'text/html', body: 'Bad Gateway' });
      return route.fallback();
    });
    await page.addInitScript(() => {
      window.pageAlerts = [];
      new MutationObserver(() => {
        const alert = document.querySelector('[role=alert]');
        if (alert) window.pageAlerts.push(alert.textContent);
      }).observe(document, { childList: true, subtree: true });
    });
    await page.goto('/photos/#people');
    await expect(page.getByText('Loading…', { exact: true })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Is this Alex?' })).toBeVisible({ timeout: 11000 });
    await expect(page.getByRole('checkbox', { name: 'Select unknown face group 1' })).toBeVisible();
    expect([...calls.values()]).toEqual([4, 4]);
    expect(await page.evaluate(() => window.pageAlerts)).toEqual([]);
    expect(await page.locator('main').evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
    await page.getByRole('link', { name: 'Open full face backlog' }).tap();
    await expect(page.locator('.face-select')).toHaveCount(1);
    await page.getByRole('button', { name: 'Return to People' }).tap();
    await expect(page.getByRole('button', { name: 'Is this Alex?' })).toBeVisible();
  });

  test('exhausted page reads still show the last gateway error', async ({ page }) => {
    await mockPeople(page, () => [alex, ...groups(1)]);
    let reads = 0;
    await page.route('**/people?named_only=true', r => {
      reads++;
      return r.fulfill({ status: 503, body: 'Service Unavailable' });
    });
    await page.goto('/photos/#people');
    await expect(page.getByRole('alert')).toContainText('Service Unavailable', { timeout: 11000 });
    expect(reads).toBe(4);
  });

  test('a failed assignment POST is not replayed', async ({ page }) => {
    await page.clock.install();
    await mockPeople(page, () => [alex, ...groups(1)]);
    let writes = 0;
    await page.route('**/people/1/merge', r => {
      expect(r.request().method()).toBe('POST');
      writes++;
      return r.fulfill({ status: 502, body: 'Bad Gateway' });
    });
    await page.goto('/photos/#people');
    await page.getByRole('checkbox', { name: 'Select unknown face group 1' }).check();
    await page.getByRole('combobox', { name: 'Assign to person' }).selectOption('1');
    await page.getByRole('button', { name: 'Assign selected' }).tap();
    await expect(page.getByRole('alert')).toContainText('Bad Gateway');
    await page.clock.fastForward(10000);
    expect(writes).toBe(1);
    await expect(page.getByRole('checkbox', { name: 'Select unknown face group 1' })).toBeChecked();
  });
});

test('People loads a bounded preview and the backlog can fetch all remaining pages', async ({ page }) => {
  const requests = [];
  page.on('request', request => {
    const url = new URL(request.url());
    if (url.pathname.endsWith('/people/unknown')) requests.push([Number(url.searchParams.get('limit')), url.searchParams.get('after')]);
  });
  let items = [alex, ...groups(1001)];
  await mockPeople(page, () => items);
  await page.route('**/people/1/merge', route => {
    const { cluster_ids } = route.request().postDataJSON();
    items = items.filter(item => !cluster_ids.includes(item.cluster_id));
    return route.fulfill({ json: { id: 1 } });
  });
  await page.goto('/photos/#people');
  await expect(page.locator('.face-select')).toHaveCount(24);
  await expect(page.locator('.person-card img').first()).toHaveAttribute('loading', 'lazy');
  expect(requests).toEqual([[24, null]]);
  await page.getByRole('checkbox', { name: 'Select unknown face group 24', exact: true }).check();
  await page.getByRole('combobox', { name: 'Assign to person' }).selectOption('1');
  await page.getByRole('button', { name: 'Assign selected' }).click();
  await expect(page.locator('.face-select')).toHaveCount(23);
  await page.getByRole('button', { name: 'Load more groups' }).click();
  await expect(page.getByRole('checkbox', { name: 'Select unknown face group 25', exact: true })).toBeVisible();
  expect(requests.at(-1)).toEqual([24, '1:24']);

  await page.getByRole('link', { name: 'Open full face backlog' }).click();
  await expect(page.locator('.face-select')).toHaveCount(100);
  await page.getByRole('button', { name: 'Load all groups' }).click();
  await expect(page.locator('.face-pagination').getByRole('status')).toHaveText('1000 of 1000 groups loaded');
  await expect(page.locator('.face-select')).toHaveCount(1000);
  expect(requests.slice(-10)).toEqual(Array.from({ length: 10 }, (_, i) => [100, i ? `1:${i * 100 + 1}` : null]));
  await page.goBack();
  await expect(page.getByRole('heading', { name: 'People', exact: true })).toBeVisible();
  await expect(page.locator('.face-select')).toHaveCount(24);
});

test('late face pages do not overwrite another route', async ({ page }) => {
  await mockPeople(page, () => [alex, ...groups(30)]);
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  await page.route('**/people/unknown?*after=*', async route => {
    await gate;
    return route.fulfill({ status: 503, json: { detail: 'Stale face request' } });
  });
  await page.goto('/photos/#people');
  const request = page.waitForRequest(/\/people\/unknown\?.*after=/);
  await page.getByRole('button', { name: 'Load more groups' }).click();
  await request;
  await page.getByRole('link', { name: 'Open full face backlog' }).click();
  await expect(page.locator('.face-select')).toHaveCount(30);
  const response = page.waitForResponse(/\/people\/unknown\?.*after=/);
  release();
  await response;
  await expect(page.getByRole('alert')).toHaveCount(0);
  await expect(page.locator('.face-pagination [role="status"]')).toHaveText('30 of 30 groups loaded');
});

test('face previews bound fan-out and drop queued work when leaving the backlog', async ({ page }) => {
  await mockPeople(page, () => [alex, ...groups(100)]);
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  const requests = [];
  await page.route('**/photos/media/face/*', async route => {
    requests.push(route.request().url());
    await gate;
    await route.fulfill({ contentType: 'image/svg+xml',
      body: '<svg xmlns="http://www.w3.org/2000/svg" width="256" height="256"/>' });
  });
  await page.goto('/photos/#face-backlog');
  await expect.poll(() => requests.length).toBe(4);
  await page.locator('.person-card').nth(50).scrollIntoViewIfNeeded();
  await page.waitForTimeout(200);
  expect(requests).toHaveLength(4);
  await page.getByRole('navigation', { name: 'Main navigation' }).getByRole('button', { name: 'People' }).click();
  await expect(page.getByRole('heading', { name: 'People', exact: true })).toBeVisible();
  // The new People page has its own visible previews; old queued groups must not start.
  release();
  await expect(page.locator('.person-card img').first()).toHaveJSProperty('complete', true);
  expect(requests.every(url => Number(new URL(url).pathname.split('/').at(-1)) < 25)).toBe(true);
});

test('a missing preview frees the slot and reports an error only after bounded retries', async ({ page }) => {
  await mockPeople(page, () => [alex, ...groups(24)]);
  await page.clock.install();
  let missing;
  const attempts = [];
  let requests = 0;
  await page.route('**/photos/media/face/*', route => {
    requests++;
    const url = new URL(route.request().url());
    missing ??= url.pathname;
    if (url.pathname === missing) {
      attempts.push(url.href);
      return route.fulfill({ status: 404 });
    }
    return route.fulfill({ contentType: 'image/svg+xml',
      body: '<svg xmlns="http://www.w3.org/2000/svg" width="256" height="256"/>' });
  });
  await page.goto('/photos/#face-backlog');
  await expect.poll(() => requests).toBeGreaterThan(4);
  await expect.poll(() => page.locator('.person-card img').evaluateAll(imgs => imgs.some(img => img.naturalWidth === 256))).toBe(true);
  await expect(page.getByRole('alert')).toHaveCount(0);
  await expect(page.getByRole('alert')).toContainText('Refresh this page to retry', { timeout: 11000 });
  expect(new Set(attempts).size).toBe(4);
  await page.clock.fastForward(60000);
  expect(attempts).toHaveLength(4);
});

test('only individually chosen decoded previews are attributed on bulk assignment', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  let items = [alex, ...groups(3)], write;
  await mockPeople(page, () => items);
  await page.route('**/photos/media/face/*', route => route.fulfill({ contentType: 'image/svg+xml',
    body: '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64"/>' }));
  await page.route('**/people/1/merge', route => {
    write = route.request().postDataJSON(); items = [alex];
    return route.fulfill({ json: { id: 1 } });
  });
  await page.goto('/photos/#face-backlog');
  await page.getByText('Bulk select', { exact: true }).click();
  await page.getByRole('button', { name: 'Select first 3 groups' }).click();
  const first = page.getByRole('checkbox', { name: 'Select unknown face group 1', exact: true });
  await first.uncheck();
  await expect(page.locator('img[data-preview-group="1"]')).toHaveJSProperty('naturalWidth', 64);
  await first.check();
  await page.getByRole('combobox', { name: 'Assign to person' }).selectOption('1');
  await page.getByRole('button', { name: 'Assign selected', exact: true }).click();
  await expect(first).toHaveCount(0);
  expect(write.preview_faces).toEqual({ 1: 1 });
  expect(write.cluster_ids.sort()).toEqual([1, 2, 3]);
});

test.describe('phone backlog', () => {
  test.use({ viewport: { width: 360, height: 740 }, hasTouch: true, isMobile: true });

  test('click to name keeps the chosen target and leaves failed groups retryable', async ({ page }) => {
    await mockPeople(page, () => [alex, ...groups(3)]);
    const assignments = [];
    await page.route('**/people/1/merge', route => {
      const { cluster_ids } = route.request().postDataJSON();
      assignments.push(cluster_ids);
      if (assignments.length === 2) return route.fulfill({ status: 409, json: { detail: 'Assignment conflict' } });
      return route.fulfill({ json: { id: 1 } });
    });
    await page.goto('/photos/#face-backlog');
    await page.getByRole('combobox', { name: 'Face assignment mode' }).selectOption('click');
    const target = page.getByRole('combobox', { name: 'Assign to person' });
    const group = id => page.getByRole('button', { name: `Assign unknown face group ${id}`, exact: true });
    await expect(group(1)).toBeDisabled();
    await target.selectOption('1');
    await group(1).tap();
    await expect(group(1)).toHaveCount(0);
    await expect(target).toHaveValue('1');
    await group(2).tap();
    await expect(page.getByRole('alert')).toContainText('Assignment conflict');
    await expect(group(2)).toBeEnabled();
    await group(2).tap();
    await expect(group(2)).toHaveCount(0);
    await expect(group(3)).toBeInViewport();
    expect(assignments).toEqual([[1], [2], [2]]);
    expect(await page.locator('.selection-bar').evaluate(node => node.scrollWidth <= node.clientWidth + 1)).toBe(true);
    await expect(page).toHaveURL(/#face-backlog$/);
  });
});
