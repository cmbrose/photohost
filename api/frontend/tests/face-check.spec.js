import { test, expect } from '@playwright/test';
import { mockPeople } from './people-fixture.js';
import { textContrast } from './contrast.js';

const people = [{ person_id: 1, name: 'Alex', photo_count: 3 }, { person_id: 2, name: 'Blair', photo_count: 1 }];
const contextPhoto = `/photos/media/thumb/${'1'.padStart(64, '0')}/256`; // 256 x 200 thumbnail from browser_server
const face = id => ({ face_id: id, photo_id: 1, person_id: 1, name: 'Alex', taken_at_local: '2024-01-01T12:00:00', thumbnail_url: contextPhoto });

async function mockStudy(page, { status = { enabled: true, eligible: 2, show_banner: true }, batches = [[face(9), face(10)], []], answer } = {}) {
  const events = [];
  const answers = [];
  await mockPeople(page, () => people);
  await page.route('**/photos/media/face/*', route => route.fulfill({
    contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="160" height="160"><circle cx="80" cy="80" r="60" fill="#867"/></svg>',
  }));
  await page.route('**/photos/api/face-check', route => route.fulfill({ json: status }));
  await page.route('**/photos/api/face-check/queue', route => {
    expect(route.request().postDataJSON()).toEqual({ limit: 10 });
    const items = batches.length > 1 ? batches.shift() : batches[0];
    return route.fulfill({ json: { enabled: status.enabled, items, eligible: items.length } });
  });
  await page.route('**/photos/api/face-check/events', route => {
    events.push(route.request().postDataJSON());
    return route.fulfill({ status: 204 });
  });
  await page.route('**/photos/api/face-check/*/answer', route => {
    const body = route.request().postDataJSON();
    answers.push([Number(route.request().url().split('/').at(-2)), body]);
    return answer ? answer(route, body) : route.fulfill({ json: { response: body.response } });
  });
  return { events, answers };
}

test('People banner records exposure and dismissal separately', async ({ page }) => {
  const { events } = await mockStudy(page);
  await page.goto('/photos/#people');
  const banner = page.getByRole('region', { name: 'Face check invitation' });
  await expect(banner).toBeVisible();
  await expect.poll(() => events).toEqual([{ event: 'exposed', surface: 'banner' }]);
  await banner.getByRole('button', { name: 'Dismiss face check invitation' }).click();
  await expect(banner).toHaveCount(0);
  await expect.poll(() => events.at(-1)).toEqual({ event: 'dismissed', surface: 'banner' });
});

test('starting a face check records each answer, exposure, skip and completion', async ({ page }) => {
  const { events, answers } = await mockStudy(page);
  await page.goto('/photos/#people');
  await page.getByRole('region', { name: 'Face check invitation' }).getByRole('button', { name: 'Check faces' }).click();
  await expect(page).toHaveURL(/#face-check$/);
  await expect(page.getByRole('heading', { name: 'Is this Alex?' })).toBeVisible();
  await expect.poll(() => events.slice(1)).toEqual([
    { event: 'started', surface: 'banner' }, { event: 'exposed', surface: 'page', face_id: 9 }]);
  await expect(page.getByRole('combobox', { name: 'Who is this?' })).toBeVisible();
  await expect(page.getByRole('button', { name: 'No, someone else…' })).toHaveCount(0);
  const save = page.getByRole('button', { name: 'Save', exact: true });
  await expect(save).toBeDisabled();
  await expect(page.getByRole('combobox', { name: 'Who is this?' }).locator('option')).toHaveText(["No, it's…", 'Blair']);
  await page.getByRole('combobox', { name: 'Who is this?' }).selectOption('2');
  await save.click();
  await expect(page.getByText('Saved the correct person.')).toBeVisible();
  await expect.poll(() => events.at(-1)).toEqual({ event: 'exposed', surface: 'page', face_id: 10 });
  await expect(page.getByRole('combobox', { name: 'Who is this?' })).toHaveValue('');
  await expect(save).toBeDisabled();
  await page.getByRole('button', { name: 'Skip' }).click();
  await expect(page.getByText('No unchecked automatic matches remain. Thank you.')).toBeVisible();
  expect(answers).toEqual([[9, { response: 'no_other', prior_person_id: 1, person_id: 2 }]]);
  expect(events.slice(-2)).toEqual([
    { event: 'skipped', surface: 'page', face_id: 10 }, { event: 'completed', surface: 'page' }]);
  await page.getByRole('button', { name: 'Return to People' }).click();
  await expect(page.getByRole('heading', { name: 'People', exact: true })).toBeVisible();
});

test('a completed batch stops until another batch is explicitly requested', async ({ page }) => {
  await mockStudy(page, { batches: [[face(9)], [face(10)]] });
  let queues = 0;
  await page.route('**/photos/api/face-check/queue', route => {
    queues++;
    return route.fulfill({ json: { enabled: true, items: [face(queues + 8)], eligible: 100 } });
  });
  await page.goto('/photos/#face-check');
  await page.getByRole('button', { name: 'Yes, Alex' }).click();
  await expect(page.getByRole('heading', { name: 'That is enough for now. Thank you.' })).toBeVisible();
  expect(queues).toBe(1);
  await expect(page.getByRole('button', { name: 'Yes, Alex' })).toHaveCount(0);
  await page.getByRole('button', { name: 'Check another 10' }).click();
  await expect(page.getByRole('heading', { name: 'Is this Alex?' })).toBeVisible();
  expect(queues).toBe(2);
});

test.describe('voluntary continuation', () => {
  test.use({ viewport: { width: 390, height: 740 }, hasTouch: true, isMobile: true });

  for (const mode of ['face-check', 'face-proposals']) {
    test(`${mode} shows prepared faces only after the current batch finishes`, async ({ page }) => {
      const { events } = await mockStudy(page);
      const proposals = mode === 'face-proposals', seen = [], saved = [], queues = [];
      await page.route(`**/photos/api/${mode}/queue`, route => {
        const body = route.request().postDataJSON();
        queues.push(body);
        const items = (body.in_hand ? [12] : [10, 11]).map(id => ({ ...face(id), proposal_key: String(id).padStart(64, '0') }));
        return route.fulfill({ json: { enabled: true, eligible: body.in_hand ? 1 : 3, items } });
      });
      if (proposals) await page.route('**/photos/api/face-proposals/*/exposed', route => {
        seen.push(Number(route.request().url().split('/').at(-2)));
        return route.fulfill({ status: 204 });
      });
      await page.route(`**/photos/api/${mode}/*/answer`, route => {
        saved.push(Number(route.request().url().split('/').at(-2)));
        return route.fulfill({ json: {} });
      });
      const exposures = () => proposals ? seen : events.filter(e => e.event === 'exposed').map(e => e.face_id);
      await page.goto(`/photos/#${mode}`);
      await page.getByRole('checkbox', { name: 'Keep going' }).check();
      await expect.poll(() => queues).toEqual([{ limit: 10 }, { limit: 10, in_hand: [10, 11] }]);
      for (const [i, id] of [10, 11, 12].entries()) {
        await expect.poll(exposures).toEqual([10, 11, 12].slice(0, i + 1));
        await expect(page.getByAltText('Face to check')).toHaveAttribute('src', `/photos/media/face/${id}`);
        await page.getByRole('button', { name: "Can't tell" }).tap();
      }
      await expect(page.getByRole('heading', { name: /That is enough/ })).toBeVisible();
      expect(saved).toEqual([10, 11, 12]);
      expect(events.filter(e => e.event === 'completed')).toHaveLength(proposals ? 0 : 2);
      expect(queues).toHaveLength(2);
    });
  }

  test('a prepared batch is not exposed or completed when the reviewer finishes early', async ({ page }) => {
    const { answers, events } = await mockStudy(page);
    const queues = [];
    await page.route('**/photos/api/face-check/queue', route => {
      const body = route.request().postDataJSON();
      queues.push(body);
      return route.fulfill({ json: { enabled: true, eligible: body.in_hand ? 1 : 3,
        items: (body.in_hand ? [12] : [10, 11]).map(face) } });
    });
    await page.goto('/photos/#face-check');
    const keepGoing = page.getByRole('checkbox', { name: 'Keep going' });
    await keepGoing.check();
    await expect.poll(() => queues).toEqual([{ limit: 10 }, { limit: 10, in_hand: [10, 11] }]);
    await keepGoing.uncheck();
    await page.getByRole('button', { name: 'Yes, Alex' }).tap();
    await expect.poll(() => events.filter(e => e.event === 'exposed').map(e => e.face_id)).toEqual([10, 11]);
    await page.getByRole('button', { name: 'Finish', exact: true }).tap();
    await expect(page).toHaveURL(/#contribute$/);
    expect(answers.map(([id]) => id)).toEqual([10]);
    expect(events.map(e => e.event)).toEqual(['exposed', 'exposed']);
    expect(queues).toHaveLength(2);
  });

  for (const status of [412, 503]) {
    test(`a lookahead ${status} never retries an uncertain write or the last answer`, async ({ page }) => {
      const { answers, events } = await mockStudy(page);
      const queues = [];
      await page.route('**/photos/api/face-check/queue', route => {
        const body = route.request().postDataJSON();
        queues.push(body);
        if (body.in_hand) return route.fulfill({ status, json: { detail: 'Could not prepare more faces.' } });
        return route.fulfill({ json: { enabled: true, eligible: queues.length === 1 ? 2 : 1,
          items: [face(queues.length === 1 ? 10 : 11)] } });
      });
      await page.goto('/photos/#face-check');
      await page.getByRole('checkbox', { name: 'Keep going' }).check();
      await expect.poll(() => queues.length).toBe(2);
      await page.getByRole('button', { name: 'Yes, Alex' }).tap();
      if (status === 503) {
        await expect(page.getByRole('alert')).toHaveText('Could not prepare more faces.');
        expect(queues).toHaveLength(2);
        await page.getByRole('button', { name: 'Retry loading faces' }).tap();
      }
      await expect(page.getByAltText('Face to check')).toHaveAttribute('src', '/photos/media/face/11');
      await page.getByRole('button', { name: 'Skip', exact: true }).tap();
      await expect(page.getByRole('heading', { name: /That is enough/ })).toBeVisible();
      expect(queues).toEqual([{ limit: 10 }, { limit: 10, in_hand: [10] }, { limit: 10 }]);
      expect(answers.map(([id]) => id)).toEqual([10]);
      expect(events.filter(e => e.event === 'completed')).toHaveLength(2);
    });
  }
});

test('batch readiness waits for both images and people, once per explicit batch, not per answer', async ({ page }) => {
  const { events } = await mockStudy(page);
  await page.addInitScript(() => {
    window.cropLoads = 0;
    document.addEventListener('load', event => {
      if (event.target.alt === 'Face to check') window.cropLoads++;
    }, true);
  });
  const beacons = [];
  page.on('request', request => {
    const url = new URL(request.url());
    if (url.pathname === '/photos/api/client-timing' && url.searchParams.get('m') !== 'ttfb') beacons.push(Object.fromEntries(url.searchParams));
  });
  let releaseCrop, releasePhoto, releasePeople, releaseQueue;
  const cropGate = new Promise(resolve => { releaseCrop = resolve; });
  const photoGate = new Promise(resolve => { releasePhoto = resolve; });
  const peopleGate = new Promise(resolve => { releasePeople = resolve; });
  const queueGate = new Promise(resolve => { releaseQueue = resolve; });
  let cropAttempts = 0;
  await page.route('**/photos/media/face/*', async route => {
    if (++cropAttempts === 1) return route.fulfill({ status: 502 });
    await cropGate;
    await route.fulfill({ contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="160" height="160"/>' });
  });
  await page.route('**/photos/media/thumb/**', async route => { await photoGate; await route.continue(); });
  await page.route('**/photos/api/people?named_only=true', async route => {
    await peopleGate;
    await route.fulfill({ json: { items: people } });
  });
  let queues = 0;
  await page.route('**/photos/api/face-check/queue', async route => {
    queues++;
    await queueGate;
    return route.fulfill({ json: { enabled: true, items: [face(queues * 10), face(queues * 10 + 1)], eligible: 100 } });
  });
  await page.goto('/photos/#face-check', { waitUntil: 'domcontentloaded' });
  await expect(page.getByText('Loading faces…', { exact: true })).toBeVisible();
  await page.waitForTimeout(200);
  releaseQueue();
  await expect(page.getByRole('heading', { name: 'Is this Alex?' })).toBeVisible();
  await expect.poll(() => cropAttempts).toBe(2);
  expect(events).toEqual([]);
  expect(await page.evaluate(() => window.cropLoads)).toBe(0);
  expect(beacons).toEqual([]);
  releaseCrop();
  await expect(page.getByAltText('Face to check')).toHaveJSProperty('naturalWidth', 160);
  expect(beacons).toEqual([]);
  releasePhoto();
  await expect(page.getByAltText('Context containing the face')).toHaveJSProperty('naturalWidth', 256);
  await page.waitForTimeout(100);
  expect(beacons).toEqual([]);
  releasePeople();
  await expect.poll(() => beacons.length).toBe(1);
  expect(events).toEqual([{ event: 'exposed', surface: 'page', face_id: 10 }]);
  expect(await page.evaluate(() => window.cropLoads)).toBe(1);
  await page.getByRole('button', { name: 'Yes, Alex' }).click();
  await expect(page.getByRole('status').filter({ hasText: 'left ·' })).toContainText('1 of 2 left');
  await page.getByRole('button', { name: 'Skip', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Check another 10' })).toBeVisible();
  expect(beacons).toHaveLength(1);
  await page.getByRole('button', { name: 'Check another 10' }).click();
  await expect.poll(() => beacons.length).toBe(2);
  expect(beacons.map(({ m, page, f }) => ({ m, page, f }))).toEqual([
    { m: 'batch', page: 'face-check', f: '0' }, { m: 'next-batch', page: 'face-check', f: '0' },
  ]);
  for (const beacon of beacons) {
    expect(Object.keys(beacon).sort()).toEqual(['f', 'm', 'page', 'v']);
    expect(beacon.v).toMatch(/^\d{1,6}$/);
  }
  expect(Number(beacons[0].v)).toBeGreaterThanOrEqual(300);
  expect(queues).toBe(2);
});

test('skipping during backoff cannot reload or expose the previous face', async ({ page }) => {
  const { events } = await mockStudy(page);
  await page.clock.install();
  let attempts = 0;
  await page.route(/\/photos\/media\/face\/9(?:\?|$)/, route => {
    attempts++;
    return route.fulfill({ status: 502 });
  });
  await page.goto('/photos/#face-check');
  await expect.poll(() => attempts).toBe(1);
  await page.getByRole('button', { name: 'Skip', exact: true }).click();
  await expect.poll(() => events.filter(e => e.event === 'exposed')).toEqual([{ event: 'exposed', surface: 'page', face_id: 10 }]);
  await page.clock.fastForward(10000);
  await expect(page.getByAltText('Face to check')).toHaveAttribute('src', '/photos/media/face/10');
  expect(attempts).toBe(1);
});

for (const state of ['empty', 'paused', 'queue-error', 'broken-image', 'hidden', 'hidden-at-start', 'abandoned']) {
  test(`batch readiness excludes ${state} loads`, async ({ page }) => {
    await mockStudy(page, {
      status: { enabled: state !== 'paused', eligible: 2, show_banner: false },
      batches: state === 'empty' ? [[]] : [[face(9)]],
    });
    const samples = [];
    page.on('request', request => {
      const url = new URL(request.url());
      if (url.pathname === '/photos/api/client-timing' && url.searchParams.get('page') === 'face-check' && url.searchParams.get('m') !== 'ttfb') samples.push(url.search);
    });
    let releaseCrop;
    const cropGate = new Promise(resolve => { releaseCrop = resolve; });
    await page.route('**/photos/media/face/*', async route => {
      await cropGate;
      if (state === 'broken-image') return route.fulfill({ contentType: 'image/webp', body: 'invalid' });
      return route.fulfill({ contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="160" height="160"/>' });
    });
    if (state === 'queue-error') await page.route('**/photos/api/face-check/queue', route => route.fulfill({ status: 503, json: { detail: 'Queue unavailable' } }));
    if (state === 'hidden-at-start') await page.addInitScript(() => {
      Object.defineProperty(document, 'hidden', { configurable: true, get: () => true });
    });
    await page.goto('/photos/#face-check', { waitUntil: 'domcontentloaded' });
    if (['broken-image', 'hidden', 'hidden-at-start', 'abandoned'].includes(state)) {
      await expect(page.getByRole('heading', { name: 'Is this Alex?' })).toBeVisible();
    } else {
      await expect(page.getByText(state === 'empty' ? 'No unchecked automatic matches remain. Thank you.'
        : state === 'paused' ? 'Face check is paused. Existing answers are kept.' : 'Queue unavailable', { exact: true })).toBeVisible();
    }
    if (state === 'hidden') await page.evaluate(() => {
      Object.defineProperty(document, 'hidden', { configurable: true, get: () => true });
      document.dispatchEvent(new Event('visibilitychange'));
      Object.defineProperty(document, 'hidden', { configurable: true, get: () => false });
    });
    if (state === 'hidden-at-start') await page.evaluate(() => {
      Object.defineProperty(document, 'hidden', { configurable: true, get: () => false });
    });
    if (state === 'abandoned') await page.getByRole('navigation', { name: 'Main navigation' }).getByRole('button', { name: 'People' }).click();
    releaseCrop();
    await page.waitForTimeout(200);
    expect(samples).toEqual([]);
  });
}

test('a paused study hides the banner and asks nothing', async ({ page }) => {
  const { events } = await mockStudy(page, { status: { enabled: false, eligible: 0, show_banner: false }, batches: [[]] });
  await page.goto('/photos/#people');
  await expect(page.getByRole('heading', { name: 'People', exact: true })).toBeVisible();
  await expect(page.getByRole('region', { name: 'Face check invitation' })).toHaveCount(0);
  await expect(page.getByRole('link', { name: 'Check face matches' })).toHaveCount(0);
  await page.goto('/photos/#face-check');
  await expect(page.getByText('Face check is paused. Existing answers are kept.')).toBeVisible();
  await expect(page.getByRole('button', { name: /Yes/ })).toHaveCount(0);
  expect(events).toEqual([]);
});

for (const event of ['exposed', 'dismissed', 'started']) {
  test(`banner ${event} failure warns without blocking navigation or dismissal`, async ({ page }) => {
    await mockStudy(page);
    await page.route('**/photos/api/face-check/events', route => route.fulfill(
      route.request().postDataJSON().event === event
        ? { status: 503, json: { detail: 'Recording unavailable' } }
        : { status: 204 },
    ));
    await page.goto('/photos/#people');
    const banner = page.getByRole('region', { name: 'Face check invitation' });
    await expect(banner).toBeVisible();
    if (event === 'exposed') {
      await expect(page.getByRole('status').filter({ hasText: /Face check invitation.*Recording unavailable/ })).toBeVisible();
    }
    await banner.getByRole('button', { name: event === 'dismissed' ? 'Dismiss face check invitation' : 'Check faces' }).click();
    await expect(banner).toHaveCount(0);
    await expect(page.getByRole('status').filter({ hasText: /Face check invitation.*Recording unavailable/ })).toBeVisible();
    if (event !== 'dismissed') await expect(page.getByRole('heading', { name: 'Is this Alex?' })).toBeVisible();
  });
}

for (const event of ['exposed', 'completed']) {
  test(`page ${event} failure warns while answers remain usable`, async ({ page }) => {
    const { answers } = await mockStudy(page, { batches: [[face(9)], []] });
    await page.route('**/photos/api/face-check/events', route => route.fulfill(
      route.request().postDataJSON().event === event
        ? { status: 503, json: { detail: 'Recording unavailable' } }
        : { status: 204 },
    ));
    await page.goto('/photos/#face-check');
    if (event === 'exposed') {
      await expect(page.getByRole('status').filter({ hasText: 'Recording unavailable' })).toBeVisible();
    }
    await page.getByRole('button', { name: 'Yes, Alex' }).click();
    await expect(page.getByText('No unchecked automatic matches remain. Thank you.')).toBeVisible();
    await expect(page.getByRole('status').filter({ hasText: 'Recording unavailable' })).toBeVisible();
    expect(answers).toEqual([[9, { response: 'yes', prior_person_id: 1 }]]);
  });
}

async function expectReviewFits(page) {
  const crop = page.getByAltText('Face to check');
  const photo = page.getByAltText('Context containing the face');
  await expect(photo).toHaveJSProperty('naturalWidth', 256);
  await expect(photo).toHaveJSProperty('naturalHeight', 200);
  await expect(crop).toBeInViewport({ ratio: 1 });
  await expect(photo).toBeInViewport({ ratio: 1 });
  for (const name of [/^Yes, /, 'No, not anyone named', "Can't tell", 'Skip', 'Save']) {
    const button = page.getByRole('button', { name, exact: true });
    await expect(button).toBeInViewport({ ratio: 1 });
    expect((await button.boundingBox()).height).toBeGreaterThanOrEqual(44);
  }
  await expect(page.getByRole('combobox', { name: 'Who is this?' })).toBeInViewport({ ratio: 1 });
  expect(await page.locator('main').evaluate(node => node.scrollWidth <= node.clientWidth)).toBe(true);
}

async function chooseBlair(page) {
  const picker = page.getByRole('combobox', { name: 'Who is this?' });
  const save = page.getByRole('button', { name: 'Save', exact: true });
  await expect(picker).toBeInViewport({ ratio: 1 });
  await expect(save).toBeInViewport({ ratio: 1 });
  await picker.selectOption('2');
  await save.tap();
}

test.describe('phone face check', () => {
  test.use({ viewport: { width: 360, height: 740 }, hasTouch: true, isMobile: true });

  test('a long name and the correction picker fit on the next face', async ({ page }) => {
    const name = 'Alexandria Montgomery-Wellington';
    await mockStudy(page, { batches: [[face(9), { ...face(10), name }], []] });
    await page.goto('/photos/#face-check');
    await page.getByRole('button', { name: 'Yes, Alex' }).tap();
    await expect(page.getByRole('heading', { name: `Is this ${name}?` })).toBeVisible();
    await expectReviewFits(page);
    for (const text of [/unconfirmed automatic match.*Can't tell and Skip.*won't appear here again/, /1 of 2 left/, 'Confirmed Alex.', /^Taken /]) {
      expect(await page.getByText(text).evaluate(textContrast)).toBeGreaterThanOrEqual(4.5);
    }
    await chooseBlair(page);
    await expect(page.getByText('Saved the correct person.')).toBeVisible();
  });

  test("stale faces advance, and can't tell is recorded without a label", async ({ page }) => {
    let stale = true;
    const { answers } = await mockStudy(page, {
      batches: [[face(9), face(10)], []],
      answer: (route, body) => {
        if (stale) { stale = false; return route.fulfill({ status: 409, json: { detail: 'This face changed. Load the next faces.' } }); }
        return route.fulfill({ json: { response: body.response } });
      },
    });

    await page.goto('/photos/#face-check');
    await page.getByRole('button', { name: 'Yes, Alex' }).tap();
    await expect(page.getByRole('alert')).toHaveText('This face changed. Load the next faces.');
    await page.getByRole('button', { name: "Can't tell" }).tap();
    await expect(page.getByText('No unchecked automatic matches remain. Thank you.')).toBeVisible();
    expect(answers).toEqual([[9, { response: 'yes', prior_person_id: 1 }], [10, { response: 'unsure', prior_person_id: 1 }]]);
    expect(await page.locator('main').evaluate(node => node.scrollWidth <= node.clientWidth + 1)).toBe(true);
  });
});

test.describe('private priority uses the existing phone review', () => {
  test.use({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true });

  test('a failed correction keeps the visible selection for retry', async ({ page }) => {
    let fail = true;
    const { answers } = await mockStudy(page, {
      batches: [[face(9), face(10)], []],
      answer: (route, body) => {
        if (fail) { fail = false; return route.fulfill({ status: 503, json: { detail: 'Saving unavailable' } }); }
        return route.fulfill({ json: { response: body.response } });
      },
    });
    await page.goto('/photos/#face-check');
    await expectReviewFits(page);
    await chooseBlair(page);
    await expect(page.getByRole('alert')).toHaveText('Saving unavailable');
    await expect(page.getByRole('combobox', { name: 'Who is this?' })).toHaveValue('2');
    await page.getByRole('button', { name: 'Save', exact: true }).tap();
    await expect(page.getByRole('alert')).toHaveCount(0);
    await expect(page.getByRole('combobox', { name: 'Who is this?' })).toHaveValue('');
    await expect(page.getByRole('button', { name: 'Save', exact: true })).toBeDisabled();
    expect(answers).toEqual([
      [9, { response: 'no_other', prior_person_id: 1, person_id: 2 }],
      [9, { response: 'no_other', prior_person_id: 1, person_id: 2 }],
    ]);
  });

  test('progress uses singular only for one saved label', async ({ page }) => {
    await mockStudy(page, { batches: [[face(9), face(10), face(11)], []] });
    await page.goto('/photos/#face-check');
    const progress = page.getByRole('status').filter({ hasText: 'left ·' });
    const yes = page.getByRole('button', { name: 'Yes, Alex' });
    await expect(progress).toHaveText('3 of 3 left · 0 labels saved');
    await yes.tap();
    await expect(progress).toHaveText('2 of 3 left · 1 label saved');
    await yes.tap();
    await expect(progress).toHaveText('1 of 3 left · 2 labels saved');
  });

  test('keyboard correction returns focus to the next question, then to the batch result', async ({ page }) => {
    const { answers } = await mockStudy(page, { batches: [[face(9), { ...face(10), name: 'Casey' }], []] });
    await page.goto('/photos/#face-check');
    const next = page.getByRole('heading', { name: 'Is this Casey?' });
    const picker = page.getByRole('combobox', { name: 'Who is this?' });
    await picker.focus();
    await expect(picker).toBeFocused();
    await page.keyboard.press('ArrowDown');
    await expect(picker).toHaveValue('2');
    await page.keyboard.press('Tab');
    await expect(page.getByRole('button', { name: 'Save', exact: true })).toBeFocused();
    await page.keyboard.press('Enter');
    await expect(next).toBeFocused();
    await page.keyboard.press('Tab');
    await expect(page.getByRole('button', { name: 'Yes, Casey' })).toBeFocused();
    await page.keyboard.press('Enter');
    await expect(page.getByRole('heading', { name: 'That is enough for now. Thank you.' })).toBeFocused();
    await page.keyboard.press('Tab');
    await expect(page.getByRole('button', { name: 'Choose another task' })).toBeFocused();
    expect(answers).toEqual([[9, { response: 'no_other', prior_person_id: 1, person_id: 2 }],
      [10, { response: 'yes', prior_person_id: 1 }]]);
  });

  for (const decision of ['yes', 'no_other', 'no_unknown', 'unsure', 'skipped']) {
    test(`all answers are reachable and ${decision} advances without a source explanation`, async ({ page }) => {
      const { answers, events } = await mockStudy(page, { batches: [[face(99)], []] });
      await page.goto('/photos/#face-check');
      await expect(page.getByRole('heading', { name: 'Is this Alex?' })).toBeVisible();
      await expectReviewFits(page);
      expect(await page.locator('main').innerText()).not.toMatch(/OneDrive|album|priority|mismatch/i);
      const buttons = {
        yes: 'Yes, Alex', no_unknown: 'No, not anyone named',
        unsure: "Can't tell", skipped: 'Skip',
      };
      if (decision === 'no_other') {
        await chooseBlair(page);
      } else {
        await page.getByRole('button', { name: buttons[decision], exact: true }).tap();
      }
      await expect(page.getByText('No unchecked automatic matches remain. Thank you.')).toBeVisible();
      if (decision === 'skipped') {
        expect(answers).toEqual([]);
        expect(events).toContainEqual({ event: 'skipped', surface: 'page', face_id: 99 });
      } else {
        expect(answers).toEqual([[99, { response: decision, prior_person_id: 1, ...(decision === 'no_other' ? { person_id: 2 } : {}) }]]);
      }
      expect(events.at(-1)).toEqual({ event: 'completed', surface: 'page' });
      await page.reload();
      await expect(page.getByText('No unchecked automatic matches remain. Thank you.')).toBeVisible();
      await expect(page.getByRole('heading', { name: 'Is this Alex?' })).toHaveCount(0);
    });
  }
});
