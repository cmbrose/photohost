import { test, expect } from '@playwright/test';
import { mockPeople } from './people-fixture.js';

test.use({ locale: 'en-US' });

test('phone Timeline keeps dates, sort and filters on one row as results change', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/photos/#library');
  const bar = page.locator('.grid-toolbar');
  const dates = bar.getByRole('button', { name: /dates/i });
  const sort = bar.getByRole('combobox', { name: 'Sort photos' });
  const filters = bar.getByRole('button', { name: 'Filters', exact: true });
  const checkRow = async () => {
    const boxes = [];
    for (const control of [dates, sort, filters]) {
      await expect(control).toBeInViewport({ ratio: 1 });
      const box = await control.boundingBox();
      expect(box.width).toBeGreaterThanOrEqual(44);
      expect(box.height).toBeGreaterThanOrEqual(44);
      boxes.push(box);
    }
    expect(new Set(boxes.map(box => box.y)).size).toBe(1);
    expect(boxes[0].x + boxes[0].width).toBeLessThanOrEqual(boxes[1].x);
    expect(boxes[1].x + boxes[1].width).toBeLessThanOrEqual(boxes[2].x);
    return boxes.map(({ x, width }) => ({ x, width }));
  };
  await expect(bar).toContainText('240 photos');
  const initialRow = await checkRow();
  await dates.click();
  const picker = page.getByRole('dialog', { name: 'Date range' });
  await picker.getByLabel('Start date').fill('2024-12-01');
  await picker.getByLabel('End date').fill('2024-12-03');
  await picker.getByRole('button', { name: 'Apply' }).click();
  await expect(bar.getByText(/2024-12-01 – 2024-12-03/)).toBeVisible();
  await sort.selectOption('recently_labeled');
  await filters.click();
  const dialog = page.getByRole('dialog', { name: 'Photo filters' });
  await dialog.getByLabel('Visibility').selectOption('junk');
  await dialog.getByRole('button', { name: 'Apply' }).click();
  await expect(page.getByRole('heading', { name: 'No photos', exact: true })).toBeVisible();
  await expect(sort).toHaveValue('recently_labeled');
  expect(await checkRow()).toEqual(initialRow);
});

test('phone photo grids share sorting without losing their search or album context', async ({ page, request }, testInfo) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const sort = page.getByRole('combobox', { name: 'Sort photos' });
  const common = ['Date taken: newest', 'Date taken: oldest', 'Date added: newest', 'Date added: oldest', 'Last updated', 'Recently labeled'];
  const checkChoices = async (...extra) => {
    await expect(sort.locator('option')).toHaveText([...extra, ...common]);
    await expect(sort).toBeInViewport({ ratio: 1 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  };
  await page.goto('/photos/#library');
  await checkChoices();
  for (const value of ['date_asc', 'added', 'added_asc', 'updated', 'recently_labeled']) {
    await sort.selectOption(value);
    await expect(sort).toHaveValue(value);
    await expect(page.locator('.photo-tile img').first()).toBeInViewport();
    await expect(page.locator('.month-heading').first()).toHaveCount(value === 'date_asc' ? 1 : 0);
  }
  const search = page.getByRole('textbox', { name: 'Search photos' });
  await search.fill('sunset');
  await search.press('Enter');
  await checkChoices('Best match');
  await expect(sort).toHaveValue('recently_labeled');
  await sort.selectOption('relevance');
  await expect(page.locator('.photo-tile img').first()).toHaveAttribute('alt', 'Photo 1');
  await sort.selectOption('date_asc');
  await expect(page.locator('.photo-tile img').first()).toHaveAttribute('alt', 'Photo 221');
  await expect(sort).toBeInViewport({ ratio: 1 });
  await page.screenshot({ path: testInfo.outputPath('text-search-oldest-390.png') });
  await page.reload();
  await expect(sort).toHaveValue('date_asc');
  await page.goBack();
  await expect(sort).toHaveValue('relevance');

  await page.goto('/photos/#places');
  await page.getByRole('button', { name: 'Open state Illinois, United States' }).click();
  await page.getByRole('button', { name: 'Open city Springfield, United States' }).click();
  await checkChoices();
  await sort.selectOption('added_asc');
  await expect(page.locator('.photo-tile img')).toHaveCount(2);

  await page.goto('/photos/#categories');
  await page.locator('.collection-card .collection-cover').first().click();
  await checkChoices();
  await sort.selectOption('updated');
  await expect(sort).toHaveValue('updated');
  await page.goto('/photos/#status');
  await page.getByRole('button', { name: /Browse purged/ }).click();
  await checkChoices();
  await sort.selectOption('recently_labeled');
  await expect(page.getByRole('heading', { name: 'No photos', exact: true })).toBeVisible();
  await page.goto('/photos/#face-backlog?cluster_id=1');
  await checkChoices();
  const album = await (await request.post('/photos/api/albums', { data: { name: 'Sort choices fixture' } })).json();
  try {
    await request.post(`/photos/api/albums/${album.id}/photos`, { data: { photo_ids: [3, 1] } });
    await page.goto('/photos/#albums');
    await page.locator('.collection-card').filter({ hasText: 'Sort choices fixture' }).getByRole('button').first().click();
    await checkChoices('Album order');
    await expect(sort).toHaveValue('album');
    const first = page.locator('.photo-tile img').first();
    await expect(first).toHaveAttribute('alt', 'Photo 3');
    await sort.selectOption('date_asc');
    await expect(first).toHaveAttribute('alt', 'Photo 1');
    await sort.selectOption('album');
    await expect(first).toHaveAttribute('alt', 'Photo 3');
  } finally {
    await request.delete(`/photos/api/albums/${album.id}`);
  }
});

test('a visible timeline thumbnail recovers after a five-second cutover without reloading', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  let path, started;
  const attempts = [];
  await page.route('**/photos/media/thumb/**', route => {
    const url = new URL(route.request().url());
    path ??= url.pathname;
    if (url.pathname !== path) return route.continue();
    started ??= Date.now();
    attempts.push(url.href);
    if (Date.now() - started < 5000) return route.fulfill({ status: 502 });
    return route.continue();
  });
  await page.goto('/photos/#library');
  await expect.poll(() => attempts.length).toBeGreaterThan(0);
  const thumbnail = page.locator(`.photo-tile img[src*="${path}"]`).first();
  await expect(thumbnail).toHaveAttribute('loading', 'lazy');
  await expect.poll(() => thumbnail.evaluate(img => img.naturalWidth), { timeout: 11000 }).toBeGreaterThan(0);
  expect(new Set(attempts).size).toBe(attempts.length);
  expect(attempts.length).toBeLessThanOrEqual(4);
});

test('status polls pause while hidden, refresh on return and do not overlap slow reads', async ({ page, request }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.clock.install();
  await page.clock.pauseAt(new Date(Date.now() + 1000));
  const status = await (await request.get('/photos/api/status')).json();
  let calls = 0;
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  await page.route('**/photos/api/status', async route => {
    calls++;
    if (calls === 4) {
      await gate;
      return route.fulfill({ status: 503, json: { detail: 'Temporary status failure' } });
    }
    return route.fulfill({ json: { ...status, counts: { ...status.counts, active: 100 + calls } } });
  });
  await page.goto('/photos/#status');
  const count = page.locator('.stat-card').filter({ hasText: 'In your library' }).locator('strong');
  await expect(count).toHaveText('101');
  await page.clock.runFor(10000);
  await expect(count).toHaveText('102');
  const visibility = hidden => page.evaluate(value => {
    Object.defineProperty(document, 'hidden', { configurable: true, get: () => value });
    document.dispatchEvent(new Event('visibilitychange'));
  }, hidden);
  await visibility(true);
  await page.clock.runFor(60000);
  expect(calls).toBe(2);
  await visibility(false);
  await expect(count).toHaveText('103');
  await page.clock.runFor(10000);
  await expect.poll(() => calls).toBe(4);
  await page.clock.runFor(20000);
  expect(calls).toBe(4);
  const failed = page.waitForResponse(response => response.url().endsWith('/photos/api/status') && response.status() === 503);
  release();
  await failed;
  await page.clock.runFor(1);
  await expect(count).toHaveText('103');
  await page.clock.runFor(10000);
  await expect(count).toHaveText('105');
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(count).toHaveText('106');
  await page.getByRole('button', { name: 'Toggle navigation' }).click();
  await page.getByRole('button', { name: 'Timeline', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Timeline', exact: true })).toBeVisible();
  await visibility(true);
  await visibility(false);
  await page.clock.runFor(10000);
  expect(calls).toBe(6);
});

test('pending sign-in keeps its code while hidden and checks completion on return', async ({ page }) => {
  await page.clock.install();
  await page.clock.pauseAt(new Date(Date.now() + 1000));
  await page.route('**/photos/api/auth/device-code', route => route.fulfill({
    json: { user_code: 'TEST-CODE', verification_uri: 'https://example.invalid/signin', expires_in: 600 },
  }));
  let polls = 0;
  await page.route('**/photos/api/status', route => {
    polls++;
    return route.fulfill({ json: { auth: { state: 'signed_in' } } });
  });
  await page.goto('/photos/#sources');
  await page.getByRole('button', { name: 'Sign in to OneDrive', exact: true }).click();
  await expect(page.getByText('TEST-CODE', { exact: true })).toBeVisible();
  await page.evaluate(() => {
    Object.defineProperty(document, 'hidden', { configurable: true, get: () => true });
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await page.clock.runFor(30000);
  expect(polls).toBe(0);
  await expect(page.getByText('TEST-CODE', { exact: true })).toBeVisible();
  await page.evaluate(() => {
    Object.defineProperty(document, 'hidden', { configurable: true, get: () => false });
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await expect(page.getByText('TEST-CODE', { exact: true })).toHaveCount(0);
  await expect(page.getByRole('status')).toContainText('Connected to OneDrive');
  await page.clock.runFor(10000);
  expect(polls).toBe(1);
});

for (const width of [1280, 390]) {
  test(`People and @name search open one person page that sorts recent labels at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    const photos = (await (await page.request.get('/photos/api/photos?limit=240')).json()).items.slice(0, 170);
    const requests = [];
    const alex = { person_id: 1, name: 'Alex', cover_face_id: 1, photo_count: 170 };
    await mockPeople(page, () => [alex]);
    await page.route('**/photos/api/people', route => route.fulfill({ json: { items: [alex] } }));
    await page.route('**/photos/api/face-check', route => route.fulfill({ json: { show_banner: false } }));
    await page.route('**/photos/api/search?*', route => {
      const params = new URL(route.request().url()).searchParams;
      requests.push(Object.fromEntries(params));
      expect(params.get('q').trim()).toBe('@"Alex"');
      const sort = params.get('sort') || 'date';
      const items = sort === 'recently_labeled' ? [...photos].reverse() : photos;
      const offset = Number(params.get('offset') || 0);
      return route.fulfill({ json: {
        items: items.slice(offset, offset + Number(params.get('limit') || 100)), total: items.length,
        text: '', people: [{ id: 1, name: 'Alex' }], sort, sorts: ['date', 'recently_labeled'],
      } });
    });
    const heading = page.getByRole('heading', { name: 'Alex', exact: true });
    const sort = page.getByRole('combobox', { name: 'Sort photos' });
    const search = page.getByRole('textbox', { name: 'Search photos' });
    await page.goto('/photos/#people');
    await page.getByRole('button', { name: 'Alex', exact: true }).click();
    await expect(page).toHaveURL(/#search\?q=%40%22Alex%22$/);
    await expect(heading).toBeVisible();
    await expect(search).toHaveValue('@"Alex"');
    await expect(sort).toHaveValue('date');
    await expect(page.locator('.month-heading').first()).toBeVisible();
    await sort.selectOption('recently_labeled');
    await expect(page).toHaveURL(/#search\?sort=recently_labeled&q=%40%22Alex%22$/);
    await expect(page.locator('.photo-tile img').first()).toHaveAttribute('alt', `Photo ${photos.at(-1).id}`);
    await expect(page.locator('.month-heading')).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Load more photographs' })).toBeEnabled();
    await page.locator('.gallery-viewport').evaluate(node => { node.scrollTop = node.scrollHeight; });
    await expect(page.locator('.load-more')).toHaveCount(0);
    expect(requests.at(-1)).toMatchObject({ q: '@"Alex"', sort: 'recently_labeled', offset: '150' });
    await page.reload();
    await expect(sort).toHaveValue('recently_labeled');
    await expect(page.locator('.photo-tile img').first()).toHaveAttribute('alt', `Photo ${photos.at(-1).id}`);
    await sort.selectOption('date');
    await expect(page.locator('.month-heading').first()).toBeVisible();
    await page.goBack();
    await expect(sort).toHaveValue('recently_labeled');
    await expect(page.locator('.month-heading')).toHaveCount(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    // Typing the name lands on the same page, with the same sort control.
    await page.evaluate(() => { location.hash = '#library'; });
    await expect(page.getByRole('heading', { name: 'Timeline', exact: true })).toBeVisible();
    await search.fill('@Al');
    await expect(page.getByRole('option', { name: 'Alex' })).toBeVisible();
    await search.press('Enter');
    await search.press('Enter');
    await expect(page).toHaveURL(/#search\?q=%40%22Alex%22(\+|%20)$/);
    await expect(heading).toBeVisible();
    await expect(sort).toHaveValue('date');
    await expect(page.locator('.month-heading').first()).toBeVisible();
    await sort.selectOption('recently_labeled');
    await expect(page.locator('.photo-tile img').first()).toHaveAttribute('alt', `Photo ${photos.at(-1).id}`);
    // Old person links redirect to the same search page.
    await page.evaluate(() => { location.hash = '#people?person_id=1&sort=recently_labeled'; });
    await expect(page).toHaveURL(/#search\?sort=recently_labeled&q=%40%22Alex%22$/);
    await expect(sort).toHaveValue('recently_labeled');
    await expect(heading).toBeVisible();
  });
}

test('People opens a person who shares a name as the same search page by id at 390px', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const photos = (await (await page.request.get('/photos/api/photos?limit=40')).json()).items;
  const requests = [];
  const people = [{ person_id: 1, name: 'Alex', cover_face_id: 1, photo_count: 1 }, { person_id: 2, name: 'alex', cover_face_id: 2, photo_count: 40 }];
  await mockPeople(page, () => people);
  await page.route('**/photos/api/people', route => route.fulfill({ json: { items: people } }));
  await page.route('**/photos/api/face-check', route => route.fulfill({ json: { show_banner: false } }));
  await page.route('**/photos/api/search?*', route => {
    const params = new URL(route.request().url()).searchParams;
    requests.push(Object.fromEntries(params));
    const sort = params.get('sort') || 'date';
    const items = sort === 'recently_labeled' ? [...photos].reverse() : photos;
    return route.fulfill({ json: {
      items, total: items.length, text: '', people: [{ id: 2, name: 'alex' }], sort, sorts: ['date', 'recently_labeled'],
    } });
  });
  const sort = page.getByRole('combobox', { name: 'Sort photos' });
  await page.goto('/photos/#people');
  await page.getByRole('button', { name: 'alex', exact: true }).click();
  await expect(page).toHaveURL(/#search\?person_id=2$/);
  await expect(page.getByRole('heading', { name: 'alex', exact: true })).toBeVisible();
  await expect(page.getByRole('textbox', { name: 'Search photos' })).toHaveValue('');
  await expect(sort).toHaveValue('date');
  await expect(page.locator('.month-heading').first()).toBeVisible();
  await sort.selectOption('recently_labeled');
  await expect(page).toHaveURL(/#search\?person_id=2&sort=recently_labeled$/);
  await expect(page.locator('.photo-tile img').first()).toHaveAttribute('alt', `Photo ${photos.at(-1).id}`);
  await expect(page.locator('.month-heading')).toHaveCount(0);
  expect(requests.length).toBeGreaterThanOrEqual(2);
  expect(requests.every(request => request.person_id === '2' && !request.q)).toBe(true);
  await expect(sort).toBeInViewport();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test('phone Timeline replaces a month with either date bound and restores it from history', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/photos/#library?month=2024-12');
  const toolbar = page.locator('.grid-toolbar');
  const dates = toolbar.getByRole('button', { name: /Dates/i });
  const picker = page.getByRole('dialog', { name: 'Date range' });
  const start = picker.getByLabel('Start date');
  const end = picker.getByLabel('End date');
  const apply = picker.getByRole('button', { name: 'Apply' });
  await dates.click();
  await expect(start).toHaveValue('2024-12-01');
  await expect(end).toHaveValue('2024-12-31');
  await start.fill('2024-12-19');
  await end.fill('');
  await expect(apply).toBeInViewport({ ratio: 1 });
  await apply.click();
  await expect(page).toHaveURL(/#library\?start_date=2024-12-19$/);
  await expect(dates).toHaveAccessibleName('Dates: From Dec 19, 2024');
  await expect(toolbar.locator('.grid-count')).toHaveText('2 photos · From Dec 19, 2024');
  await dates.click();
  await start.fill('');
  await end.fill('2024-01-03');
  await apply.click();
  await expect(page).toHaveURL(/#library\?end_date=2024-01-03$/);
  await expect(toolbar.locator('.grid-count')).toHaveText('3 photos · Until Jan 3, 2024');
  await expect(page.getByRole('button', { name: 'Return to Timeline · From Dec 19, 2024' })).toBeVisible();
  await page.reload();
  await expect(dates).toHaveAccessibleName('Dates: Until Jan 3, 2024');
  await dates.click();
  await expect(start).toHaveValue('');
  await expect(end).toHaveValue('2024-01-03');
  await end.fill('');
  await apply.click();
  await expect(page).toHaveURL(/#library$/);
  await expect(toolbar.locator('.grid-count')).toHaveText('240 photos');
  await page.goBack();
  await expect(toolbar.locator('.grid-count')).toHaveText('3 photos · Until Jan 3, 2024');
});

for (const width of [1280, 360]) {
  test(`timeline date range applies and resets at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 800 });
    await page.goto('/photos/#library');
    const toolbar = page.locator('.grid-toolbar');
    await expect(toolbar).toContainText('240 photos');
    await toolbar.getByRole('button', { name: 'All dates' }).click();
    const picker = page.getByRole('dialog', { name: 'Date range' });
    const start = picker.getByLabel('Start date');
    const end = picker.getByLabel('End date');
    await expect(picker).toBeInViewport({ ratio: 1 });
    await start.fill('2024-12-02');
    await end.fill('2024-12-01');
    await picker.getByRole('button', { name: 'Apply' }).click();
    await expect(picker.getByRole('alert')).toHaveText('End date must be on or after start date.');
    await end.fill('2024-12-03');
    await picker.getByRole('button', { name: 'Apply' }).click();
    await expect(picker).toBeHidden();
    await expect(toolbar).toContainText('2 photos');
    const activeRange = toolbar.getByRole('button', { name: 'Dec 2, 2024 – Dec 3, 2024' });
    await activeRange.click();
    await expect(start).toHaveValue('2024-12-02');
    await end.fill('2024-12-05');
    await page.keyboard.press('Escape');
    await expect(picker).toBeHidden();
    await expect(activeRange).toBeFocused();
    await expect(toolbar).toContainText('2 photos');
    await activeRange.click();
    await expect(end).toHaveValue('2024-12-03');
    await picker.getByRole('button', { name: 'All dates' }).click();
    await expect(toolbar).toContainText('240 photos');
    await page.goBack();
    await expect(activeRange).toBeVisible();
    await expect(toolbar).toContainText('2 photos');
  });
}

for (const width of [1280, 390]) {
  test(`person mentions suggest spaced names, paginate, and restore history at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    const photos = (await (await page.request.get('/photos/api/photos?limit=240')).json()).items;
    const requests = [];
    await page.route('**/photos/api/search?*', route => {
      const query = new URL(route.request().url()).searchParams;
      requests.push(query.get('q'));
      const matching = query.get('q').includes('Taylor James') ? photos.slice(0, 170) : photos;
      const offset = Number(query.get('offset') || 0);
      return route.fulfill({ json: {
        items: matching.slice(offset, offset + Number(query.get('limit') || 100)), total: matching.length,
      } });
    });
    await page.route('**/photos/api/people', route => route.fulfill({ json: { items: [
      { person_id: 1, name: 'Alex Smith' }, { person_id: 2, name: 'Taylor Jones' },
      { person_id: 3, name: 'Taylor James' },
      { person_id: null, cluster_id: 3 },
    ] } }));
    await page.goto('/photos/');
    await expect(page.getByRole('button', { name: 'Find people', exact: true })).toHaveCount(0);
    await expect(page.getByRole('combobox', { name: 'Add person to search' })).toHaveCount(0);
    const search = page.getByRole('textbox', { name: 'Search photos' });
    await search.fill('@');
    await expect(page.getByRole('listbox').getByRole('option')).toHaveCount(3);
    await search.fill('@Alex S');
    await expect(page.getByRole('option', { name: 'Alex Smith' })).toBeVisible();
    await search.press('Enter');
    await expect(search).toHaveValue('@"Alex Smith" ');
    expect(requests).toEqual([]);
    await search.press('Enter');
    await expect(page.locator('.grid-toolbar')).toContainText('240');
    await search.press('End');
    await search.pressSequentially('@Taylor');
    await expect(page.getByRole('listbox').getByRole('option')).toHaveCount(2);
    await search.press('ArrowDown');
    await search.press('Enter');
    await expect(search).toHaveValue('@"Alex Smith" @"Taylor James" ');
    await search.press('Enter');
    await expect(page.locator('.grid-toolbar')).toContainText('170');
    expect(requests.at(-1)).toBe('@"Alex Smith" @"Taylor James" ');
    await expect(page.getByRole('button', { name: 'Load more photographs' })).toBeVisible();
    await search.fill('unsent @"Tay');
    await page.locator('.gallery-viewport').evaluate(node => { node.scrollTop = node.scrollHeight; });
    await expect(page.locator('.load-more')).toHaveCount(0);
    expect(requests.at(-1)).toBe('@"Alex Smith" @"Taylor James" ');
    await page.reload();
    await expect(page.locator('.grid-toolbar')).toContainText('170');
    await expect(search).toHaveValue('@"Alex Smith" @"Taylor James" ');
    await search.fill('@Taylor J');
    await expect(page.getByRole('option', { name: 'Taylor Jones' })).toBeVisible();
    await page.getByRole('option', { name: 'Taylor Jones' }).click();
    await expect(search).toHaveValue('@"Taylor Jones" ');
    await search.press('Enter');
    await expect(page.locator('.grid-toolbar')).toContainText('240');
    await page.goBack();
    await expect(page.locator('.grid-toolbar')).toContainText('170');
    await expect(search).toHaveValue('@"Alex Smith" @"Taylor James" ');
    await search.fill('sunset @"Alex Smith" beach');
    await search.evaluate(input => { input.focus(); input.setSelectionRange(12, 12); });
    await search.press('ArrowLeft');
    await expect(page.getByRole('option', { name: 'Alex Smith' })).toBeVisible();
    await search.press('Enter');
    await expect(search).toHaveValue('sunset @"Alex Smith" beach');
    await search.press('End');
    await search.press('Enter');
    await expect.poll(() => requests.at(-1)).toBe('sunset @"Alex Smith" beach');
    await search.fill('@Taylor');
    await expect(page.getByRole('listbox')).toBeVisible();
    await search.press('Escape');
    await expect(page.getByRole('listbox')).toHaveCount(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  });
}

for (const width of [1280, 390]) {
  for (const addition of ['word', 'person']) {
    test(`editing a recently labeled search with another ${addition} preserves sorting at ${width}px`, async ({ page }, testInfo) => {
      await page.setViewportSize({ width, height: 844 });
      const photos = (await (await page.request.get('/photos/api/photos?limit=2')).json()).items;
      const initialQuery = '@"Sort Browser"';
      const editedQuery = addition === 'word' ? `${initialQuery} beach` : `${initialQuery} @"Other Browser"`;
      const requests = [];
      await page.route('**/photos/api/search?*', route => {
        const values = new URL(route.request().url()).searchParams;
        const q = values.get('q');
        const recent = values.get('sort') === 'recently_labeled';
        requests.push(Object.fromEntries(values));
        const broadened = q === editedQuery;
        const sort = recent ? 'recently_labeled' : broadened && addition === 'word' ? 'relevance' : 'date';
        return route.fulfill({ json: {
          items: broadened && addition === 'person' ? [] : recent ? [...photos].reverse() : photos,
          total: broadened && addition === 'person' ? 0 : photos.length,
          people: [{ id: 1, name: 'Sort Browser' }, ...(broadened && addition === 'person' ? [{ id: 2, name: 'Other Browser' }] : [])],
          text: broadened && addition === 'word' ? 'beach' : '', sort,
          sorts: [...(broadened && addition === 'word' ? ['relevance'] : []), 'date', 'recently_labeled'],
        } });
      });
      const fixedFilters = { start_date: '2024-01-01', end_date: '2024-12-31', visibility: 'all', original_state: 'present' };
      const fragment = new URLSearchParams({ ...fixedFilters, q: initialQuery });
      await page.goto(`/photos/#search?${fragment}`);
      const search = page.getByRole('textbox', { name: 'Search photos' });
      const sort = page.getByRole('combobox', { name: 'Sort photos' });
      await sort.selectOption('recently_labeled');
      await expect(page.locator('.photo-tile img').first()).toHaveAttribute('alt', `Photo ${photos.at(-1).id}`);
      await search.fill(editedQuery);
      await search.press('Enter');
      await expect(page.locator('.spinner')).toHaveCount(0);
      await expect(page.getByRole('alert')).toHaveCount(0);
      await expect(page.locator('.grid-toolbar')).toContainText(addition === 'person' ? '0 matches' : '2 matches');
      await expect(sort).toHaveValue('recently_labeled');
      expect(requests.filter(request => request.q === editedQuery)).toEqual([
        expect.objectContaining({ ...fixedFilters, q: editedQuery, sort: 'recently_labeled' }),
      ]);
      if (addition === 'person') await expect(page.getByRole('heading', { name: 'No matching photos' })).toBeVisible();
      else await expect(page.locator('.photo-tile img').first()).toBeInViewport();
      await expect(search).toBeInViewport();
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
      if (width === 390) await page.screenshot({ path: testInfo.outputPath(`edited-${addition}-390.png`) });
      const submittedUrl = page.url();
      const beforeRefresh = requests.length;
      await search.press('Enter');
      await expect.poll(() => requests.length).toBe(beforeRefresh + 1);
      await expect(page).toHaveURL(submittedUrl);
      await expect(page.getByRole('alert')).toHaveCount(0);
      await page.reload();
      await expect(search).toHaveValue(editedQuery);
      await expect(page).toHaveURL(submittedUrl);
      await page.goBack();
      await expect(search).toHaveValue(initialQuery);
      await expect(sort).toHaveValue('recently_labeled');
      await expect(page.locator('.photo-tile img').first()).toHaveAttribute('alt', `Photo ${photos.at(-1).id}`);
      await page.goForward();
      await expect(search).toHaveValue(editedQuery);
      await expect(sort).toHaveValue('recently_labeled');
    });
  }
}

test('edited one-person searches keep an applicable recent sort and filters at 390px', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const photo = await (await page.request.get('/photos/api/photos/1')).json();
  const requests = [];
  await page.route('**/photos/api/search?*', route => {
    const values = new URL(route.request().url()).searchParams;
    requests.push(Object.fromEntries(values));
    return route.fulfill({ json: {
      items: [photo], total: 1, text: '', people: [{ id: 1, name: 'Sort Browser' }],
      sort: values.get('sort') || 'date', sorts: ['date', 'recently_labeled'],
    } });
  });
  const search = page.getByRole('textbox', { name: 'Search photos' });
  const sort = page.getByRole('combobox', { name: 'Sort photos' });
  await page.goto('/photos/#search?month=2024-12&person_id=1&sort=recently_labeled');
  await expect(sort).toHaveValue('recently_labeled');
  for (const q of ['@"Sort Browser"', '@Sort Browser', '@"Sort Browser" @"Sort Browser"']) {
    await search.fill(q);
    await search.press('Enter');
    await expect(sort).toHaveValue('recently_labeled');
    await expect.poll(() => requests.at(-1)).toMatchObject({ q, month: '2024-12', person_id: '1', sort: 'recently_labeled' });
    const values = new URLSearchParams(new URL(page.url()).hash.split('?')[1]);
    expect(values.get('sort')).toBe('recently_labeled');
    expect(values.get('q')).toBe(q);
    await expect(page.getByRole('alert')).toHaveCount(0);
  }
  const before = requests.length;
  await search.press('Enter');
  await expect.poll(() => requests.length).toBe(before + 1);
  expect(requests.at(-1).sort).toBe('recently_labeled');
  const url = page.url();
  await page.reload();
  await expect(sort).toHaveValue('recently_labeled');
  await expect(page).toHaveURL(url);
});

test('edited searches retain unknown and ambiguous name errors at 390px', async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const photo = await (await page.request.get('/photos/api/photos/1')).json();
  const errors = {
    '@Nobody': 'Unknown person mention. Choose a name from the search suggestions.',
    '@Shared': 'More than one person is named "Shared". Rename them in People to distinguish them.',
  };
  const requests = [];
  await page.route('**/photos/api/search?*', route => {
    const values = new URL(route.request().url()).searchParams;
    requests.push(Object.fromEntries(values));
    const detail = errors[values.get('q')];
    if (detail) return route.fulfill({ status: 422, json: { detail } });
    return route.fulfill({ json: {
      items: [photo], total: 1, people: [{ id: 1, name: 'Sort Browser' }], text: '',
      sort: 'recently_labeled', sorts: ['date', 'recently_labeled'],
    } });
  });
  for (const [q, detail] of Object.entries(errors)) {
    await page.goto('/photos/#search?sort=recently_labeled&q=%40%22Sort+Browser%22');
    await expect(page.getByRole('combobox', { name: 'Sort photos' })).toHaveValue('recently_labeled');
    const before = requests.length;
    await page.getByRole('textbox', { name: 'Search photos' }).fill(q);
    await page.getByRole('textbox', { name: 'Search photos' }).press('Enter');
    await expect(page.getByRole('alert')).toContainText(detail);
    expect(requests.length).toBe(before + 1);
    expect(requests.at(-1)).toMatchObject({ q });
    expect(requests.at(-1).sort).toBe('recently_labeled');
    await expect(page.getByRole('alert')).toBeInViewport();
  }
  await page.screenshot({ path: testInfo.outputPath('ambiguous-name-390.png') });
});

test('person suggestion errors are visible', async ({ page }) => {
  await page.route('**/photos/api/people', route => route.fulfill({ status: 503, json: { detail: 'People unavailable' } }));
  await page.goto('/photos/');
  await page.getByRole('textbox', { name: 'Search photos' }).fill('@');
  await expect(page.getByRole('alert')).toContainText('People unavailable');
});

test('search and dates compose in either order and restore with history', async ({ page }) => {
  const photo = await (await page.request.get('/photos/api/photos/1')).json();
  await page.route('**/photos/api/search?*', route => {
    const params = new URL(route.request().url()).searchParams;
    const matches = params.get('q') === '@"Composition Browser"' &&
      (!params.get('start_date') || params.get('start_date') <= '2024-12-01') &&
      (!params.get('end_date') || params.get('end_date') >= '2024-12-01');
    return route.fulfill({ json: { items: matches ? [photo] : [], total: matches ? 1 : 0 } });
  });
  await page.goto('/photos/#library');
  const toolbar = page.locator('.grid-toolbar');
  const search = page.getByRole('textbox', { name: 'Search photos' });
  const setDates = async (start, end) => {
    await toolbar.getByRole('button', { name: /All dates|Dec/ }).click();
    const picker = page.getByRole('dialog', { name: 'Date range' });
    await picker.getByLabel('Start date').fill(start);
    await picker.getByLabel('End date').fill(end);
    await picker.getByRole('button', { name: 'Apply' }).click();
  };
  await setDates('2024-12-01', '2024-12-03');
  await expect(toolbar).toContainText('3 photos');
  await search.fill('@"Composition Browser"');
  await search.press('Enter');
  await expect(toolbar).toContainText('1 matches');
  await expect(page.locator('.photo-tile img[alt="Photo 1"]')).toBeVisible();
  await setDates('2024-12-02', '2024-12-03');
  await expect(toolbar).toContainText('0 matches');
  await page.goBack();
  await expect(toolbar).toContainText('1 matches');
  await page.reload();
  await expect(toolbar).toContainText('1 matches');
  await expect(search).toHaveValue('@"Composition Browser"');
  await search.fill('@"Unfinished');
  await setDates('2024-12-02', '2024-12-03');
  await expect(toolbar).toContainText('0 matches');
  expect((await page.evaluate(() => history.state.photoHostRoute)).query).toBe('@"Composition Browser"');
});

test('search pagination retains filters and submitted query', async ({ page }) => {
  const photos = (await (await page.request.get('/photos/api/photos?limit=240')).json()).items;
  const requests = [];
  await page.route('**/photos/api/search?*', route => {
    const params = new URL(route.request().url()).searchParams;
    requests.push(Object.fromEntries(params));
    const offset = Number(params.get('offset') || 0);
    return route.fulfill({ json: { items: photos.slice(offset, offset + 150), total: 240 } });
  });
  await page.goto('/photos/#library');
  await page.locator('.grid-toolbar').getByRole('button', { name: 'All dates' }).click();
  const picker = page.getByRole('dialog', { name: 'Date range' });
  await picker.getByLabel('Start date').fill('2024-01-01');
  await picker.getByLabel('End date').fill('2024-12-31');
  await picker.getByRole('button', { name: 'Apply' }).click();
  const search = page.getByRole('textbox', { name: 'Search photos' });
  await search.fill('beach');
  await search.press('Enter');
  await expect(page.getByRole('button', { name: 'Load more photographs' })).toBeVisible();
  await search.fill('@"Unfinished');
  await page.locator('.gallery-viewport').evaluate(node => { node.scrollTop = node.scrollHeight; });
  await expect(page.locator('.load-more')).toHaveCount(0);
  expect(requests.at(-1)).toMatchObject({ q: 'beach', start_date: '2024-01-01', end_date: '2024-12-31', offset: '150' });
});

test('search applies while typing, is one history entry, and clears with the x button', async ({ page }) => {
  const requests = [];
  page.on('request', request => {
    const url = new URL(request.url());
    if (url.pathname.endsWith('/api/search')) requests.push(url.searchParams.get('q'));
  });
  await page.goto('/photos/#library');
  const search = page.getByRole('textbox', { name: 'Search photos' });
  const clear = page.getByRole('button', { name: 'Clear search' });
  const toolbar = page.locator('.grid-toolbar');
  const searchHeading = page.getByRole('heading', { name: 'Search', exact: true });
  const timeline = page.getByRole('heading', { name: 'Timeline', exact: true });
  await expect(toolbar).toContainText('240 photos');
  await expect(clear).toHaveCount(0);
  const entries = await page.evaluate(() => history.length);
  await search.pressSequentially('sunset', { delay: 40 });
  await expect(searchHeading).toBeVisible();
  await expect(toolbar).toContainText('matches');
  await expect(search).toBeFocused();
  expect(requests).toEqual(['sunset']);
  expect(await page.evaluate(() => history.length)).toBe(entries + 1);
  await search.pressSequentially(' beach', { delay: 40 });
  await expect.poll(() => requests.at(-1)).toBe('sunset beach');
  expect(await page.evaluate(() => history.length)).toBe(entries + 1);
  await page.goBack();
  await expect(timeline).toBeVisible();
  await expect(search).toHaveValue('');
  await expect(clear).toHaveCount(0);

  await search.fill('ocean');
  await expect(searchHeading).toBeVisible();
  await clear.click();
  await expect(search).toHaveValue('');
  await expect(search).toBeFocused();
  await expect(timeline).toBeVisible();
  await expect(toolbar).toContainText('240 photos');
  await expect(clear).toHaveCount(0);

  // Clearing text that was never applied leaves the page alone.
  const before = requests.length;
  await search.fill('@"Unfinished');
  await clear.click();
  await expect(search).toHaveValue('');
  await page.waitForTimeout(600);
  await expect(timeline).toBeVisible();
  expect(requests.length).toBe(before);
});

test('search applies when you leave the box without waiting for the pause', async ({ page }) => {
  const requests = [];
  page.on('request', request => {
    const url = new URL(request.url());
    if (url.pathname.endsWith('/api/search')) requests.push(url.searchParams.get('q'));
  });
  await page.goto('/photos/#library');
  const search = page.getByRole('textbox', { name: 'Search photos' });
  await expect(page.locator('.grid-toolbar')).toContainText('240 photos');
  // Typing and leaving in one task is far inside the typing pause, so only leaving can have applied it.
  const applied = await search.evaluate(async input => {
    input.focus();
    input.value = 'ocean';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    input.blur();
    await new Promise(resolve => setTimeout(resolve, 100));
    return history.state.photoHostRoute.query;
  });
  expect(applied).toBe('ocean');
  await expect(page.getByRole('heading', { name: 'Search', exact: true })).toBeVisible();
  await page.waitForTimeout(600);
  expect(requests).toEqual(['ocean']);
  await search.fill('sunny');
  await search.press('Tab');
  await expect.poll(() => requests.at(-1)).toBe('sunny');
  await page.waitForTimeout(600);
  expect(requests).toEqual(['ocean', 'sunny']);
});

test('a half-typed person mention waits, and choosing the person searches without Enter', async ({ page }) => {
  const requests = [];
  await page.route('**/photos/api/people', route => route.fulfill({ json: { items: [{ person_id: 1, name: 'Alex Smith' }] } }));
  await page.route('**/photos/api/search?*', route => {
    requests.push(new URL(route.request().url()).searchParams.get('q'));
    return route.fulfill({ json: {
      items: [], total: 0, text: '', people: [{ id: 1, name: 'Alex Smith' }], sort: 'date', sorts: ['date', 'recently_labeled'],
    } });
  });
  await page.goto('/photos/#library');
  const search = page.getByRole('textbox', { name: 'Search photos' });
  await search.fill('beach @Al');
  await expect(page.getByRole('option', { name: 'Alex Smith' })).toBeVisible();
  await search.press('Tab');
  await page.waitForTimeout(600);
  expect(requests).toEqual([]);
  await search.focus();
  await page.getByRole('option', { name: 'Alex Smith' }).click();
  await expect(search).toHaveValue('beach @"Alex Smith" ');
  await expect.poll(() => requests).toEqual(['beach @"Alex Smith" ']);
  await page.waitForTimeout(600);
  expect(requests).toEqual(['beach @"Alex Smith" ']);
});

test('browser history restores pages and searches without adding refresh entries', async ({ page }) => {
  await page.goto('/photos/');
  await expect(page.locator('.grid-toolbar')).toContainText('240');
  await page.getByRole('button', { name: 'Sources', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Sources', exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await page.getByRole('textbox', { name: 'Search photos' }).fill('sunny');
  await page.getByRole('textbox', { name: 'Search photos' }).press('Enter');
  await expect(page.locator('.photo-tile').first()).toBeVisible();
  await page.getByRole('textbox', { name: 'Search photos' }).fill('ocean');
  await page.getByRole('textbox', { name: 'Search photos' }).press('Enter');
  await expect.poll(() => page.evaluate(() => history.state.photoHostRoute.query)).toBe('ocean');

  await page.goBack();
  await expect(page.getByRole('textbox', { name: 'Search photos' })).toHaveValue('sunny');
  await expect(page.locator('.photo-tile').first()).toBeVisible();
  await page.goBack();
  await expect(page.getByRole('heading', { name: 'Sources', exact: true })).toBeVisible();
  await page.goBack();
  await expect(page.getByRole('heading', { name: 'Timeline', exact: true })).toBeVisible();
  await page.goForward();
  await expect(page.getByRole('heading', { name: 'Sources', exact: true })).toBeVisible();
  await page.goForward();
  await expect(page.getByRole('textbox', { name: 'Search photos' })).toHaveValue('sunny');
  await page.reload();
  await expect(page.getByRole('heading', { name: 'Search', exact: true })).toBeVisible();
  await expect(page.getByRole('textbox', { name: 'Search photos' })).toHaveValue('sunny');
  await expect(page.locator('.photo-tile').first()).toBeVisible();
});

test('browser history does not show the previous page while loading', async ({ page }) => {
  let delayPeople = false;
  let requested = false;
  let release;
  const pending = new Promise(resolve => { release = resolve; });
  await mockPeople(page, async () => {
    if (delayPeople) {
      requested = true;
      await pending;
    }
    return [
      { person_id: 1, cluster_id: null, name: 'Alice', photo_count: 1 },
    ];
  });
  await page.route('**/photos/api/places', route => route.fulfill({ json: { items: [
    { country: 'United States', region: 'Virginia', city: 'Richmond', photo_count: 1 },
  ] } }));
  await page.goto('/photos/#people');
  await expect(page.getByRole('heading', { name: 'Alice' })).toBeVisible();
  await page.getByRole('button', { name: 'Places', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Virginia' })).toBeVisible();

  delayPeople = true;
  await page.goBack();
  try {
    await expect.poll(() => requested).toBe(true);
    await expect(page.getByText('Loading…', { exact: true })).toBeVisible();
    await expect(page.locator('.person-card')).toHaveCount(0);
  } finally {
    release();
  }
  await expect(page.getByRole('heading', { name: 'Alice' })).toBeVisible();
});

test('an older settings request cannot replace the current labels', async ({ page }) => {
  let requests = 0;
  let release;
  const pending = new Promise(resolve => { release = resolve; });
  await page.route('**/photos/api/labels', async route => {
    const request = ++requests;
    if (request === 1) await pending;
    return route.fulfill({ json: { items: [
      { id: 1, name: request === 1 ? 'Stale label' : 'Current label', prompts: ['a photo'], enabled: true },
    ] } });
  });
  try {
    await page.goto('/photos/#settings');
    await expect.poll(() => requests).toBe(1);
    await page.getByRole('button', { name: 'People', exact: true }).click();
    await page.getByRole('button', { name: 'Settings', exact: true }).click();
    await expect(page.locator('summary').filter({ hasText: 'Current label' })).toBeVisible();
    release();
    await page.waitForLoadState('networkidle');
    await expect(page.locator('summary').filter({ hasText: 'Current label' })).toBeVisible();
    await expect(page.locator('summary').filter({ hasText: 'Stale label' })).toHaveCount(0);
  } finally {
    release();
  }
});

for (const paintBeforeNavigation of [true, false]) {
test(`page timing beacons report cold load and in-app views with only fixed fields (${paintBeforeNavigation ? 'pair painted first' : 'navigation first'})`, async ({ page }) => {
  const beacons = [];
  page.on('request', request => {
    const url = new URL(request.url());
    if (url.pathname === '/photos/api/client-timing') beacons.push(Object.fromEntries(url.searchParams));
  });
  const navigation = () => beacons.filter(beacon => beacon.m === 'load' || beacon.m === 'view');
  await page.goto('/photos/');
  await expect(page.locator('.photo-tile').first()).toBeVisible();
  await expect.poll(() => navigation().length).toBe(1);
  await page.getByRole('button', { name: 'Places', exact: true }).first().click();
  await expect(page.getByRole('heading', { name: 'Places' })).toBeVisible();
  await expect.poll(() => navigation().length).toBe(2);
  // Pages that load their own data in a child component are not timed by navigation.
  let releaseImages;
  const images = new Promise(resolve => { releaseImages = resolve; });
  let imageRequests = 0;
  let imageResponses = 0;
  await page.route('**/photos/media/original/**', async route => {
    imageRequests++;
    await images;
    await route.fulfill({ contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="160" height="160"/>' });
    imageResponses++;
  });
  await page.goto('about:blank');
  await page.goto('/photos/#duplicate-preview', { waitUntil: 'domcontentloaded' });
  await expect(page.getByRole('heading', { name: 'Review duplicates' })).toBeVisible();
  await expect.poll(() => imageRequests).toBeGreaterThanOrEqual(2);
  try {
    if (paintBeforeNavigation) {
      releaseImages();
      await expect.poll(() => beacons.filter(beacon => beacon.m === 'pair').length).toBe(1);
    }
    await page.getByRole('button', { name: 'Places', exact: true }).first().click();
  } finally {
    releaseImages();
  }
  await expect(page.getByRole('heading', { name: 'Places' })).toBeVisible();
  await expect.poll(() => imageResponses).toBe(imageRequests);
  await expect.poll(() => navigation().length).toBe(3);
  expect(navigation()).toEqual([
    { m: 'load', v: expect.stringMatching(/^\d+$/), page: 'library', f: '0' },
    { m: 'view', v: expect.stringMatching(/^\d+$/), page: 'places', f: '0' },
    { m: 'view', v: expect.stringMatching(/^\d+$/), page: 'places', f: '0' },
  ]);
  expect(beacons.filter(beacon => beacon.m === 'pair')).toEqual(paintBeforeNavigation ? [
    { m: 'pair', v: expect.stringMatching(/^\d+$/), page: 'duplicate-preview', f: '0' },
  ] : []);
  // Each document load also reports its HTML time to first byte, once.
  expect(beacons.filter(beacon => beacon.m === 'ttfb')).toEqual([
    { m: 'ttfb', v: expect.stringMatching(/^\d+$/), page: 'library', f: '0' },
    { m: 'ttfb', v: expect.stringMatching(/^\d+$/), page: 'duplicate-preview', f: '0' },
  ]);
});
}

for (const resourceTiming of [true, false]) {
test(`returning after a long background reports its round trip with resource timing ${resourceTiming ? 'available' : 'unavailable'}`, async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.addInitScript(resourceTiming => {
    let hidden = false;
    let offset = 0;
    const now = performance.now.bind(performance);
    const entries = performance.getEntriesByName.bind(performance);
    performance.now = () => now() + offset;
    performance.getEntriesByName = (name, type) => resourceTiming ? entries(name, type).map(entry => ({
      initiatorType: entry.initiatorType,
      startTime: entry.startTime + offset,
      requestStart: entry.requestStart > 0 ? entry.requestStart + offset : 0,
      responseStart: entry.responseStart > 0 ? entry.responseStart + offset : 0,
    })) : [];
    Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden });
    window.background = ms => {
      hidden = true;
      document.dispatchEvent(new Event('visibilitychange'));
      offset += ms;
      hidden = false;
      document.dispatchEvent(new Event('visibilitychange'));
    };
  }, resourceTiming);
  const health = [];
  const resumes = [];
  const phases = [];
  page.on('request', request => {
    const url = new URL(request.url());
    if (url.pathname === '/photos/api/health') health.push(url.pathname);
    if (url.pathname === '/photos/api/client-timing' && url.searchParams.get('m') === 'resume') resumes.push(Object.fromEntries(url.searchParams));
    if (url.pathname === '/photos/api/client-timing' && url.searchParams.get('m')?.startsWith('resume-')) {
      expect(url.pathname.length + url.search.length).toBeLessThanOrEqual(128);
      phases.push(Object.fromEntries(url.searchParams));
    }
  });
  await page.goto('/photos/#places');
  await expect(page.getByRole('heading', { name: 'Places' })).toBeVisible();
  await page.evaluate(() => window.background(5000));
  await page.waitForTimeout(300);
  expect(health).toEqual([]);
  await page.evaluate(() => window.background(61000));
  await expect.poll(() => resumes.length).toBe(1);
  expect(health).toHaveLength(1);
  expect(resumes).toEqual([{ m: 'resume', v: expect.stringMatching(/^\d+$/), page: 'places', f: '0' }]);
  if (resourceTiming) {
    await expect.poll(() => phases.length).toBe(2);
    expect(phases).toEqual([
      { m: 'resume-connect', v: expect.stringMatching(/^\d+$/), page: 'places', f: '0' },
      { m: 'resume-headers', v: expect.stringMatching(/^\d+$/), page: 'places', f: '0' },
    ]);
  } else {
    await page.waitForTimeout(100);
    expect(phases).toEqual([]);
  }

  // A stalled warm-up is credited to the page the person returned to, not the one shown when it finishes.
  let releaseHealth;
  const healthHeld = new Promise(resolve => { releaseHealth = resolve; });
  await page.route('**/photos/api/health', async route => { await healthHeld; await route.continue(); });
  await page.evaluate(() => window.background(61000));
  await expect.poll(() => health.length).toBe(2);
  await page.goto('/photos/#library');
  await expect(page.getByRole('heading', { name: 'Timeline' })).toBeVisible();
  releaseHealth();
  await expect.poll(() => resumes.length).toBe(2);
  expect(resumes[1]).toEqual({ m: 'resume', v: expect.stringMatching(/^\d+$/), page: 'places', f: '0' });
});
}

test('timeline virtualizes rows, supports lightbox, albums, and settings', async ({ page }) => {
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.goto('/photos/');
  await expect(page.getByRole('heading', { name: 'Timeline' })).toBeVisible();
  await expect(page.locator('footer')).toHaveCount(0);
  await expect(page.getByText('240', { exact: true })).toBeVisible();
  const viewport = page.locator('.gallery-viewport');
  await expect(page.locator('.photo-tile').first()).toBeVisible();
  expect(await page.locator('.photo-tile').count()).toBeLessThan(80);
  await page.getByRole('button', { name: 'Open photo from' }).first().click();
  await expect(page.getByRole('dialog', { name: 'Photograph viewer' })).toBeVisible();
  await expect(page.getByRole('heading', { name: 'Photo details' })).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(page.getByRole('dialog')).toHaveCount(0);
  await viewport.evaluate(el => { el.scrollTop = el.scrollHeight; });
  await expect(page.locator('.photo-tile')).not.toHaveCount(0);
  expect(await page.locator('.photo-tile').count()).toBeLessThan(80);
  await page.getByRole('button', { name: 'Albums', exact: true }).click();
  await page.getByRole('button', { name: 'New album', exact: true }).click();
  await page.getByRole('textbox', { name: 'Name', exact: true }).fill('Browser collection');
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Browser collection' })).toBeVisible();
  await page.getByRole('button', { name: 'Timeline', exact: true }).click();
  await page.getByRole('button', { name: 'Select photo', exact: false }).first().click();
  await page.getByRole('combobox', { name: 'Choose an album' }).selectOption({ label: 'Browser collection' });
  await page.getByRole('button', { name: 'Add', exact: true }).click();
  await expect(page.getByRole('status')).toContainText('Added to album');
  await page.getByRole('button', { name: 'Settings', exact: true }).click();
  await page.getByRole('spinbutton', { name: 'Grace period' }).fill('45');
  await page.getByRole('button', { name: 'Save changes' }).click();
  await expect(page.locator('.toast')).toContainText('Settings saved');
  const result = await page.request.get('/photos/api/settings');
  expect((await result.json()).values['junk.grace_days']).toBe(45);
  await page.getByText('Add a category', { exact: true }).click();
  await page.getByRole('textbox', { name: 'New label name', exact: true }).fill('Browser test category');
  await page.getByRole('textbox', { name: 'New label prompts', exact: true }).fill('a photo of a browser fixture');
  await page.getByRole('button', { name: 'Create label', exact: true }).click();
  await expect(page.locator('summary').filter({ hasText: 'Browser test category' })).toBeVisible();
  expect(errors).toEqual([]);
});

test('navigation reuses the album list instead of refetching it on every page', async ({ page }) => {
  let albumLoads = 0;
  page.on('request', request => { if (request.method() === 'GET' && new URL(request.url()).pathname === '/photos/api/albums') albumLoads++; });
  await page.goto('/photos/');
  await expect(page.locator('.photo-tile').first()).toBeVisible();
  for (const name of ['Places', 'Categories', 'Timeline', 'Places']) {
    await page.getByRole('button', { name, exact: true }).click();
    await expect(page.locator('main h1')).toHaveText(name);
  }
  expect(albumLoads).toBe(1);
});

for (const width of [1280, 700]) {
  test(`photo detail editors stay compact and distinguish model categories at ${width}px on desktop`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    const photo = await (await page.request.get('/photos/api/photos/1')).json();
    photo.labels = [
      { id: 1, name: 'Model category', included: true, decision: null },
      { id: 2, name: 'Human category', included: true, decision: 'added' },
      { id: 3, name: 'Rejected category', included: true, decision: null },
      { id: 4, name: 'A very long category name '.repeat(8).trim(), included: true, decision: 'added' },
    ];
    await page.route('**/photos/api/photos?*', route => route.fulfill({ json: { items: [photo], total: 1 } }));
    await page.route('**/photos/api/photos/1', route => route.fulfill({ json: photo }));
    const reviews = [];
    await page.route('**/photos/api/photos/1/categories', route => {
      const review = route.request().postDataJSON();
      reviews.push(review);
      const category = photo.labels.find(item => item.name === review.name);
      category.decision = review.decision;
      category.included = review.decision !== 'removed';
      return route.fulfill({ json: {} });
    });
    await page.goto('/photos/');
    await page.getByRole('button', { name: 'Open photo from' }).first().click();
    const categories = page.getByRole('region', { name: 'Photo categories' });
    const active = categories.locator('.category-pills').first();
    const model = active.locator('.category').filter({ hasText: 'Model category' });
    const human = active.locator('.category').filter({ hasText: 'Human category' });
    await expect(model.getByRole('img', { name: 'Model suggestion' })).toBeVisible();
    await expect(human.getByRole('img')).toHaveCount(0);
    for (const pill of await active.locator('.category').all()) {
      expect((await pill.boundingBox()).height).toBeLessThanOrEqual(30);
    }
    for (const control of [categories.locator('.add-category input'), page.locator('.album-picker select')]) {
      await expect(control).toHaveCSS('font-size', '10px');
      expect((await control.boundingBox()).height).toBeLessThanOrEqual(28);
    }
    await model.getByRole('button', { name: 'Confirm Model category', exact: true }).click();
    await expect(model.getByRole('img')).toHaveCount(0);
    await expect(model.getByRole('button', { name: 'Confirm Model category', exact: true })).toHaveCount(0);
    await active.getByRole('button', { name: 'Remove Rejected category', exact: true }).click();
    await expect(active.getByText('Rejected category', { exact: true })).toHaveCount(0);
    await categories.getByText('Removed categories', { exact: true }).click();
    await categories.getByRole('button', { name: 'Restore Rejected category', exact: true }).click();
    await expect(active.getByText('Rejected category', { exact: true })).toBeVisible();
    await expect(active.locator('.category').filter({ hasText: 'Rejected category' }).getByRole('img')).toHaveCount(0);
    await human.getByRole('button', { name: 'Remove Human category', exact: true }).click();
    await expect(active.getByText('Human category', { exact: true })).toHaveCount(0);
    expect(reviews).toEqual([
      { name: 'Model category', decision: 'added' },
      { name: 'Rejected category', decision: 'removed' },
      { name: 'Rejected category', decision: 'added' },
      { name: 'Human category', decision: 'removed' },
    ]);
  });
}

test('responsive navigation, folder connection, search, and status work', async ({ page }) => {
  const externalRequests = [];
  page.on('request', request => { if (!request.url().startsWith('http://127.0.0.1:18080/')) externalRequests.push(request.url()); });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/photos/');
  await page.getByRole('button', { name: 'Toggle navigation' }).click();
  await page.getByRole('button', { name: 'Sources', exact: true }).click();
  await expect(page.getByText('Set the OneDrive client ID in')).toBeVisible();
  await expect(page.getByText('No connected folders.')).toBeVisible();
  await page.getByRole('button', { name: 'Browse OneDrive', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Pictures', exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Connect folder', exact: true }).click();
  await expect(page.getByRole('heading', { name: '/Pictures' })).toBeVisible();
  await page.getByRole('textbox', { name: 'Search photos' }).fill('a sunny memory');
  await page.getByRole('textbox', { name: 'Search photos' }).press('Enter');
  await expect(page.getByRole('heading', { name: 'Search', exact: true })).toBeVisible();
  await expect(page.locator('.photo-tile').first()).toBeVisible();
  await page.getByRole('button', { name: 'Toggle navigation' }).click();
  await page.getByRole('button', { name: 'Status', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Processing', exact: true })).toBeVisible();
  await expect(page.getByRole('heading', { name: 'Database backups' })).toBeVisible();
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);
  expect(overflow).toBe(false);
  expect(externalRequests).toEqual([]);
});

test('empty library is honest and missing semantic model is actionable', async ({ page }) => {
  await page.route('**/photos/api/photos?*', route => route.fulfill({
    json: { items: [], total: 0, offset: 0, limit: 150 },
  }));
  await page.route('**/photos/api/timeline', route => route.fulfill({ json: { months: [] } }));
  await page.route('**/photos/api/search?*', route => route.fulfill({
    status: 503, json: { detail: 'SigLIP text model is not installed. Install the local model bundle.' },
  }));
  await page.goto('/photos/');
  await expect(page.getByRole('heading', { name: 'No photos' })).toBeVisible();
  await expect(page.locator('.photo-tile')).toHaveCount(0);
  await page.getByRole('textbox', { name: 'Search photos' }).fill('ocean');
  await page.getByRole('textbox', { name: 'Search photos' }).press('Enter');
  await expect(page.getByRole('alert')).toContainText('Install the local model bundle');
});

test('empty OneDrive folder is distinguished from an unloaded folder list', async ({ page }) => {
  await page.route('**/photos/api/folders?*', route => route.fulfill({ json: { folders: [] } }));
  await page.goto('/photos/');
  await page.getByRole('button', { name: 'Sources', exact: true }).click();
  await expect(page.getByText('No subfolders.')).toHaveCount(0);
  await page.getByRole('button', { name: 'Browse OneDrive' }).click();
  await expect(page.getByText('No subfolders.')).toBeVisible();
});

test('folders shared with me can be browsed and connected by link', async ({ page }) => {
  const requests = [];
  const sources = [];
  const family = { id: 'theirs!5', name: 'Family', drive_id: 'theirs', path: '/Shared with me/Family', shared: true, shared_from: 'Alice' };
  const otherFamily = { ...family, drive_id: 'other-owner', shared_from: 'Bob' };
  await page.route('**/photos/api/folders?*', route => {
    const url = new URL(route.request().url());
    requests.push(Object.fromEntries(url.searchParams));
    return route.fulfill({ json: { folders: url.searchParams.get('shared') ? [family, otherFamily]
      : [{ id: 'theirs!6', name: '2024', drive_id: 'theirs', path: '/Shared with me/Family/2024' }] } });
  });
  await page.route('**/photos/api/shared-folder?*', route => route.fulfill({ json: { folder: family } }));
  await page.route('**/photos/api/sources', route => {
    if (route.request().method() === 'POST') { sources.push(route.request().postDataJSON()); return route.fulfill({ status: 201, json: { id: 1 } }); }
    return route.fulfill({ json: { items: sources.map((s, i) => ({ id: i + 1, enabled: 1, items_seen: 0, ...s })) } });
  });
  await page.goto('/photos/');
  await page.getByRole('button', { name: 'Sources', exact: true }).click();
  await page.getByRole('button', { name: 'Shared with me' }).click();
  await expect(page.getByRole('button', { name: 'Family', exact: true })).toHaveCount(2);
  await expect(page.getByText('Shared by Alice', { exact: true })).toBeVisible();
  await expect(page.getByText('Shared by Bob', { exact: true })).toBeVisible();
  await page.locator('.source-row').filter({ hasText: 'Shared by Alice' }).getByRole('button', { name: 'Open Family' }).click();
  await expect(page.getByText('Shared by Alice', { exact: true })).toBeVisible();
  expect(requests).toEqual([{ shared: 'true' }, { parent: 'theirs!5', drive_id: 'theirs', parent_path: '/Shared with me/Family' }]);
  await page.getByRole('textbox', { name: 'OneDrive sharing link' }).fill('https://1drv.ms/f/share');
  await page.getByRole('button', { name: 'Connect link' }).click();
  await expect(page.getByRole('heading', { name: '/Shared with me/Family' })).toBeVisible();
  expect(sources).toEqual([{ drive_id: 'theirs', folder_item_id: 'theirs!5', path: '/Shared with me/Family' }]);
});

test('unnamed people show the specific face that can be named', async ({ page }) => {
  await page.goto('/photos/#people');
  const person = page.locator('.person-card');
  const cover = person.getByRole('img', { name: 'Unnamed person' });
  await expect(cover).toHaveAttribute('src', '/photos/media/face/1?require_ready=true');
  await expect.poll(() => cover.evaluate(img => img.naturalWidth)).toBeGreaterThan(0);
  await person.locator('.collection-cover').click();
  await page.getByRole('button', { name: 'Open photo from' }).click();
  const face = page.locator('.face-label img');
  await expect(face).toHaveAttribute('src', '/photos/media/face/1');
  await expect.poll(() => face.evaluate(img => img.naturalWidth)).toBeGreaterThan(0);
  await page.getByRole('button', { name: 'Close photograph' }).click();
  await page.getByRole('button', { name: 'All people' }).click();
  await person.getByRole('button', { name: 'Add a name' }).click();
  await expect(page.getByRole('textbox', { name: 'Name' })).toBeFocused();
  await page.keyboard.type('Browser face');
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(person.getByRole('heading', { name: 'Browser face' })).toBeVisible();
  const hideRequest = page.waitForRequest(request => request.method() === 'PATCH' && /\/people\/\d+$/.test(request.url()));
  await person.getByRole('button', { name: 'Mark as unknown' }).click();
  expect((await hideRequest).postDataJSON()).toEqual({ hidden: true });
  await expect(person).toHaveCount(0);
  await page.reload();
  await expect(page.getByRole('heading', { name: 'No people', exact: true })).toBeVisible();
});

test('merge selections belong to individual people and clusters', async ({ page }) => {
  let people = [
    { person_id: 1, cluster_id: null, name: 'Alice', photo_count: 1 },
    { person_id: 2, cluster_id: null, name: 'Bob', photo_count: 1 },
    { person_id: 3, cluster_id: null, name: 'Carol', photo_count: 1 },
    { person_id: null, cluster_id: 1, name: null, photo_count: 1 },
  ];
  await mockPeople(page, () => people);
  let submitted;
  await page.route('**/photos/api/people/*/merge', route => {
    submitted = { url: new URL(route.request().url()).pathname, body: route.request().postDataJSON() };
    people = people.filter(person => !submitted.body.cluster_ids.includes(person.cluster_id));
    return route.fulfill({ json: { updated: 1 } });
  });
  await page.goto('/photos/#people');
  const cards = page.locator('.person-card');
  const alice = cards.filter({ has: page.getByRole('heading', { name: 'Alice', exact: true }) });
  const bob = cards.filter({ has: page.getByRole('heading', { name: 'Bob', exact: true }) });
  const carol = cards.filter({ has: page.getByRole('heading', { name: 'Carol', exact: true }) });
  const unnamed = cards.filter({ has: page.getByRole('heading', { name: 'Unnamed person', exact: true }) });
  const target = card => card.getByRole('combobox', { name: 'Merge into person' });
  const merge = card => card.getByRole('button', { name: 'Merge', exact: true });

  await target(alice).selectOption('2');
  await expect(target(alice)).toHaveValue('2');
  for (const card of [bob, carol, unnamed]) {
    await expect(target(card)).toHaveValue('');
    await expect(merge(card)).toBeDisabled();
  }
  await target(unnamed).selectOption('3');
  await expect(target(alice)).toHaveValue('2');
  await expect(target(unnamed)).toHaveValue('3');
  await merge(unnamed).click();
  await expect(page.locator('.toast')).toContainText('People merged');
  expect(submitted).toEqual({ url: '/photos/api/people/3/merge', body: { person_ids: [], cluster_ids: [1] } });
  await expect(unnamed).toHaveCount(0);
  for (const card of [alice, bob, carol]) {
    await expect(target(card)).toHaveValue('');
    await expect(merge(card)).toBeDisabled();
  }
  await target(alice).selectOption('2');
  await merge(alice).click();
  await expect(target(alice)).toHaveValue('');
  expect(submitted).toEqual({ url: '/photos/api/people/2/merge', body: { person_ids: [1], cluster_ids: [] } });
});

test('collapsing unknown faces hides assignment tools without hiding named people', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await mockPeople(page, () => [
    { person_id: 1, name: 'Alice', photo_count: 1 },
    { person_id: null, cluster_id: 7, name: null, photo_count: 1 },
  ]);
  await page.goto('/photos/#people');
  await expect(page.locator('.person-card').first()).toContainText('Unnamed person');
  const toggle = page.getByRole('button', { name: 'Unknown faces (1) Collapse', exact: true });
  const tools = page.locator('[aria-label="Assign unknown faces"]');
  await expect(tools).toBeVisible();
  await expect(toggle).toHaveAttribute('aria-expanded', 'true');
  await page.getByRole('checkbox', { name: 'Select unknown face group 7', exact: true }).check();
  await toggle.click();
  await expect(page.getByRole('checkbox')).toHaveCount(0);
  await expect(tools).toHaveCount(0);
  await expect(page.getByRole('heading', { name: 'Alice', exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Unknown faces (1) Expand', exact: true }).click();
  await expect(tools).toBeVisible();
  await expect(page.getByRole('checkbox', { name: 'Select unknown face group 7', exact: true })).toBeChecked();
});

for (const mode of ['existing', 'new']) {
  test(`selected unknown groups can be assigned to one ${mode} person`, async ({ page }) => {
    let people = [
      { person_id: 1, name: 'Alice', photo_count: 1 },
      ...[7, 8, 9].map(cluster_id => ({ person_id: null, cluster_id, name: null, photo_count: 1 })),
    ];
    await mockPeople(page, () => people);
    let submitted;
    await page.route(mode === 'existing' ? '**/people/1/merge' : '**/people/clusters/7', route => {
      submitted = route.request().postDataJSON();
      people = people.filter(person => ![7, 8].includes(person.cluster_id));
      if (mode === 'new') people.push({ person_id: 2, name: 'Taylor', photo_count: 2 });
      return route.fulfill({ json: { id: mode === 'new' ? 2 : 1 } });
    });
    await page.goto('/photos/#people');
    await expect(page.getByRole('button', { name: 'Assign selected', exact: true })).toHaveCount(0);
    for (const id of [7, 8]) await page.getByRole('checkbox', { name: `Select unknown face group ${id}`, exact: true }).check();
    if (mode === 'existing') {
      await page.getByRole('combobox', { name: 'Assign to person', exact: true }).selectOption('1');
      await page.getByRole('button', { name: 'Assign selected', exact: true }).click();
    } else {
      await page.getByRole('button', { name: 'Name selected', exact: true }).click();
      await expect(page.getByRole('textbox', { name: 'Name', exact: true })).toBeFocused();
      await page.getByRole('textbox', { name: 'Name', exact: true }).fill('Taylor');
      await page.getByRole('button', { name: 'Save', exact: true }).click();
    }
    await expect(page.getByRole('button', { name: 'Unknown faces (1) Collapse', exact: true })).toBeVisible();
    expect(submitted).toEqual(mode === 'existing' ? { cluster_ids: [7, 8] } : { name: 'Taylor', cluster_ids: [8] });
    await expect(page.getByRole('checkbox', { name: 'Select unknown face group 9', exact: true })).not.toBeChecked();
    await expect(page.getByRole('button', { name: 'Name selected', exact: true })).toHaveCount(0);
  });
}

test('marking one face unknown keeps the remaining bulk selection', async ({ page }) => {
  let people = [
    { person_id: 1, name: 'Alice', photo_count: 1 },
    ...[7, 8, 9].map(cluster_id => ({ person_id: null, cluster_id, name: null, photo_count: 1 })),
  ];
  await mockPeople(page, () => people);
  await page.route('**/people/clusters/9/unknown', route => {
    people = people.filter(person => person.cluster_id !== 9);
    return route.fulfill({ json: { ok: true } });
  });
  await page.goto('/photos/#people');
  for (const id of [7, 8]) await page.getByRole('checkbox', { name: `Select unknown face group ${id}`, exact: true }).check();
  await page.getByRole('combobox', { name: 'Assign to person', exact: true }).selectOption('1');
  const card = page.locator('.person-card').filter({ has: page.getByRole('checkbox', { name: 'Select unknown face group 9', exact: true }) });
  await card.getByRole('button', { name: 'Mark as unknown', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Unknown faces (2) Collapse', exact: true })).toBeVisible();
  for (const id of [7, 8]) await expect(page.getByRole('checkbox', { name: `Select unknown face group ${id}`, exact: true })).toBeChecked();
  await expect(page.getByRole('combobox', { name: 'Assign to person', exact: true })).toHaveValue('1');
  await expect(page.getByText('2 selected', { exact: true })).toBeVisible();
});

test('bulk assignment retains selection on failure and clears it on navigation', async ({ page }) => {
  await mockPeople(page, () => [
    { person_id: 1, name: 'Alice', photo_count: 1 },
    { person_id: null, cluster_id: 7, name: null, photo_count: 1 },
  ]);
  await page.route('**/people/1/merge', route => route.fulfill({ status: 409, json: { detail: 'Assignment conflict' } }));
  await page.goto('/photos/#people');
  const checkbox = page.getByRole('checkbox', { name: 'Select unknown face group 7', exact: true });
  await checkbox.check();
  await page.getByRole('combobox', { name: 'Assign to person', exact: true }).selectOption('1');
  await page.getByRole('button', { name: 'Assign selected', exact: true }).click();
  await expect(page.getByRole('alert')).toContainText('Assignment conflict');
  await expect(checkbox).toBeChecked();
  await expect(page.getByRole('button', { name: 'Assign selected', exact: true })).toBeEnabled();
  await page.getByRole('button', { name: 'Timeline', exact: true }).click();
  await page.getByRole('button', { name: 'People', exact: true }).click();
  await expect(checkbox).not.toBeChecked();
});

test('bulk face selection is bounded to 100 groups', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await mockPeople(page, () =>
    Array.from({ length: 101 }, (_, index) => ({ person_id: null, cluster_id: index + 1, name: null, photo_count: 1 })));
  await page.goto('/photos/#face-backlog');
  await page.getByRole('button', { name: 'Load all groups' }).click();
  await page.getByText('Bulk select', { exact: true }).click();
  await page.getByRole('button', { name: 'Select first 100 groups', exact: true }).click();
  await expect(page.locator('.face-select input:checked')).toHaveCount(100);
  const last = page.getByRole('checkbox', { name: 'Select unknown face group 101', exact: true });
  await expect(last).toBeDisabled();
  await expect(page.locator('.face-select input:checked')).toHaveCount(100);
  await page.getByRole('button', { name: 'Clear face selection', exact: true }).click();
  await expect(page.locator('.face-select input:checked')).toHaveCount(0);
  await expect(last).toBeEnabled();
});

for (const width of [360, 390, 430]) {
test(`phone ${width}px face assignment tools stay compact and reveal actions only for a selection`, async ({ page }) => {
  await page.setViewportSize({ width, height: 740 });
  const people = [
    { person_id: 1, name: 'Alice', photo_count: 1 },
    ...Array.from({ length: 30 }, (_, index) => ({
      person_id: null, cluster_id: index + 1, cover_face_id: 1, photo_count: 1,
    })),
  ];
  await mockPeople(page, () => people);
  await page.goto('/photos/#people');
  const toolbar = page.locator('[aria-label="Assign unknown faces"]');
  await expect(toolbar).toBeVisible();
  expect(await toolbar.evaluate(element => element.getBoundingClientRect().height)).toBeLessThanOrEqual(140);
  await expect(toolbar.getByRole('button', { name: 'Assign selected', exact: true })).toHaveCount(0);
  await expect(toolbar.getByRole('button', { name: 'Name selected', exact: true })).toHaveCount(0);
  await expect(page.locator('.face-select')).toHaveCount(24);
  const layout = await page.evaluate(() => {
    const grid = document.querySelector('.cards-grid');
    const covers = [...grid.querySelectorAll('.person-card .collection-cover')];
    return {
      visibleFaceRows: new Set(covers.filter(cover => {
        const rect = cover.getBoundingClientRect();
        return rect.bottom > grid.getBoundingClientRect().top && rect.top < window.innerHeight;
      }).map(cover => Math.round(cover.getBoundingClientRect().top))).size,
    };
  });
  expect(layout.visibleFaceRows).toBeGreaterThanOrEqual(2);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);

  await toolbar.getByText('Bulk select', { exact: true }).click();
  await expect(toolbar.getByRole('button', { name: 'Select first 24 groups', exact: true })).toBeVisible();
  await toolbar.getByRole('button', { name: 'Select first 24 groups', exact: true }).click();
  await expect(page.locator('.face-select input:checked')).toHaveCount(24);
  for (const action of ['Assign selected', 'Name selected']) {
    const button = toolbar.getByRole('button', { name: action, exact: true });
    await expect(button).toBeVisible();
    const box = await button.boundingBox();
    expect(box.height).toBeGreaterThanOrEqual(44);
    expect(box.width).toBeGreaterThanOrEqual(44);
  }
  await toolbar.getByRole('button', { name: 'Name selected', exact: true }).click();
  await expect(page.getByRole('dialog', { name: 'Name' })).toBeVisible();
  await page.getByRole('button', { name: 'Cancel', exact: true }).click();
});
}

for (const [route, width] of [['people', 360], ['people', 390], ['people', 430], ['face-backlog', 390]]) {
test(`phone ${width}px ${route} cards each offer a merge picker that retires the group`, async ({ page }) => {
  await page.setViewportSize({ width, height: 844 });
  let people = [
    { person_id: 1, name: 'Alice', cover_face_id: 1, photo_count: 3 },
    { person_id: 2, name: 'Bob', cover_face_id: 1, photo_count: 2 },
    ...[7, 8, 9].map(cluster_id => ({ person_id: null, cluster_id, cover_face_id: 1, name: null, photo_count: 1 })),
  ];
  await mockPeople(page, () => people);
  const merges = [];
  await page.route('**/photos/api/people/*/merge', route => {
    const body = route.request().postDataJSON();
    merges.push({ target: new URL(route.request().url()).pathname.split('/').at(-2), body });
    people = people.filter(person => !body.cluster_ids.includes(person.cluster_id));
    return route.fulfill({ json: { updated: 1 } });
  });
  await page.goto(`/photos/#${route}`);
  const cards = page.locator('.person-card');
  await expect(cards).toHaveCount(route === 'people' ? 5 : 3);
  if (route === 'face-backlog') {
    const first = cards.first();
    await expect(first.locator('.collection-cover img')).toBeInViewport({ ratio: 1 });
    await expect(first.getByRole('combobox', { name: 'Merge into person' })).toBeInViewport({ ratio: 1 });
    await expect(first.getByRole('button', { name: 'Merge', exact: true })).toBeInViewport({ ratio: 1 });
  }
  for (const card of await cards.all()) {
    const picker = card.getByRole('combobox', { name: 'Merge into person' });
    const button = card.getByRole('button', { name: 'Merge', exact: true });
    await picker.scrollIntoViewIfNeeded();
    await expect(picker).toBeVisible();
    if (route === 'face-backlog') await expect(picker.locator('option')).toHaveText(['Merge into…', 'Alice', 'Bob']);
    await expect(button).toBeVisible();
    const [cardBox, pickerBox, buttonBox] = await Promise.all([card.boundingBox(), picker.boundingBox(), button.boundingBox()]);
    expect(pickerBox.height).toBeGreaterThanOrEqual(44);
    expect(buttonBox.height).toBeGreaterThanOrEqual(44);
    expect(Math.abs(pickerBox.y - buttonBox.y)).toBeLessThanOrEqual(1);
    expect(pickerBox.x).toBeGreaterThanOrEqual(cardBox.x - 1);
    expect(buttonBox.x + buttonBox.width).toBeLessThanOrEqual(cardBox.x + cardBox.width + 1);
  }
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);

  for (const [cluster, target] of [[7, '1'], [8, '2']]) {
    const card = cards.filter({ has: page.getByRole('checkbox', { name: `Select unknown face group ${cluster}`, exact: true }) });
    if (route === 'face-backlog' && cluster === 7) await card.getByRole('checkbox').check();
    await card.getByRole('combobox', { name: 'Merge into person' }).selectOption(target);
    await expect.poll(() => card.locator('.collection-cover img').evaluate(img => img.naturalWidth)).toBeGreaterThan(0);
    await card.getByRole('button', { name: 'Merge', exact: true }).click();
    await expect(page.locator('.toast')).toContainText('People merged');
    await expect(card).toHaveCount(0);
    for (const picker of await page.getByRole('combobox', { name: 'Merge into person' }).all()) {
      expect(await picker.evaluate(select => select.selectedOptions[0]?.textContent)).toBe('Merge into…');
    }
  }
  expect(merges).toEqual([
    { target: '1', body: { person_ids: [], cluster_ids: [7], preview_faces: { 7: 1 } } },
    { target: '2', body: { person_ids: [], cluster_ids: [8], preview_faces: { 8: 1 } } },
  ]);
  await page.reload();
  await expect(cards).toHaveCount(route === 'people' ? 3 : 1);
  await expect(page.getByRole('checkbox', { name: /Select unknown face group (7|8)$/ })).toHaveCount(0);
});
}

for (const action of ['name', 'merge', 'unknown']) {
  test(`people ${action} submissions preserve scroll without blanking the list`, async ({ page }) => {
    let people = [
      { person_id: 1, cluster_id: null, name: 'Alice', photo_count: 1 },
      ...Array.from({ length: 90 }, (_, index) => ({
        person_id: null, cluster_id: index + 1, name: null, photo_count: 1,
      })),
    ];
    let refreshing = false;
    let releaseRefresh;
    const refreshGate = new Promise(resolve => { releaseRefresh = resolve; });
    await mockPeople(page, async () => {
      if (refreshing) await refreshGate;
      return people;
    });
    const mutation = action === 'name' ? '**/people/clusters/45'
      : action === 'merge' ? '**/people/1/merge' : '**/people/clusters/45/unknown';
    await page.route(mutation, route => {
      people = people.filter(person => person.cluster_id !== 45);
      if (action === 'name') people.unshift({ person_id: 2, cluster_id: null, name: 'Taylor', photo_count: 1 });
      refreshing = true;
      return route.fulfill({ json: { id: 2 } });
    });
    await page.goto('/photos/#people');
    await page.getByRole('button', { name: 'Load more groups' }).click();
    await page.getByRole('button', { name: 'Load more groups' }).click();
    await page.getByRole('button', { name: 'Load more groups' }).click();
    const grid = page.locator('.cards-grid');
    const card = page.locator('.person-card').filter({ has: page.getByRole('checkbox', { name: 'Select unknown face group 45', exact: true }) });
    await card.scrollIntoViewIfNeeded();
    if (action === 'name') {
      await card.getByRole('button', { name: 'Add a name' }).click();
      await page.getByRole('textbox', { name: 'Name', exact: true }).fill('Taylor');
    } else if (action === 'merge') {
      await card.getByRole('combobox', { name: 'Merge into person' }).selectOption('1');
    }
    const before = await grid.evaluate(node => node.scrollTop);
    expect(before).toBeGreaterThan(1000);
    const originalGrid = await grid.elementHandle();
    const refreshRequest = page.waitForRequest(request => request.url().endsWith('/photos/api/people?named_only=true'));
    if (action === 'name') await page.getByRole('button', { name: 'Save', exact: true }).click();
    else await card.getByRole('button', { name: action === 'merge' ? 'Merge' : 'Mark as unknown', exact: true }).click();
    await refreshRequest;
    try {
      await expect(page.locator('.person-card')).toHaveCount(91);
      expect(await originalGrid.evaluate(node => node.isConnected)).toBe(true);
      expect(await grid.evaluate(node => node.scrollTop)).toBeCloseTo(before, 0);
    } finally {
      releaseRefresh();
    }
    await expect(page.locator('.toast')).toContainText(action === 'name' ? 'Saved' : action === 'merge' ? 'People merged' : 'Marked as unknown');
    await expect(page.locator('.person-card')).toHaveCount(action === 'name' ? 91 : 90);
    await expect.poll(() => grid.evaluate(node => node.scrollTop)).toBeCloseTo(before, 0);
    expect(await originalGrid.evaluate(node => node.isConnected)).toBe(true);
  });
}

test('photo submissions retain scroll and all loaded timeline pages', async ({ page }) => {
  const response = await page.request.get('/photos/api/photos?limit=1');
  const template = (await response.json()).items[0];
  const photos = Array.from({ length: 620 }, (_, index) => ({ ...template, id: index + 1 }));
  let loaded = 0;
  const limits = [];
  await page.route('**/photos/api/photos?*', route => {
    const params = new URL(route.request().url()).searchParams;
    const offset = Number(params.get('offset') || 0);
    const limit = Number(params.get('limit'));
    limits.push(limit);
    const items = photos.slice(offset, offset + limit);
    loaded = Math.max(loaded, offset + items.length);
    return route.fulfill({ json: { items, total: photos.length, offset, limit } });
  });
  await page.route('**/photos/api/decisions', route => route.fulfill({ json: { updated: 1 } }));
  await page.goto('/photos/');
  const grid = page.locator('.gallery-viewport');
  const loadMore = page.getByRole('button', { name: 'Load more photographs' });
  await expect(page.locator('.photo-tile').first()).toBeVisible();
  while (loaded < photos.length) {
    const previous = loaded;
    // Gallery ignores scrolls while a page is loading, so wait for the previous page to finish.
    await expect(loadMore).toBeEnabled();
    await grid.evaluate(node => { node.scrollTop = node.scrollHeight; });
    await expect.poll(() => loaded).toBeGreaterThan(previous);
  }
  await expect(page.locator('.load-more')).toHaveCount(0);
  await grid.evaluate(node => { node.scrollTop = node.scrollHeight * 0.8; });
  const photo = await grid.evaluate(node => {
    const bounds = node.getBoundingClientRect();
    return [...node.querySelectorAll('.select-photo')].find(button => {
      const rect = button.getBoundingClientRect();
      return rect.top >= bounds.top && rect.bottom <= bounds.bottom;
    }).getAttribute('aria-label');
  });
  await page.getByRole('button', { name: photo, exact: true }).click();
  const before = await grid.evaluate(node => node.scrollTop);
  expect(before).toBeGreaterThan(1000);
  await page.locator('.selection-bar').getByRole('button', { name: /^Keep/ }).click();
  await expect(page.locator('.toast')).toContainText('Marked as kept');
  await expect.poll(() => grid.evaluate(node => node.scrollTop)).toBeCloseTo(before, 0);
  expect(limits).toContain(500);
  expect(limits.every(limit => limit <= 500)).toBe(true);
});

test('unnamed people can be marked as unknown without entering a name', async ({ page }) => {
  let unknown = false;
  await mockPeople(page, () => unknown ? [] : [{ cluster_id: 1, person_id: null, name: null, photo_count: 1, cover_face_id: 1 }]);
  await page.route('**/photos/api/people/clusters/1/unknown', route => {
    unknown = true;
    return route.fulfill({ json: { id: 1 } });
  });
  await page.goto('/photos/#people');
  await page.getByRole('button', { name: 'Mark as unknown' }).click();
  await expect(page.getByRole('heading', { name: 'No people', exact: true })).toBeVisible();
  await page.reload();
  await expect(page.getByRole('heading', { name: 'No people', exact: true })).toBeVisible();
});

test('duplicate lightbox navigation includes unflagged group members', async ({ page }) => {
  const members = await Promise.all([1, 2].map(async id => {
    const response = await page.request.get(`/photos/api/photos/${id}`);
    return { ...await response.json(), group_id: 100, suggested_keeper: id === 1 ? 1 : 0 };
  }));
  await page.route('**/photos/api/triage', route => route.fulfill({
    json: { items: [members[1]], groups: { 100: members }, total: 1 },
  }));
  await page.goto('/photos/#triage');
  await page.getByRole('img', { name: 'Similar photo 2' }).click();
  const image = page.getByRole('dialog', { name: 'Photograph viewer' }).locator('.lightbox-image img');
  await expect(image).toHaveAttribute('src', members[1].preview_url);
  await page.keyboard.press('ArrowLeft');
  await expect(image).toHaveAttribute('src', members[0].preview_url);
  await page.keyboard.press('ArrowRight');
  await expect(image).toHaveAttribute('src', members[1].preview_url);
  await page.getByRole('dialog').getByLabel('Review rotation').selectOption('right');
  await page.getByRole('button', { name: 'Previous photograph' }).click();
  await expect(page.locator('.turned-preview')).toBeInViewport({ ratio: 1 });
  await expect(image).toHaveAttribute('src', members[0].preview_url);
});

for (const [button, action, keep_ids] of [
  ['Keep all', 'keep_all', []],
  ['Keep suggested, junk rest', 'keep_selected', [1]],
  ['Keep selected, junk rest', 'keep_selected', [2]],
  ['Junk all', 'junk_all', []],
]) {
  test(`triage compares rotated duplicates including the unflagged keeper: ${button}`, async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    const members = await Promise.all([1, 2].map(async id => {
      const response = await page.request.get(`/photos/api/photos/${id}`);
      const photo = await response.json();
      return { ...photo, group_id: 100, suggested_keeper: id === 1 ? 1 : 0,
        preview_url: photo.thumbnail_url, junk_tier: id === 1 ? 'none' : 'triage',
        junk_reason: id === 1 ? null : 'near-duplicate' };
    }));
    let decision;
    await page.route('**/photos/api/triage', route => route.fulfill({
      json: decision ? { items: [], groups: {}, total: 0 }
        : { items: [members[1]], groups: { 100: members }, total: 1 },
    }));
    await page.route('**/photos/api/triage/groups/100', route => {
      decision = route.request().postDataJSON();
      return route.fulfill({ json: { updated: 2 } });
    });
    await page.goto('/photos/#triage');
    const group = page.locator('.duplicate-group');
    await expect(group.getByRole('heading', { name: 'Possible duplicates' })).toBeVisible();
    await expect(group.getByRole('img')).toHaveCount(2);
    await expect(group.getByText('Suggested keeper', { exact: true })).toBeVisible();
    await expect(group.getByRole('button', { name: 'Keep selected, junk rest' })).toBeDisabled();
    expect(await group.locator('img').first().evaluate(img => getComputedStyle(img).objectFit)).toBe('contain');
    await page.getByLabel('Review rotation').selectOption('left');
    expect(await group.getByRole('img').first().evaluate(img => new DOMMatrix(getComputedStyle(img).transform).b)).toBe(-1);
    if (keep_ids.includes(2)) await group.getByRole('checkbox', { name: 'Keep photo 2', exact: true }).check();
    expect(await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth)).toBe(false);
    await expect(group.locator('.review-image').first()).toBeInViewport({ ratio: 1 });
    const answer = group.getByRole('button', { name: button, exact: true });
    await expect(answer).toBeInViewport({ ratio: 1 });
    await answer.click();
    await expect(page.getByRole('heading', { name: 'No photos to review' })).toBeVisible();
    await page.getByRole('button', { name: 'Refresh', exact: true }).click();
    await expect(group).toHaveCount(0);
    expect(decision).toEqual({ action, keep_ids });
  });
}

test('duplicate triage keeps earlier decisions as references and retires a saved group before refresh', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 667 });
  const [first, second, earlier] = await Promise.all([10, 11, 12].map(async id => {
    const photo = await (await page.request.get(`/photos/api/photos/${id}`)).json();
    return { ...photo, preview_url: photo.thumbnail_url, group_id: id === 11 ? 2 : 1 };
  }));
  earlier.decision = 'keep';
  earlier.suggested_keeper = 1;
  const groups = { 1: [earlier, first], 2: [second] };
  let releaseRefresh;
  const delayed = new Promise(resolve => { releaseRefresh = resolve; });
  await page.route('**/api/triage', async route => {
    if (!groups[1]) await delayed;
    await route.fulfill({ json: { groups, items: Object.values(groups).flat().filter(p => !p.decision),
      total: Object.keys(groups).length } });
  });
  const writes = [];
  await page.route('**/api/triage/groups/*', async route => {
    const group = new URL(route.request().url()).pathname.split('/').pop();
    writes.push([group, route.request().postDataJSON()]);
    delete groups[group];
    await route.fulfill({ json: { updated: 1 } });
  });
  await page.goto('/photos/#triage');
  const references = page.getByText('Compare with already decided photos (1)', { exact: true });
  const group = page.locator('.duplicate-group').filter({ has: references });
  await expect(group.getByRole('img', { name: 'Similar photo 10' })).toBeInViewport({ ratio: 1 });
  await expect(group.getByRole('button', { name: 'Junk remaining' })).toBeInViewport({ ratio: 1 });
  await expect(page.getByRole('checkbox', { name: 'Keep photo 12' })).toHaveCount(0);
  await expect(page.getByRole('img', { name: 'Previously kept photo 12' })).toBeHidden();
  await references.click();
  await expect(page.getByRole('img', { name: 'Previously kept photo 12' })).toBeVisible();
  await references.click();
  await group.getByRole('checkbox', { name: 'Keep photo 10' }).check();
  await page.getByRole('button', { name: 'Other actions for 1 selected' }).click();
  await expect(page.getByRole('button', { name: 'Clear selection' })).toBeVisible();
  await page.getByRole('button', { name: 'Hide selection actions' }).click();
  await group.getByRole('button', { name: 'Junk remaining' }).click();
  await expect(group).toHaveCount(0);
  releaseRefresh();
  await page.getByRole('button', { name: 'Keep all', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'No photos to review' })).toBeVisible();
  await page.reload();
  await expect(page.getByRole('heading', { name: 'No photos to review' })).toBeVisible();
  await expect(page.locator('.duplicate-group')).toHaveCount(0);
  expect(writes).toEqual([['1', { action: 'junk_all', keep_ids: [] }], ['2', { action: 'keep_all', keep_ids: [] }]]);
});
