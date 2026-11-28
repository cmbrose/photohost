import { test, expect } from '@playwright/test';

for (const view of ['ready', 'conflicts']) {
  test(`pair readiness waits for both originals and reports once per ${view} selection`, async ({ page, request }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    const keeper = await (await request.get('/photos/api/photos/200')).json();
    const candidate = await (await request.get('/photos/api/photos/201')).json();
    const pairs = [801, 802].map(id => ({
      photo_id: id, keeper_id: 200, evaluation_id: id, keeper: { ...keeper, original_url: `${keeper.original_url}?timing=A` },
      candidate: { ...candidate, id, original_url: `${candidate.original_url}?timing=B${id}` },
      pair_feedback: view === 'conflicts' ? { id: id + 1000, label: 'keep_both', decision: 'false_positive' } : null,
      keep_both_conflict: view === 'conflicts',
    }));
    let pageLoads = 0;
    await page.route('**/photos/api/duplicate-preview?*', route => {
      pageLoads++;
      return route.fulfill({ json: { items: pairs, summary: [], next_cursor: null, keep_both_junk: view === 'conflicts' ? 2 : 0 } });
    });
    await page.route('**/photos/api/duplicate-preview/*/feedback', route => route.fulfill({ json: { id: 900, decision: 'correct' } }));
    await page.route('**/photos/api/duplicate-preview/feedback/*/decision', route => route.fulfill({ json: { status: 'junk' } }));
    let releaseA, releaseB;
    const aGate = new Promise(resolve => { releaseA = resolve; });
    const bGate = new Promise(resolve => { releaseB = resolve; });
    await page.route('**/photos/media/original/**', async route => {
      await (new URL(route.request().url()).searchParams.get('timing') === 'A' ? aGate : bGate);
      await route.fulfill({ contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="160" height="160"/>' });
    });
    const samples = [];
    page.on('request', r => {
      const url = new URL(r.url());
      if (url.pathname === '/photos/api/client-timing' && url.searchParams.get('m') !== 'ttfb') samples.push(Object.fromEntries(url.searchParams));
    });
    await page.goto(`/photos/#duplicate-preview?view=${view}`, { waitUntil: 'domcontentloaded' });
    const answer = page.getByRole('button', { name: view === 'conflicts' ? 'Leave B as junk' : 'Exact copy', exact: true });
    await expect(answer).toBeDisabled();
    await page.waitForTimeout(200);
    releaseA();
    await expect(page.getByAltText('A keeper photo 200')).toHaveJSProperty('naturalWidth', 160);
    expect(samples).toEqual([]);
    releaseB();
    await expect(answer).toBeEnabled();
    await expect.poll(() => samples.length).toBe(1);
    await page.getByRole('button', { name: 'Flip A/B - showing A' }).click();
    await page.getByRole('button', { name: '100% detail', exact: true }).click();
    await page.waitForTimeout(100);
    expect(samples).toHaveLength(1);
    await answer.click();
    await expect(page.getByRole('combobox', { name: 'Duplicate pair' })).toHaveValue('802');
    await expect.poll(() => samples.length).toBe(2);
    expect(samples.map(({ m, page, f }) => ({ m, page, f }))).toEqual([
      { m: 'pair', page: view === 'conflicts' ? 'duplicate-conflicts' : 'duplicate-preview', f: '0' },
      { m: 'next-pair', page: view === 'conflicts' ? 'duplicate-conflicts' : 'duplicate-preview', f: '0' },
    ]);
    for (const sample of samples) {
      expect(Object.keys(sample).sort()).toEqual(['f', 'm', 'page', 'v']);
      expect(sample.v).toMatch(/^\d{1,6}$/);
    }
    expect(Number(samples[0].v)).toBeGreaterThanOrEqual(200);
    expect(pageLoads).toBe(1);
  });
}

for (const state of ['empty', 'broken-image', 'hidden', 'hidden-at-start', 'abandoned']) {
  test(`pair readiness excludes ${state} comparisons`, async ({ page, request }) => {
    const keeper = await (await request.get('/photos/api/photos/200')).json();
    const candidate = await (await request.get('/photos/api/photos/201')).json();
    await page.route('**/photos/api/duplicate-preview?*', route => route.fulfill({ json: {
      items: state === 'empty' ? [] : [{ photo_id: 801, keeper_id: 200, evaluation_id: 801, keeper, candidate }],
      summary: [], next_cursor: null, keep_both_junk: 0,
    } }));
    let release;
    const gate = new Promise(resolve => { release = resolve; });
    await page.route('**/photos/media/original/**', async route => {
      await gate;
      await route.fulfill({ contentType: 'image/svg+xml', body: state === 'broken-image' ? 'invalid'
        : '<svg xmlns="http://www.w3.org/2000/svg" width="160" height="160"/>' });
    });
    const samples = [];
    page.on('request', r => {
      const url = new URL(r.url());
      if (url.pathname === '/photos/api/client-timing' && url.searchParams.get('m') !== 'ttfb') samples.push(r.url());
    });
    if (state === 'hidden-at-start') await page.addInitScript(() => {
      Object.defineProperty(document, 'hidden', { configurable: true, get: () => true });
    });
    await page.goto('/photos/#duplicate-preview', { waitUntil: 'domcontentloaded' });
    if (state === 'empty') await expect(page.getByText('No comparisons need your review right now.', { exact: false })).toBeVisible();
    else await expect(page.getByRole('combobox', { name: 'Duplicate pair' })).toBeVisible();
    if (state === 'hidden') await page.evaluate(() => {
      Object.defineProperty(document, 'hidden', { configurable: true, get: () => true });
      document.dispatchEvent(new Event('visibilitychange'));
      Object.defineProperty(document, 'hidden', { configurable: true, get: () => false });
    });
    if (state === 'hidden-at-start') await page.evaluate(() => {
      Object.defineProperty(document, 'hidden', { configurable: true, get: () => false });
    });
    if (state === 'abandoned') await page.getByRole('button', { name: 'Timeline', exact: true }).click();
    release();
    await page.waitForTimeout(200);
    if (state === 'broken-image') {
      const error = page.getByText(/Cannot load original photo \d+\. No comparison judgment can be made\./);
      await expect(error).toHaveCount(0);
      await expect(error).toBeVisible({ timeout: 11000 });
      await expect(page.getByRole('button', { name: 'Exact copy', exact: true })).toBeDisabled();
    }
    expect(samples.filter(url => new URL(url).searchParams.get('page')?.startsWith('duplicate'))).toEqual([]);
  });
}

test('A/B shadow review persists feedback without changing photos, supports detail and pagination', async ({ page, request }) => {
  const before = await (await request.get('/photos/api/photos/201')).json();
  await page.goto('/photos/#triage');
  await page.getByRole('link', { name: 'Review duplicates' }).click();
  await expect(page.getByRole('heading', { name: 'Check whether both photos are worth keeping' })).toBeVisible();
  await expect(page.getByAltText('A keeper photo 200')).toBeVisible();
  await expect(page.getByAltText('B candidate photo 201')).toBeVisible();
  await expect.poll(() => page.getByAltText('B candidate photo 201').evaluate(img => img.naturalWidth)).toBe(1200);
  await page.getByRole('button', { name: '100% detail' }).click();
  await expect(page.getByAltText('B candidate photo 201')).toHaveClass(/\bnative\b/);
  const panes = page.locator('.image-pane');
  await panes.first().evaluate(el => el.scrollTo(75, 90));
  await expect.poll(() => panes.last().evaluate(el => el.scrollTop)).toBe(90);
  await page.getByRole('button', { name: 'Single-image flip' }).click();
  await expect(page.getByAltText('B candidate photo 201')).toBeHidden();
  await page.getByRole('button', { name: 'Flip A/B - showing A' }).click();
  await expect(page.getByAltText('B candidate photo 201')).toBeVisible();
  await expect.poll(() => panes.last().evaluate(el => el.scrollTop)).toBe(90);
  await page.getByRole('button', { name: 'Keep both; meaningful difference', exact: true }).click();
  await expect(page.getByRole('status')).toContainText('Saved: keep both');
  await expect(page.getByRole('combobox', { name: 'Duplicate pair' })).toHaveValue('202');
  await expect(page.getByAltText('A keeper photo 200')).toBeVisible();
  await page.reload();
  const pairFilter = page.getByRole('combobox', { name: 'Pair review filter' });
  await expect(pairFilter).toHaveValue('ready');
  await expect(page.getByRole('combobox', { name: 'Duplicate pair' }).locator('option[value="201"]')).toHaveCount(0);
  await expect(page.getByRole('combobox', { name: 'Duplicate pair' })).toHaveValue('202');
  await pairFilter.selectOption('reviewed');
  await expect(page.getByRole('combobox', { name: 'Duplicate pair' })).toHaveValue('201');
  await expect(page.getByText('Saved feedback: Keep both; meaningful difference', { exact: false })).toBeVisible();
  await page.getByText('Why this pair was suggested', { exact: true }).click();
  await expect(page.getByText('blocked by false-positive feedback', { exact: false })).toBeVisible();
  await page.getByRole('button', { name: 'Exact copy', exact: true }).click();
  await expect(page.getByRole('status')).toContainText('Saved: exact copy');
  const after = await (await request.get('/photos/api/photos/201')).json();
  for (const key of ['decision', 'junk_tier', 'visibility', 'junk_since', 'decided_at']) expect(after[key]).toEqual(before[key]);
  await pairFilter.selectOption('unreviewed');
  await expect(page.getByRole('combobox', { name: 'Duplicate pair' }).locator('option')).toHaveCount(12);
  const pairSelect = page.getByRole('combobox', { name: 'Duplicate pair' });
  await pairSelect.selectOption(await pairSelect.locator('option').last().getAttribute('value'));
  await page.getByRole('button', { name: 'Keep both; meaningful difference', exact: true }).click();
  await expect(page.getByRole('combobox', { name: 'Duplicate pair' }).locator('option')).toHaveCount(11);
  await pairFilter.selectOption('reviewed');
  await expect(page.getByRole('combobox', { name: 'Duplicate pair' }).locator('option')).toHaveCount(2);
  await pairSelect.selectOption('213');
  await page.getByText('Why this pair was suggested', { exact: true }).click();
  await expect(page.getByText('explicit Keep protected', { exact: false })).toBeVisible();
  await page.getByRole('button', { name: 'Keep both; meaningful difference', exact: true }).click();
  await expect(page.getByRole('status')).toContainText('Last pair reviewed.');
  await expect(pairSelect.locator('option')).toHaveCount(2);
  await pairFilter.selectOption('all');
  await expect(pairSelect.locator('option')).toHaveCount(12);
  await page.getByRole('button', { name: 'Next pairs' }).click();
  await expect(pairSelect.locator('option')).toHaveCount(1);
  await page.getByRole('button', { name: 'Previous pairs' }).click();
  await expect(page.getByRole('combobox', { name: 'Duplicate pair' }).locator('option')).toHaveCount(12);
});

test('phone comparison controls remain usable and failed feedback is visible', async ({ page }) => {
  await page.setViewportSize({ width: 360, height: 740 });
  await page.route('**/duplicate-preview/*/feedback', route => route.fulfill({ status: 503, json: { detail: 'Feedback unavailable' } }));
  await page.goto('/photos/#duplicate-preview');
  await expect(page.getByRole('button', { name: 'Flip A/B - showing A' })).toBeVisible();
  await expect(page.getByAltText(/B candidate photo/)).toBeHidden();
  await page.locator('.image-pane').first().scrollIntoViewIfNeeded();
  const controls = page.locator('.review-actions');
  await expect(controls).toBeInViewport();
  const beforeFlip = await page.locator('.settings-content').evaluate(el => el.scrollTop);
  await page.getByRole('button', { name: 'Flip A/B - showing A' }).click();
  await expect(page.getByAltText(/B candidate photo/)).toBeVisible();
  expect(await page.locator('.settings-content').evaluate(el => el.scrollTop)).toBe(beforeFlip);
  const selectedPair = await page.getByRole('combobox', { name: 'Duplicate pair' }).inputValue();
  await page.getByRole('button', { name: 'Exact copy', exact: true }).click();
  await expect(page.getByRole('alert')).toHaveText('Feedback unavailable');
  await expect(page.getByRole('combobox', { name: 'Duplicate pair' })).toHaveValue(selectedPair);
  expect(await page.locator('.duplicate-preview').evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
});

for (const [width, height] of [[390, 844], [360, 740]]) {
  for (const view of ['ready', 'conflicts']) {
    test(`phone ${width}x${height} ${view} review shows the image and every answer without scrolling`, async ({ page, request }) => {
      await page.setViewportSize({ width, height });
      if (view === 'conflicts') {
        const keeper = await (await request.get('/photos/api/photos/200')).json();
        const candidate = await (await request.get('/photos/api/photos/201')).json();
        const items = [501, 502].map(id => ({
          photo_id: id, keeper_id: 200, evaluation_id: id, keeper,
          candidate: { ...candidate, id, decision: 'junk', original_url: `${candidate.original_url}?conflict=${id}` },
          pair_feedback: { id: id + 1000, label: 'keep_both', decision: 'false_positive', reviewed_at: '2026-11-20' },
          keep_both_conflict: true, rejected: true,
        }));
        await page.route('**/photos/api/duplicate-preview?*', route => route.fulfill({
          json: { items, summary: [], keep_both_junk: items.length, next_cursor: null } }));
      }
      await page.goto(`/photos/#duplicate-preview${view === 'conflicts' ? '?view=conflicts' : ''}`);
      const answers = view === 'conflicts'
        ? [page.getByRole('button', { name: /^Keep B #\d+$/ }), page.getByRole('button', { name: 'Prefer B; junk A', exact: true }),
          page.getByRole('button', { name: 'Leave B as junk', exact: true })]
        : ['Exact copy', 'Near-duplicate; B is redundant', 'Keep both; meaningful difference']
          .map(name => page.getByRole('button', { name, exact: true }));
      for (const answer of answers) await expect(answer).toBeEnabled();
      const flip = page.getByRole('button', { name: 'Flip A/B - showing A' });
      const pane = page.locator('figure:not(.concealed) .image-pane');
      const box = async locator => locator.evaluate(el => { const r = el.getBoundingClientRect(); return { top: r.top, bottom: r.bottom }; });
      const fits = async () => {
        const image = await box(pane);
        const actions = await box(page.locator('.review-actions'));
        expect(image.top).toBeGreaterThanOrEqual(0);
        expect(image.bottom).toBeLessThanOrEqual(actions.top + 1);
        expect(actions.bottom).toBeLessThanOrEqual(height + 1);
        for (const control of [flip, ...answers]) await expect(control).toBeInViewport({ ratio: 1 });
      };
      await fits();
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
      await expect(page.getByRole('combobox', { name: 'Pair review filter' })).toHaveValue(view);
      await page.route('**/photos/api/duplicate-preview/*/feedback', route => route.fulfill({ json: { id: 900, decision: 'false_positive' } }));
      await page.route('**/photos/api/duplicate-preview/feedback/*/decision', route => route.fulfill({ json: { status: 'junk' } }));
      const pairSelect = page.getByRole('combobox', { name: 'Duplicate pair' });
      for (let answered = 0; answered < 2; answered += 1) {
        const pair = await pairSelect.inputValue();
        await answers[2].click();
        await expect(pairSelect.locator(`option[value="${pair}"]`)).toHaveCount(0);
        if (view === 'conflicts' && answered === 1) break;
        for (const answer of answers) await expect(answer).toBeEnabled();
        await fits();
      }
    });
  }
}

test('Keep both on a junked candidate offers an explicit Keep and changes nothing by itself', async ({ page, request }) => {
  expect((await request.post('/photos/api/decisions', { data: { photo_ids: [205], decision: 'junk' } })).ok()).toBe(true);
  await page.goto('/photos/#duplicate-preview');
  const pairSelect = page.getByRole('combobox', { name: 'Duplicate pair' });
  await pairSelect.selectOption('205');
  await page.getByRole('button', { name: 'Keep both; meaningful difference', exact: true }).click();
  await expect(page.getByRole('status')).toContainText('Saved: keep both');
  await expect(page.getByText('B is still marked junk.')).toBeVisible();
  expect((await (await request.get('/photos/api/photos/205')).json()).decision).toBe('junk');
  const pairFilter = page.getByRole('combobox', { name: 'Pair review filter' });
  await expect(pairFilter.locator('option[value="conflicts"]')).toHaveText('Not duplicates, but B still junk (1)');
  await pairFilter.selectOption('conflicts');
  await expect(pairSelect).toHaveValue('205');
  await page.getByRole('button', { name: 'Keep B #205' }).first().click();
  await expect(page.getByRole('status')).toContainText('Kept B #205');
  expect((await (await request.get('/photos/api/photos/205')).json()).decision).toBe('keep');
  await expect(pairFilter.locator('option[value="conflicts"]')).toHaveText('Not duplicates, but B still junk (0)');
  await expect(page.getByRole('region', { name: 'Conflict session complete' })).toBeVisible();
});

test('conflict sessions stop after ten explicit decisions without repeating duplicate labels', async ({ page, request }) => {
  const keeper = await (await request.get('/photos/api/photos/200')).json();
  const candidate = await (await request.get('/photos/api/photos/201')).json();
  let remaining = Array.from({ length: 12 }, (_, index) => ({
    photo_id: 301 + index, keeper_id: 300, evaluation_id: 1001 + index,
    pair_feedback: { id: 2001 + index, label: 'keep_both', decision: 'false_positive', reviewed_at: '2026-11-20' },
    keeper: { ...keeper, id: 300, decision: 'keep' },
    candidate: { ...candidate, id: 301 + index, decision: 'junk',
      original_url: `${candidate.original_url}?fixture=${301 + index}` },
    keep_both_conflict: true, rejected: true
  }));
  let resolutions = 0;
  let labelWrites = 0;
  let pageLoads = 0;
  await page.route('**/photos/api/duplicate-preview?*', route => {
    pageLoads += 1;
    return route.fulfill({
    json: { items: remaining.slice(0, 10), summary: [], keep_both_junk: remaining.length,
      next_cursor: remaining.length > 10 ? remaining[9].photo_id : null },
    });
  });
  await page.route('**/photos/api/duplicate-preview/feedback/*/decision', route => {
    expect(route.request().postDataJSON()).toEqual({ decision: 'junk', resolve_conflict: true });
    resolutions += 1;
    remaining = remaining.slice(1);
    return route.fulfill({ json: { status: 'junk' } });
  });
  await page.route('**/photos/api/duplicate-preview/*/feedback', route => {
    labelWrites += 1;
    return route.fulfill({ json: { id: 999 } });
  });
  await page.goto('/photos/#duplicate-preview?view=conflicts');
  await expect(page.getByRole('button', { name: 'Exact copy', exact: true })).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Next pairs' })).toHaveCount(0);
  // Both valid outcomes for a conflict must be offered; a missing exit traps people in a loop.
  await expect(page.getByRole('button', { name: /^Keep B #\d+$/ })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Prefer B; junk A', exact: true })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Leave B as junk', exact: true })).toBeVisible();
  for (let count = 1; count <= 10; count += 1) {
    await page.getByRole('button', { name: 'Leave B as junk', exact: true }).click();
    await expect(page.getByText(`${count} of 10 decisions in this short session.`, { exact: true })).toBeVisible();
  }
  await expect(page.getByRole('heading', { name: 'Good stopping point' })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Leave B as junk', exact: true })).toHaveCount(0);
  expect(resolutions).toBe(10);
  expect(labelWrites).toBe(0);
  // Answers consume the loaded queue instead of re-querying page zero.
  expect(pageLoads).toBeLessThanOrEqual(2);
  await page.getByRole('button', { name: 'Review another short session' }).click();
  await expect(page.getByText('0 of 2 decisions in this short session.', { exact: true })).toBeVisible();
  expect(resolutions).toBe(10);
});

test('next originals are preloaded in memory and answers do not wait for another queue request', async ({ page, request }) => {
  const keeper = await (await request.get('/photos/api/photos/200')).json();
  const candidate = await (await request.get('/photos/api/photos/201')).json();
  let pageLoads = 0;
  const pairs = [401, 402, 403].map(id => ({
    photo_id: id, keeper_id: 200, evaluation_id: id,
    keeper, candidate: { ...candidate, id, original_url: `${candidate.original_url}?preload=${id}` },
  }));
  await page.route('**/photos/api/duplicate-preview?*', route => {
    pageLoads += 1;
    return route.fulfill({ json: { items: pairs, next_cursor: null, summary: [], keep_both_junk: 0 } });
  });
  await page.route('**/photos/api/duplicate-preview/*/feedback', route => route.fulfill({ json: { id: 900, decision: 'correct' } }));
  await page.goto('/photos/#duplicate-preview');
  await expect.poll(() => page.evaluate(() => performance.getEntriesByType('resource')
    .filter(entry => entry.name.includes('preload=402')).length)).toBeGreaterThan(0);
  await page.getByRole('button', { name: 'Exact copy', exact: true }).click();
  await expect(page.getByRole('combobox', { name: 'Duplicate pair' })).toHaveValue('402');
  await expect(page.getByAltText('B candidate photo 402')).toHaveAttribute('src', /^blob:/);
  await expect(page.getByRole('button', { name: 'Exact copy', exact: true })).toBeEnabled();
  expect(pageLoads).toBe(1);
});

for (const fail of [false, true]) {
  test(`selecting a pending original ${fail ? 'recovers from a transient preload failure' : 'reuses its download'}`, async ({ page, request }) => {
    const keeper = await (await request.get('/photos/api/photos/200')).json();
    const candidate = await (await request.get('/photos/api/photos/201')).json();
    const pairs = [901, 902].map(id => ({
      photo_id: id, keeper_id: 200, evaluation_id: id, keeper,
      candidate: { ...candidate, id, original_url: `${candidate.original_url}?pending=${id}` },
    }));
    await page.route('**/photos/api/duplicate-preview?*', route => route.fulfill({
      json: { items: pairs, next_cursor: null, summary: [], keep_both_junk: 0 },
    }));
    await page.route('**/photos/api/duplicate-preview/*/feedback', route => route.fulfill({ json: { id: 900, decision: 'correct' } }));
    let release;
    const gate = new Promise(resolve => { release = resolve; });
    let downloads = 0;
    await page.route('**/photos/media/original/**', async route => {
      if (new URL(route.request().url()).searchParams.get('pending') === '902') {
        downloads++;
        if (downloads === 1) {
          await gate;
          if (fail) return route.fulfill({ status: 503 });
        }
      }
      return route.fulfill({ contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="160" height="160"/>' });
    });
    await page.goto('/photos/#duplicate-preview');
    const answer = page.getByRole('button', { name: 'Exact copy', exact: true });
    await expect(answer).toBeEnabled();
    await expect.poll(() => downloads).toBe(1);
    await answer.click();
    await expect(page.getByRole('combobox', { name: 'Duplicate pair' })).toHaveValue('902');
    await expect(answer).toBeDisabled();
    await page.waitForTimeout(100);
    expect(downloads).toBe(1);
    release();
    await expect(answer).toBeEnabled();
    expect(downloads).toBe(fail ? 2 : 1);
    if (fail) await expect(page.getByText('Some upcoming originals could not be preloaded.', { exact: false })).toHaveCount(0);
    else await expect(page.getByAltText('B candidate photo 902')).toHaveAttribute('src', /^blob:/);
  });
}

for (const knownLength of [true, false]) {
  test(`oversized ${knownLength ? 'known-length' : 'streaming'} preload stays bounded and retries when selected`, async ({ page, request }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    const keeper = await (await request.get('/photos/api/photos/200')).json();
    const candidate = await (await request.get('/photos/api/photos/201')).json();
    const pairs = [901, 902].map(id => ({
      photo_id: id, keeper_id: 200, evaluation_id: id, keeper,
      candidate: { ...candidate, id, original_url: `${candidate.original_url}?oversized=${id}` },
    }));
    await page.route('**/photos/api/duplicate-preview?*', route => route.fulfill({
      json: { items: pairs, next_cursor: null, summary: [], keep_both_junk: 0 },
    }));
    await page.route('**/photos/api/duplicate-preview/*/feedback', route => route.fulfill({ json: { id: 900, decision: 'correct' } }));
    await page.addInitScript(known => {
      const originalFetch = window.fetch;
      window.preloadCheck = { reads: 0, cancelled: false };
      window.fetch = (...args) => {
        if (!String(args[0]).endsWith('?oversized=902')) return originalFetch(...args);
        const body = new ReadableStream({
          pull(controller) { controller.enqueue(new Uint8Array(1024 * 1024)); },
          cancel() { window.preloadCheck.cancelled = true; },
        });
        const getReader = body.getReader.bind(body);
        body.getReader = () => {
          const reader = getReader();
          const read = reader.read.bind(reader);
          reader.read = () => { window.preloadCheck.reads++; return read(); };
          return reader;
        };
        return Promise.resolve(new Response(body, {
          headers: known ? { 'Content-Length': String(13 * 1024 * 1024) } : {},
        }));
      };
    }, knownLength);
    await page.route('**/photos/media/original/**', route => route.fulfill({
      contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="160" height="160"/>',
    }));
    await page.goto('/photos/#duplicate-preview');
    const answer = page.getByRole('button', { name: 'Exact copy', exact: true });
    await expect(answer).toBeEnabled();
    await expect(page.getByText('Some upcoming originals could not be preloaded.', { exact: false })).toBeVisible();
    expect(await page.evaluate(() => window.preloadCheck)).toEqual({ reads: knownLength ? 0 : 13, cancelled: true });
    await answer.click();
    const pairSelect = page.getByRole('combobox', { name: 'Duplicate pair' });
    await expect(pairSelect).toHaveValue('902');
    await expect(pairSelect.locator('option[value="901"]')).toHaveCount(0);
    await expect(page.getByAltText('B candidate photo 902')).toHaveAttribute('src', pairs[1].candidate.original_url);
    await expect(answer).toBeEnabled();
    await expect(answer).toBeInViewport({ ratio: 1 });
    await answer.click();
    await expect(page.getByText('No comparisons need your review right now.', { exact: false })).toBeVisible();
  });
}

test('Prefer B keeps B, junks A and retires the pair from conflict and label queues', async ({ page, request }) => {
  const keeper = await (await request.get('/photos/api/photos/200')).json();
  const candidate = await (await request.get('/photos/api/photos/201')).json();
  let remaining = [601, 602].map(id => ({
    photo_id: id, keeper_id: 600, evaluation_id: id,
    pair_feedback: { id: id + 1000, label: 'keep_both', decision: 'false_positive', reviewed_at: '2026-11-20' },
    keeper: { ...keeper, id: 600, decision: null },
    candidate: { ...candidate, id, decision: 'junk', original_url: `${candidate.original_url}?prefer=${id}` },
    keep_both_conflict: true, rejected: true,
  }));
  const bodies = [];
  await page.route('**/photos/api/duplicate-preview?*', route => route.fulfill({
    json: { items: remaining, summary: [], keep_both_junk: remaining.length, next_cursor: null } }));
  await page.route('**/photos/api/duplicate-preview/feedback/*/decision', route => {
    bodies.push(route.request().postDataJSON());
    remaining = remaining.slice(1);
    return route.fulfill({ json: { status: 'preferred' } });
  });
  await page.goto('/photos/#duplicate-preview?view=conflicts');
  const pairSelect = page.getByRole('combobox', { name: 'Duplicate pair' });
  await expect(pairSelect).toHaveValue('601');
  await page.getByRole('button', { name: 'Prefer B; junk A', exact: true }).click();
  await expect(page.getByRole('status')).toContainText('Kept B #601 and marked A #600 as junk');
  await expect(pairSelect.locator('option[value="601"]')).toHaveCount(0);
  await expect(pairSelect).toHaveValue('602');
  expect(bodies).toEqual([{ decision: 'prefer_candidate', resolve_conflict: true }]);

  // After a fresh Keep both label, the follow-up notice offers Prefer B for the reviewed pair.
  const pair = { ...remaining[0], photo_id: 701, evaluation_id: 701, pair_feedback: null, keep_both_conflict: false,
    candidate: { ...remaining[0].candidate, id: 701, decision: null } };
  remaining = [pair];
  await page.route('**/photos/api/duplicate-preview/*/feedback', route => {
    remaining = [];
    return route.fulfill({ json: { id: 1701, decision: 'false_positive' } });
  });
  await page.goto('about:blank');
  await page.goto('/photos/#duplicate-preview');
  await page.getByRole('button', { name: 'Keep both; meaningful difference', exact: true }).click();
  await page.getByRole('button', { name: 'Prefer B; junk A #600', exact: true }).click();
  await expect(page.getByRole('status')).toContainText('Kept B #701 and marked A #600 as junk');
  expect(bodies.at(-1)).toEqual({ decision: 'prefer_candidate' });
  await expect(page.getByRole('button', { name: 'Prefer B; junk A #600', exact: true })).toHaveCount(0);
  await expect(pairSelect.locator('option[value="701"]')).toHaveCount(0);
});

test('failed stale conflict action stays visible and does not count as a resolution', async ({ page, request }) => {
  expect((await request.post('/photos/api/decisions', { data: { photo_ids: [206], decision: 'junk' } })).ok()).toBe(true);
  try {
    await page.goto('/photos/#duplicate-preview');
    await page.getByRole('combobox', { name: 'Duplicate pair' }).selectOption('206');
    await page.getByRole('button', { name: 'Keep both; meaningful difference', exact: true }).click();
    await page.getByRole('combobox', { name: 'Pair review filter' }).selectOption('conflicts');
    await page.route('**/photos/api/duplicate-preview/feedback/*/decision', route => route.fulfill({
      status: 409, json: { detail: 'This conflict has changed. Refresh before deciding.' },
    }));
    await page.getByRole('button', { name: 'Leave B as junk', exact: true }).click();
    await expect(page.getByRole('alert')).toContainText('Refresh before deciding');
    await expect(page.getByText('0 of 1 decisions in this short session.', { exact: true })).toBeVisible();
    expect((await (await request.get('/photos/api/photos/206')).json()).decision).toBe('junk');
  } finally {
    // Shared browser fixture: later library tests count active photos.
    expect((await request.post('/photos/api/decisions', { data: { photo_ids: [206], decision: 'cleared' } })).ok()).toBe(true);
  }
});

test('duplicate label does not junk B; explicit junk action links both human decisions', async ({ page, request }) => {
  await page.goto('/photos/#duplicate-preview');
  const pairSelect = page.getByRole('combobox', { name: 'Duplicate pair' });
  const photoId = await pairSelect.inputValue();
  try {
    await page.getByRole('button', { name: 'Near-duplicate; B is redundant' }).click();
    await expect(page.getByRole('status')).toContainText('No junk decision changed');
    expect((await (await request.get(`/photos/api/photos/${photoId}`)).json()).decision).not.toBe('junk');
    await page.getByRole('button', { name: `Mark B #${photoId} as junk` }).click();
    await expect(page.getByRole('status')).toContainText(`Marked B #${photoId} as junk`);
    expect((await (await request.get(`/photos/api/photos/${photoId}`)).json()).decision).toBe('junk');
  } finally {
    expect((await request.post('/photos/api/decisions', {
      data: { photo_ids: [Number(photoId)], decision: 'cleared' },
    })).ok()).toBe(true);
  }
});
test('an open review tab asks to reload after a new build is deployed', async ({ page }) => {
  await page.goto('/photos/#triage');
  await page.getByRole('link', { name: 'Review duplicates' }).click();
  await expect(page.locator('img[alt^="B candidate photo"]').first()).toBeVisible();
  await expect(page.getByText('PhotoHost was updated')).toHaveCount(0);
  await page.route('**/photos/api/duplicate-preview?*', async route => {
    const response = await route.fetch();
    await route.fulfill({ response, headers: { ...response.headers(), 'x-photohost-build': 'newer-build' } });
  });
  await page.getByRole('combobox', { name: 'Pair review filter' }).selectOption('reviewed');
  const banner = page.getByRole('status').filter({ hasText: 'PhotoHost was updated' });
  await expect(banner).toBeVisible();
  await expect(banner.getByRole('button', { name: 'Reload' })).toBeVisible();
});
