import { test, expect } from '@playwright/test';

test.use({ viewport: { width: 390, height: 667 }, isMobile: true, hasTouch: true, locale: 'en-US', timezoneId: 'America/Los_Angeles' });

test('neutral mobile comparison recovers a crop without early exposure or repeating a completed face', async ({ page }) => {
  const pending = new Set([1, 2, 3, 4, 5]), answers = [];
  const items = () => [...pending].map(i => ({ item_key: `key${i}`, crop_url: `/photos/media/face/${i}?view=blind`,
    thumbnail_url: `/photos/media/thumb/${'1'.padStart(64, '0')}/256`, capture_day: i === 1 ? '2020-02-29' : null }));
  await page.route('**/photos/api/contributions', r => r.fulfill({ json: { tasks: { blind_faces: pending.size }, progress: {}, window_days: 7 } }));
  let firstCropAttempts = 0, release;
  const gate = new Promise(resolve => { release = resolve; });
  await page.route('**/photos/media/face/*', async r => {
    const url = new URL(r.request().url());
    expect(url.searchParams.get('view')).toBe('blind');
    if (url.pathname.endsWith('/1')) {
      if (++firstCropAttempts === 1) return r.fulfill({ status: 502 });
      await gate;
    }
    return r.fulfill({ contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="160" height="160"/>' });
  });
  await page.route('**/photos/api/blind-faces/queue', r => r.fulfill({ json: {
    enabled: true, eligible: pending.size, items: items(), people: [{ id: 8, name: 'Alex' }, { id: 7, name: 'Blair' }],
  } }));
  const exposures = [];
  await page.route('**/photos/api/blind-faces/*/exposed', r => {
    exposures.push(r.request().url().split('/').at(-2));
    return r.fulfill({ status: 204 });
  });
  await page.route('**/photos/api/blind-faces/*/answer', r => {
    const key = r.request().url().split('/').at(-2);
    expect(pending.delete(Number(key.slice(3)))).toBe(true);
    answers.push(r.request().postDataJSON());
    return r.fulfill({ status: 204 });
  });
  await page.goto('/photos/#library');
  await page.getByRole('link', { name: 'Help improve', exact: true }).tap();
  await page.getByRole('button', { name: 'Start blind review' }).click();
  await expect(page).toHaveURL(/#blind-faces$/);
  const btn = name => page.getByRole('button', { name, exact: true });
  const choice = page.getByRole('combobox', { name: 'Person in the face crop' });
  await expect.poll(() => firstCropAttempts).toBe(2);
  await expect(choice).toBeDisabled();
  await expect(page.getByRole('alert')).toHaveCount(0);
  expect(exposures).toEqual([]);
  release();
  await expect.poll(() => exposures).toEqual(['key1']);
  await expect(page.getByText('Save name labels this face in your library.', { exact: false })).toBeVisible();
  await expect(page.getByRole('img', { name: 'Face to identify' })).toBeInViewport({ ratio: 1 });
  await expect(page.getByText('Taken Feb 29, 2020')).toBeInViewport({ ratio: 1 });
  await expect(choice).toBeInViewport({ ratio: 1 });
  for (const name of ['Save name', 'Nobody on the list', 'Not a face', "Can't tell", 'Skip'])
    await expect(btn(name)).toBeInViewport({ ratio: 1 });
  await expect(choice).toHaveValue('');
  await expect(btn('Save name')).toBeDisabled();
  await expect(page.getByRole('heading', { name: 'Who is this?' })).toBeVisible();
  await expect(choice.locator('option')).toHaveText(['Choose a name…', 'Alex', 'Blair']);
  await choice.selectOption('8'); await btn('Save name').click();
  await expect(page.getByText('Date unknown')).toBeInViewport({ ratio: 1 });
  await expect(page.getByText('Taken Feb 29, 2020')).toHaveCount(0);
  await expect(choice).toHaveValue('');
  for (const name of ['Nobody on the list', 'Not a face', "Can't tell", 'Skip']) await btn(name).click();
  await expect(page.getByRole('heading', { name: 'Batch complete' })).toBeVisible();
  expect(answers).toEqual([{ response: 'named', person_id: 8, save_to_library: true }, { response: 'none' }, { response: 'not_face' },
    { response: 'unsure' }, { response: 'skipped' }]);
  await page.reload(); await expect(page.getByText('No blind face reviews are waiting.')).toBeVisible();
  expect(exposures.filter(key => key === 'key1')).toHaveLength(1);
  await page.getByRole('button', { name: 'Return to Help improve' }).click();
  await expect(btn('Start blind review')).toHaveCount(0);
});

test('Help improve ignores retired workflow metadata even from an old response', async ({ page }) => {
  const requests = [];
  page.on('request', r => { if (r.url().includes('/blind-faces/')) requests.push(r.url()); });
  await page.route('**/photos/api/contributions', r => r.fulfill({ json: {
    tasks: {}, progress: {}, window_days: 7,
    earlier_blind_names: { eligible: 2, already_verified: 1, protected: 1, changed: 1, preview_key: 'a'.repeat(64) },
    blind_redo: { eligible: 2, pending: 2, preview_key: 'b'.repeat(64) },
  } }));
  await page.goto('/photos/#contribute');
  await expect(page.getByRole('heading', { name: 'You are caught up' })).toBeVisible();
  await expect(page.getByRole('button', { name: /earlier names|Redo unknown|Resume corrections/ })).toHaveCount(0);
  await page.getByRole('button', { name: 'Refresh priorities' }).tap();
  expect(requests).toEqual([]);
});

for (const view of ['redo', 'unknown', '']) {
  test(`stale or unsupported blind view=${view} never starts an ordinary review`, async ({ page }) => {
    const requests = [];
    page.on('request', r => { if (r.url().includes('/blind-faces/')) requests.push(r.url()); });
    await page.goto(`/photos/#blind-faces?view=${view}`);
    const heading = page.getByRole('heading', { name: view === 'redo'
      ? 'Blind answer corrections have been retired' : 'Unknown blind review mode' });
    await expect(heading).toBeInViewport({ ratio: 1 });
    await expect(page.getByText('This link cannot start a review. Nothing was changed.')).toBeVisible();
    await expect(page.getByRole('combobox')).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'All blind-faces' })).toHaveCount(0);
    await page.getByRole('button', { name: 'Choose another task' }).tap();
    await expect(page).toHaveURL(/#contribute$/);
    await page.goBack();
    await expect(heading).toBeVisible();
    await page.reload();
    await expect(heading).toBeVisible();
    expect(requests).toEqual([]);
  });
}

test('a failed library name save keeps both photos, reload and every answer in reach on a phone', async ({ page }) => {
  const item = { item_key: 'key1', crop_url: '/photos/media/face/1',
    thumbnail_url: `/photos/media/thumb/${'1'.padStart(64, '0')}/256`, capture_day: '2020-02-29' };
  let pending = true, attempts = 0;
  await page.route('**/blind-faces/queue', r => r.fulfill({ json: {
    enabled: true, eligible: Number(pending), items: pending ? [item] : [], people: [{ id: 8, name: 'Alex' }],
  } }));
  await page.route('**/media/face/1', r => r.fulfill({ contentType: 'image/svg+xml',
    body: '<svg xmlns="http://www.w3.org/2000/svg" width="256" height="200"><rect width="256" height="200" fill="gray"/></svg>' }));
  await page.route('**/blind-faces/*/exposed', r => r.fulfill({ status: 204 }));
  const failure = 'Synthetic retryable save failure';
  await page.route('**/blind-faces/key1/answer', r => {
    expect(r.request().postDataJSON()).toEqual({ response: 'named', person_id: 8, save_to_library: true });
    if (++attempts === 1) return r.fulfill({ status: 503, json: { detail: failure } });
    pending = false;
    return r.fulfill({ status: 204 });
  });

  await page.goto('/photos/#blind-faces');
  const picker = page.getByRole('combobox', { name: 'Person in the face crop' });
  const button = name => page.getByRole('button', { name, exact: true });
  const save = button('Save name'), reload = button('Reload review');
  const otherAnswers = ['Nobody on the list', 'Not a face', "Can't tell", 'Skip'].map(button);
  await picker.selectOption('8');
  await save.tap();
  await expect(page.getByRole('alert')).toContainText(failure);
  await expect(picker).toHaveValue('8');
  for (const height of [667, 844]) {
    await page.setViewportSize({ width: 390, height });
    for (const name of ['Face to identify', 'Context for the face']) {
      const photo = page.getByRole('img', { name });
      await expect(photo).toHaveJSProperty('naturalWidth', 256);
      await expect(photo).toBeInViewport({ ratio: 1 });
    }
    await expect(page.getByText('Taken Feb 29, 2020')).toBeInViewport({ ratio: 1 });
    await expect(page.getByRole('alert')).toBeInViewport({ ratio: 1 });
    for (const control of [reload, picker, save, ...otherAnswers]) {
      await expect(control).toBeInViewport({ ratio: 1 });
      expect((await control.boundingBox()).height).toBeGreaterThanOrEqual(44);
      await control.tap({ trial: true });
    }
    await expect(page.locator('.blind-faces')).toHaveJSProperty('scrollTop', 0);
  }
  await page.setViewportSize({ width: 390, height: 667 });
  await reload.tap();
  await expect(page.getByRole('alert')).toHaveCount(0);
  await expect(picker).toHaveValue('');
  await picker.selectOption('8');
  await save.tap();
  await expect(page.getByRole('heading', { name: 'Batch complete' })).toBeFocused();
  await page.reload();
  await expect(page.getByText('No blind face reviews are waiting.')).toBeVisible();
  expect(attempts).toBe(2);
});
