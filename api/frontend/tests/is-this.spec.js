import { test, expect } from '@playwright/test';
import { mockPeople } from './people-fixture.js';

test.use({ hasTouch: true });

for (const additionalOnly of [false, true]) {
  test(`Done and surviving answer targets stay put during ${additionalOnly ? 'additional' : 'usual'} group review`, async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 667 });
    const person = { person_id: 1, name: 'Alex' };
    await mockPeople(page, () => [person]);
    await page.route('**/api/people/additional-groups*', r => r.fulfill({ json: {
      enabled: true, items: [{ ...person, count: 2 }], next_cursor: null,
    } }));
    await page.route('**/media/face/*', r => r.fulfill({ contentType: 'image/svg+xml',
      body: '<svg xmlns="http://www.w3.org/2000/svg" width="160" height="160"/>' }));
    const writes = [];
    let releaseFirst, releaseRefill, startedRefill, reads = 0;
    const first = new Promise(resolve => { releaseFirst = resolve; });
    const refill = new Promise(resolve => { releaseRefill = resolve; });
    const refillStarted = new Promise(resolve => { startedRefill = resolve; });
    await page.route('**/api/people/1/suggestions', async route => {
      const initial = ++reads === 1;
      if (initial) await first; else { startedRefill(); await refill; }
      const items = (initial ? [2, 3] : [4, 5, 6, 7, 8, 9]).map(id => ({
        cluster_id: id, face_id: id, ...(additionalOnly && { source: 'reviewed_examples', replay_token: 'a'.repeat(64) }),
      }));
      return route.fulfill({ json: { items: additionalOnly ? [] : items, additional_items: additionalOnly ? items : [] } });
    });
    await page.route('**/api/people/1/suggestions/*', route => {
      writes.push([Number(new URL(route.request().url()).pathname.split('/').pop()), route.request().postDataJSON().decision]);
      return route.fulfill({ json: { review_id: writes.length } });
    });
    await page.goto(`/photos/#${additionalOnly ? 'additional-groups' : 'people'}`);
    await page.getByRole('button', { name: additionalOnly ? 'Review groups for Alex' : 'Is this Alex?' }).click();
    const dialog = page.getByRole('dialog', { name: 'Is this Alex?' });
    const done = dialog.getByRole('button', { name: 'Done', exact: true });
    const card = id => dialog.locator('article').filter({ has: page.locator(`img[src*="/face/${id}?"]`) });
    const box = el => el.evaluate(n => { const { x, y, width, height } = n.getBoundingClientRect(); return { x, y, width, height }; });
    const doneBox = await box(done);
    releaseFirst();
    await expect.poll(() => card(2).getByRole('img').evaluate(n => n.naturalWidth)).toBeGreaterThan(0);
    expect(await box(done)).toEqual(doneBox);
    const yes = card(3).getByRole('button', { name: 'Yes' }), no = card(3).getByRole('button', { name: 'No' });
    const yesBox = await box(yes), noBox = await box(no);
    await card(2).getByRole('button', { name: 'No' }).click();
    await expect(card(2)).toHaveCount(0);
    expect(await box(yes)).toEqual(yesBox);
    expect(await box(no)).toEqual(noBox);
    expect(await box(done)).toEqual(doneBox);
    await yes.click();await refillStarted;
    expect(await box(done)).toEqual(doneBox);
    releaseRefill();await expect(card(4)).toBeVisible();
    expect(await box(done)).toEqual(doneBox);
    await page.touchscreen.tap(doneBox.x + doneBox.width / 2, doneBox.y + doneBox.height / 2);
    await expect(dialog).toHaveCount(0);
    expect(writes).toEqual([[2, 'no'], [3, 'yes']]);
  });
}

for (const decision of ['Yes', 'No']) {
  test(`Is this records ${decision} without a flow-specific undo button`, async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 740 });
    await mockPeople(page, () => [{ person_id: 1, name: 'Alex', photo_count: 2 }]);
    let reviewed = false;
    await page.route('**/photos/api/people/1/suggestions', route => route.fulfill({ json: {
      items: reviewed ? [] : [{ cluster_id: 2, face_id: 1 }],
    } }));
    await page.route('**/photos/api/people/1/suggestions/2', route => {
      expect(route.request().postDataJSON()).toEqual(decision === 'Yes' ? { decision: 'yes', preview_face_id: 1 } : { decision: 'no' });
      reviewed = true;
      return route.fulfill({ json: { decision: decision.toLowerCase(), review_id: 123 } });
    });
    await page.goto('/photos/#people');
    await page.getByRole('button', { name: 'Is this Alex?', exact: true }).click();
    const dialog = page.getByRole('dialog', { name: 'Is this Alex?' });
    await expect.poll(() => dialog.getByRole('img').evaluate(img => img.naturalWidth)).toBeGreaterThan(0);
    await expect(dialog.getByRole('button', { name: /Undo/ })).toHaveCount(0);
    await dialog.getByRole('button', { name: decision, exact: true }).click();
    await expect(dialog.getByText('No unknown faces look like Alex.')).toBeVisible();
    await expect(dialog.getByRole('alert')).toHaveCount(0);
    await expect(page.locator('.error-banner')).toHaveCount(0);
    expect(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
    await dialog.getByRole('button', { name: 'Done' }).click();
    await expect(dialog).toHaveCount(0);
  });
}

test('phone reviews replay and visual matches without repeating answers, and refuses stale evidence', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 740 });
  await mockPeople(page, () => [{ person_id: 1, name: 'Alex', photo_count: 2 }]);
  const token = 'a'.repeat(64);
  let items = [
    { cluster_id: 2, face_id: 1, source: 'reviewed_examples', replay_token: token },
    { cluster_id: 3, face_id: 1, source: 'visual_match' },
    { cluster_id: 4, face_id: 1, source: 'reviewed_examples', replay_token: token },
  ];
  let start;
  const ready = new Promise(resolve => { start = resolve; });
  await page.route('**/photos/api/people/1/suggestions', async route => {
    await ready;
    await route.fulfill({ json: { items } });
  });

  const decisions = [];
  await page.route('**/photos/api/people/1/suggestions/*', route => {
    const cluster = Number(route.request().url().split('/').at(-1));
    const body = route.request().postDataJSON();
    decisions.push([cluster, body]);
    items = items.filter(item => item.cluster_id !== cluster);
    if (cluster === 4) return route.fulfill({ status: 409, json: { detail: 'This suggestion changed. Reopen the dialog.' } });
    return route.fulfill({ json: { decision: body.decision, review_id: cluster } });
  });
  await page.goto('/photos/#people');
  const open = page.getByRole('button', { name: 'Is this Alex?', exact: true });
  await open.click();
  const dialog = page.getByRole('dialog', { name: 'Is this Alex?' });
  await expect(dialog.getByText('Finding possible matches…')).toBeVisible();
  start();
  const card = dialog.locator('article').first();
  for (const [source, action] of [['From reviewed examples', 'Yes'], ['Visual match', 'No'], ['From reviewed examples', 'No']]) {
    await expect(card.getByText(source)).toBeVisible();
    await expect.poll(() => card.getByRole('img').evaluate(img => img.naturalWidth)).toBeGreaterThan(0);
    for (const target of [card.getByRole('img'), card.getByRole('button', { name: 'Yes' }), card.getByRole('button', { name: 'No' })])
      await expect(target).toBeInViewport({ ratio: 1 });
    await expect(card.getByRole('button', { name: action })).toHaveCSS('min-height', '44px');
    await card.getByRole('button', { name: action }).click();
  }
  await expect(dialog.getByRole('alert')).toContainText('Reopen the dialog');
  await dialog.getByRole('button', { name: 'Refresh suggestions' }).click();
  await expect(dialog.getByText('No unknown faces look like Alex.')).toBeVisible();
  expect(decisions).toEqual([[2, { decision: 'yes', preview_face_id: 1, replay_token: token, replay_list: 'usual' }],
    [3, { decision: 'no' }], [4, { decision: 'no', preview_face_id: 1, replay_token: token, replay_list: 'usual' }]]);
  expect(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
});

test('additional reviewed groups are opt-in and do not replace the ordinary phone cards', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 740 });
  await mockPeople(page, () => [{ person_id: 1, name: 'Alex', photo_count: 2 }]);
  const token = 'b'.repeat(64);
  let extra = [{ cluster_id: 9, face_id: 1, source: 'reviewed_examples', replay_token: token }];
  await page.route('**/photos/api/people/1/suggestions', route => route.fulfill({ json: {
    items: [{ cluster_id: 2, face_id: 1, source: 'visual_match' }], additional_items: extra,
  } }));
  await page.route('**/photos/api/people/1/suggestions/9', route => {
    expect(route.request().postDataJSON()).toEqual({ decision: 'no', preview_face_id: 1, replay_token: token, replay_list: 'additional' });
    extra = [];
    return route.fulfill({ json: { decision: 'no', review_id: 2 } });
  });
  await page.goto('/photos/#people');
  await page.getByRole('button', { name: 'Is this Alex?', exact: true }).click();
  const dialog = page.getByRole('dialog');
  await expect(dialog.getByText('Visual match', { exact: true })).toBeVisible();
  await expect(dialog.getByText('From reviewed examples', { exact: true })).toHaveCount(0);
  await dialog.getByRole('button', { name: 'Additional groups from reviewed examples (1)' }).click();
  await expect(dialog.getByText('From reviewed examples', { exact: true })).toBeVisible();
  await expect.poll(() => dialog.getByRole('img').evaluate(img => img.naturalWidth)).toBeGreaterThan(0);
  for (const control of [dialog.getByRole('img'), dialog.getByRole('button', { name: 'Yes' }), dialog.getByRole('button', { name: 'No' })])
    await expect(control).toBeInViewport({ ratio: 1 });
  await dialog.getByRole('button', { name: 'No' }).click();
  await expect(dialog.getByText('No additional groups to review.')).toBeVisible();
  await dialog.getByRole('button', { name: 'Back to usual matches' }).click();
  await expect(dialog.getByText('Visual match', { exact: true })).toBeVisible();
  await expect(dialog.getByRole('button', { name: /Additional groups/ })).toHaveCount(0);
});

test('People and Help improve lead directly to additional groups and distinguish empty, paused and failed lookup', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 667 });
  const person = { person_id: 1, name: 'Alex' };
  await mockPeople(page, () => [person]);
  const token = 'c'.repeat(64);
  let state = 'failed';
  const remaining = new Set([2, 3]);
  await page.route('**/api/people/additional-groups*', route => {
    if (state === 'failed') return route.fulfill({ status: 422, json: { detail: 'Lookup unavailable' } });
    if (state === 'enabled' && !new URL(route.request().url()).searchParams.has('after'))
      return route.fulfill({ json: { enabled: true, items: [], next_cursor: 7 } });
    const items = state === 'enabled' && remaining.size ? [{ ...person, count: remaining.size }] : [];
    return route.fulfill({ json: { enabled: state === 'enabled', items, next_cursor: null } });
  });
  await page.route('**/api/people/1/suggestions', route => route.fulfill({ json: {
    items: [{ face_id: 1, cluster_id: 4, source: 'visual_match' }], additional_items: [...remaining].map(id => ({
      face_id: 1, cluster_id: id, replay_token: token, source: 'reviewed_examples' })),
  } }));
  const writes = [];
  await page.route('**/api/people/1/suggestions/*', route => {
    const body = route.request().postDataJSON();expect(body.replay_list).toBe('additional');
    expect(remaining.delete(Number(new URL(route.request().url()).pathname.split('/').pop()))).toBe(true);
    writes.push(body.decision);return route.fulfill({ json: { decision: body.decision, review_id: writes.length } });
  });
  const shortcut = page.locator('.heading-actions a[href="#additional-groups"]');
  await page.goto('/photos/#people');
  await expect(page.getByText('Could not check for additional face groups: Lookup unavailable')).toBeVisible();
  await expect(shortcut).toHaveCount(0);
  state = 'paused';
  await page.getByRole('button', { name: 'Retry lookup' }).click();
  await expect(page.getByRole('button', { name: 'Retry lookup' })).toHaveCount(0);
  await expect(shortcut).toHaveCount(0);
  await page.goto('/photos/#additional-groups');
  await expect(page.getByText('Suggestions from reviewed examples are paused.')).toBeVisible();
  state = 'enabled';
  for (const surface of ['people', 'contribute']) {
    await page.goto(`/photos/#${surface}`);
    await expect(shortcut).toHaveAccessibleName('Review 2 additional face groups');
    await expect(shortcut).toHaveClass(/\bprimary\b/);
    await expect(shortcut).toBeInViewport({ ratio: 1 });
    await shortcut.click();
    await expect(page.getByRole('button', { name: 'Review groups for Alex' })).toBeVisible();
  }
  await expect(page).toHaveURL(/#additional-groups$/);
  await page.getByRole('button', { name: 'Review groups for Alex' }).click();
  const dialog = page.getByRole('dialog',{ name: 'Is this Alex?' });
  await expect(dialog.getByText('Visual match', { exact: true })).toHaveCount(0);
  for (const action of ['No','Yes']) {
    const expectedRemaining = remaining.size - 1;
    const card = dialog.locator('article').first();
    await expect.poll(() => card.getByRole('img').evaluate(img => img.naturalWidth)).toBeGreaterThan(0);
    for (const control of [card.getByRole('img'),card.getByRole('button',{name:'Yes'}),card.getByRole('button',{name:'No'})])
      await expect(control).toBeInViewport({ ratio: 1 });
    await card.getByRole('button',{ name: action }).click();
    await expect(dialog.locator('article')).toHaveCount(expectedRemaining);
  }
  await expect(dialog.getByText('No additional groups to review.')).toBeVisible();
  await dialog.getByRole('button',{ name: 'Done' }).click();
  await expect(page.getByText('No additional groups are waiting right now.')).toBeVisible();
  await page.reload();
  await expect(page.getByText('No additional groups are waiting right now.')).toBeVisible();
  for (const surface of ['people', 'contribute']) {
    const checked = page.waitForResponse(r => r.url().endsWith('/people/additional-groups?after=7'));
    await page.goto(`/photos/#${surface}`);
    await checked;
    await expect(shortcut).toHaveCount(0);
  }
  remaining.add(5);
  await page.getByRole('button', { name: 'Refresh priorities' }).click();
  await expect(shortcut).toHaveAccessibleName('Review 1 additional face group');
  expect(writes).toEqual(['no','yes']);
});

test('a visible Help improve page calls out newly available groups without asking for reviews in the background', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 667 });
  await page.clock.install();
  await page.route('**/api/contributions', r => r.fulfill({ json: { tasks: {}, progress: {}, window_days: 7 } }));
  let count = 0, reads = 0;
  await page.route('**/api/people/additional-groups*', r => {
    reads++;
    return r.fulfill({ json: { enabled: true, items: count ? [{ person_id: 1, name: 'Alex', count }] : [], next_cursor: null } });
  });
  const posts = [];
  page.on('request', r => { if (r.method() === 'POST') posts.push(r.url()); });
  await page.goto('/photos/#contribute');
  const shortcut = page.locator('.heading-actions a[href="#additional-groups"]');
  await expect(page.getByRole('heading', { name: 'You are caught up' })).toBeVisible();
  await expect(shortcut).toHaveCount(0);
  expect(reads).toBe(1);
  count = 1;
  await page.clock.fastForward(5 * 60000);
  await expect(shortcut).toHaveAccessibleName('Review 1 additional face group');
  await expect(shortcut).toBeInViewport({ ratio: 1 });
  await expect(page.getByRole('heading', { name: 'You are caught up' })).toHaveCount(0);
  await page.evaluate(() => {
    Object.defineProperty(document, 'hidden', { value: true, configurable: true });
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await page.clock.fastForward(10 * 60000);
  expect(reads).toBe(2);
  count = 0;
  const checked = page.waitForResponse(r => r.url().endsWith('/people/additional-groups'));
  await page.evaluate(() => { delete document.hidden; document.dispatchEvent(new Event('visibilitychange')); });
  await checked;
  await expect(shortcut).toHaveCount(0);
  await expect(page.getByRole('heading', { name: 'You are caught up' })).toBeVisible();
  expect(posts).toEqual([]);
});
