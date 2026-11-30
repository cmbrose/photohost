import { test, expect } from '@playwright/test';
import { textContrast } from './contrast.js';
import { mockPeople } from './people-fixture.js';

const PEOPLE = [
  { person_id: 7, name: 'Alex', photo_count: 30, hidden: 0 },
  { person_id: 8, name: 'Sam', photo_count: 5, hidden: 0 },
  { person_id: 9, name: 'Nobody yet', photo_count: 0, hidden: 0 },
  { person_id: 10, name: null, photo_count: 3, hidden: 0 },
  { person_id: 11, name: 'Jo', photo_count: 4, hidden: 0 },
];
const PICTURE = '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="300"><rect width="400" height="300" fill="#7a9a6c"/></svg>';

function photo(id, sortAt, place = {}) {
  const sha = String(id).padStart(64, '0');
  return {
    id, sha256: sha, ext: 'jpg', width: 400, height: 300, sort_at: sortAt, original_state: 'present',
    city: null, region: null, country: null, ...place,
    thumbnail_url: `/photos/media/thumb/${sha}/256`, preview_url: `/photos/media/thumb/${sha}/1600`,
  };
}

const group = (key, label, items, extra = {}) => ({ key, label, total: items.length, shown: items.length, items, ...extra });
const YEARS = [
  group('2019', '2019', [photo(1, '2019-05-01T10:00:00', { city: 'Lyon', country: 'France' }), photo(2, '2019-06-01T10:00:00'), photo(3, '2019-08-01T10:00:00')]),
  group('2021', '2021', [photo(4, '2021-01-09T10:00:00'), photo(5, '2021-12-24T10:00:00', { city: 'Paris', region: 'Île-de-France', country: 'France' })]),
];

function answer(query) {
  const mode = query.get('mode');
  const base = { mode, note: 'How these were chosen.', truncated: false, limit: 60 };
  const result = (title, groups, extra = {}) => ({
    ...base, title, group_by: 'year', groups, total_matches: groups.reduce((sum, g) => sum + g.total, 0),
    shown: groups.reduce((sum, g) => sum + g.shown, 0), ...extra,
  });
  if (mode === 'person_years') return result(`${query.get('person_id') === '8' ? 'Sam' : 'Alex'} through the years`, YEARS);
  if (mode === 'on_this_day') {
    return result('On this day: June 4', [group('2018', '2018 · 8 years ago', [photo(11, '2018-06-04T09:00:00')], { years_ago: 8 })],
      { date: query.get('date'), window_days: Number(query.get('window_days')) });
  }
  if (mode === 'year_recap') {
    const year = Number(query.get('year'));
    return result(`${year} in review`, year === 2024 ? [] : [group(`${year}-07`, 'July', [photo(21, `${year}-07-04T09:00:00`)])], { group_by: 'month', year });
  }
  return result(query.getAll('person_ids').length > 1 ? 'Alex and Sam' : 'Alex', YEARS);
}

function suggestions() {
  const people = PEOPLE.filter(person => person.name && person.photo_count > 0);
  const choices = {
    person_years: people.slice(0, 3).map(person => ({ person_id: person.person_id })),
    on_this_day: [0, 3, 7].map(window_days => ({ window_days })),
    year_recap: [2025, 2023].map(year => ({ year })),
    family: people.length >= 3 ? [[7, 8], [7, 11], [8, 11]].map(person_ids => ({ person_ids, match: 'any' })) : [],
  };
  return { sections: Object.entries(choices).map(([mode, presets]) => ({ mode, cards: presets.map(params => {
    const query = new URLSearchParams({ mode, date: '2026-06-04' });
    for (const [key, value] of Object.entries(params)) {
      for (const item of Array.isArray(value) ? value : [value]) query.append(key, item);
    }
    const result = answer(query);
    return { params: { mode, ...params }, title: mode === 'on_this_day' ? `${params.window_days} days around today` : result.title,
      total_matches: result.total_matches, previews: result.groups.flatMap(g => g.items).slice(0, 4) };
  }) })) };
}

async function open(page, { fail = null, landing = false } = {}) {
  const requests = [];
  await page.route('**/photos/media/thumb/**', route => route.fulfill({ contentType: 'image/svg+xml', body: PICTURE }));
  await mockPeople(page, () => PEOPLE);
  await page.route(/\/photos\/api\/memories\/options\?/, route => route.fulfill({ json: {
    years: [{ year: 2025, count: 40 }, { year: 2024, count: 12 }, { year: 2023, count: 10 }], default_year: 2025, default_limit: 60, max_limit: 200, max_people: 8, max_window_days: 7,
  } }));
  await page.route(/\/photos\/api\/memories\/suggestions\?/, route => route.fulfill({ json: suggestions() }));
  await page.route(/\/photos\/api\/memories\?/, route => {
    const query = new URL(route.request().url()).searchParams;
    requests.push(query);
    if (fail?.()) return route.fulfill({ status: 500, json: { detail: 'Could not choose photos.' } });
    return route.fulfill({ json: answer(query) });
  });
  await page.goto('/photos/#memories');
  if (!landing) await page.getByRole('button', { name: `Create your own: ${PEOPLE.length ? 'Person over time' : 'This day'}`, exact: true }).click();
  return requests;
}

const mode = (page, name) => page.getByRole('group', { name: 'Kind of memory' }).getByRole('button', { name });
const overflows = page => page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);

// Waits until a photo change has finished: one picture left and nothing animating.
async function settled(container) {
  await expect(container.locator('img')).toHaveCount(1);
  await expect.poll(() => container.evaluate(node => node.getAnimations({ subtree: true }).length)).toBe(0);
}

// Records each CSS transition that starts on a picture inside `container`: the layer's state and
// motion, the animated property, its start and end values, and how many pictures were on screen.
async function recordMoves(container) {
  await container.evaluate(node => {
    node.moves = [];
    node.addEventListener('transitionrun', event => {
      const image = event.target;
      if (image.tagName !== 'IMG') return;
      const animation = image.getAnimations().find(item => item.transitionProperty === event.propertyName);
      const [from, to] = animation.effect.getKeyframes().map(frame => frame[event.propertyName === 'transform' ? 'transform' : 'opacity']);
      const value = text => event.propertyName === 'transform' ? Math.round(new DOMMatrixReadOnly(text).m41) : Number(text);
      node.moves.push({ state: image.dataset.state, motion: image.dataset.motion, property: event.propertyName,
        from: value(from), to: value(to), duration: animation.effect.getTiming().duration,
        images: node.querySelectorAll('img').length, src: image.getAttribute('src') });
    });
  });
  return () => container.evaluate(node => node.moves.splice(0));
}

test.describe('near New Year in the viewer\'s time zone', () => {
  test.use({ timezoneId: 'America/Chicago' });

  test('Memories asks for every selection by the viewer\'s local date', async ({ page }) => {
    // 23:30 on 31 December in Chicago is already 1 January in UTC and on a UTC server.
    await page.clock.setFixedTime(new Date('2027-01-01T05:30:00Z'));
    const dates = [];
    page.on('request', request => {
      if (request.url().includes('/photos/api/memories')) dates.push(new URL(request.url()).searchParams.get('date'));
    });
    const requests = await open(page);
    await expect(page.getByRole('heading', { name: 'Alex through the years', level: 2 })).toBeVisible();
    await mode(page, 'Year recap').click();
    await expect(page.getByRole('heading', { name: '2025 in review', level: 2 })).toBeVisible();
    expect(requests.at(-1).get('mode')).toBe('year_recap');
    expect(dates.length).toBeGreaterThanOrEqual(3);
    expect([...new Set(dates)]).toEqual(['2026-12-31']);
  });
});

test('Memories sends each mode and option to the server and shows a gallery', async ({ page }) => {
  const requests = await open(page);
  await expect(page.getByRole('heading', { name: 'Memories', exact: true })).toBeVisible();
  await expect(mode(page, 'Person over time')).toHaveAttribute('aria-pressed', 'true');
  await expect(page.getByRole('combobox', { name: /^Person/ })).toHaveValue('7');
  await expect(page.getByRole('combobox', { name: /^Person/ }).locator('option')).toHaveText(['Alex (30)', 'Sam (5)', 'Jo (4)']);
  await expect(page.getByRole('heading', { name: 'Alex through the years', level: 2 })).toBeVisible();
  expect(requests.at(-1).get('person_id')).toBe('7');
  await expect(page.getByRole('heading', { name: '2019', level: 3 })).toBeVisible();
  await expect(page.locator('.tile')).toHaveCount(5);
  await expect(page.getByRole('status').filter({ hasText: 'Showing 5 of 5 photos.' })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Open May 1, 2019 · Lyon, France in the slideshow' })).toBeVisible();

  await page.getByRole('combobox', { name: /^Person/ }).selectOption('8');
  await expect(page.getByRole('heading', { name: 'Sam through the years', level: 2 })).toBeVisible();

  await mode(page, 'This day').click();
  await expect(page.getByRole('heading', { name: 'On this day: June 4', level: 2 })).toBeVisible();
  await expect(page.getByRole('heading', { name: '2018 · 8 years ago', level: 3 })).toBeVisible();
  expect(requests.at(-1).get('mode')).toBe('on_this_day');
  expect(requests.at(-1).get('window_days')).toBe('3');
  expect(requests.at(-1).get('date')).toMatch(/^\d{4}-\d{2}-\d{2}$/);
  await page.getByLabel('Include photos from').selectOption('0');
  await expect.poll(() => requests.at(-1).get('window_days')).toBe('0');

  await mode(page, 'Year recap').click();
  await expect(page.getByRole('combobox', { name: /^Year/ }).locator('option')).toHaveText(['2025 (40)', '2024 (12)', '2023 (10)']);
  await expect(page.getByRole('heading', { name: '2025 in review', level: 2 })).toBeVisible();
  await expect(page.getByRole('heading', { name: 'July', level: 3 })).toBeVisible();
  await page.getByRole('combobox', { name: /^Year/ }).selectOption('2024');
  await expect(page.getByRole('heading', { name: 'No photos for this selection' })).toBeVisible();
  expect(requests.at(-1).get('year')).toBe('2024');

  await mode(page, 'Our family').click();
  await expect(page.getByText('Choose at least one person to see photos.')).toBeVisible();
  await expect(page.getByRole('checkbox')).toHaveCount(3);
  await page.getByRole('checkbox', { name: 'Alex' }).check();
  await expect(page.getByRole('heading', { name: 'Alex', level: 2, exact: true })).toBeVisible();
  await page.getByRole('checkbox', { name: 'Sam' }).check();
  await expect(page.getByRole('heading', { name: 'Alex and Sam', level: 2 })).toBeVisible();
  expect(requests.at(-1).getAll('person_ids')).toEqual(['7', '8']);
  expect(requests.at(-1).get('match')).toBe('any');
  await page.getByLabel('Photos to show').selectOption('all');
  await expect.poll(() => requests.at(-1).get('match')).toBe('all');
  await page.getByRole('checkbox', { name: 'Alex' }).uncheck();
  await page.getByRole('checkbox', { name: 'Sam' }).uncheck();
  await expect(page.getByText('Choose at least one person to see photos.')).toBeVisible();
});

test('Memories reports a failed selection and retries it', async ({ page }) => {
  let failing = true;
  await open(page, { fail: () => failing });
  await expect(page.getByRole('alert')).toHaveText('Could not choose photos.');
  failing = false;
  await page.getByRole('button', { name: 'Retry' }).click();
  await expect(page.getByRole('heading', { name: 'Alex through the years', level: 2 })).toBeVisible();
  await expect(page.getByRole('alert')).toHaveCount(0);
});

test('Memories explains that people must be named first', async ({ page }) => {
  PEOPLE.splice(0, PEOPLE.length);
  try {
    await open(page);
    await expect(page.getByRole('heading', { name: 'On this day: June 4', level: 2 })).toBeVisible();
    await mode(page, 'Person over time').click();
    await expect(page.getByText(/needs named people/)).toBeVisible();
    await page.getByRole('button', { name: 'Go to People' }).click();
    await expect(page.getByRole('heading', { name: 'People', exact: true })).toBeVisible();
  } finally {
    PEOPLE.push(
      { person_id: 7, name: 'Alex', photo_count: 30, hidden: 0 },
      { person_id: 8, name: 'Sam', photo_count: 5, hidden: 0 },
      { person_id: 9, name: 'Nobody yet', photo_count: 0, hidden: 0 },
      { person_id: 10, name: null, photo_count: 3, hidden: 0 },
      { person_id: 11, name: 'Jo', photo_count: 4, hidden: 0 });
  }
});

test('Memories slideshow plays, steps and closes on a phone', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await open(page);
  await expect(page.locator('.tile')).toHaveCount(5);
  expect(await overflows(page)).toBe(false);
  for (const text of await page.locator('.hint, .count, .group-heading span, .field').all()) {
    expect(await text.evaluate(textContrast), await text.textContent()).toBeGreaterThanOrEqual(4.5);
  }
  for (const name of ['Person over time', 'This day', 'Year recap', 'Our family']) {
    const box = await mode(page, name).boundingBox();
    expect(box.height).toBeGreaterThanOrEqual(44);
    expect(box.x + box.width).toBeLessThanOrEqual(390);
  }

  const trigger = page.getByRole('button', { name: 'Slideshow', exact: true });
  await trigger.click();
  const show = page.getByRole('dialog', { name: 'Slideshow: Alex through the years' });
  await expect(show).toBeVisible();
  await expect(show.getByText('1 of 5')).toBeVisible();
  await expect(show.getByRole('img', { name: /May 1, 2019 · Lyon, France/ })).toBeVisible();
  await expect(show.getByText('2019', { exact: true })).toBeVisible();
  // The Slideshow button starts playing; tiles open the same viewer paused.
  await expect(show.getByRole('button', { name: 'Pause slideshow' })).toBeVisible();
  for (const text of await show.locator('.show-title span, .show-caption span, .speed').all()) {
    expect(await text.evaluate(textContrast), await text.textContent()).toBeGreaterThanOrEqual(4.5);
  }

  // The picture and every control fit in the first screen without scrolling.
  for (const target of [show.getByRole('img'), show.getByRole('button', { name: 'Close slideshow' }), show.getByRole('button', { name: 'Photo details' }), show.getByRole('button', { name: 'Previous photo' }),
    show.getByRole('button', { name: 'Pause slideshow' }), show.getByRole('button', { name: 'Next photo' }), show.getByLabel('Seconds each')]) {
    const box = await target.boundingBox();
    expect(box.x).toBeGreaterThanOrEqual(0);
    expect(box.y).toBeGreaterThanOrEqual(0);
    expect(box.x + box.width).toBeLessThanOrEqual(390);
    expect(box.y + box.height).toBeLessThanOrEqual(844);
  }
  for (const name of ['Close slideshow', 'Photo details', 'Previous photo', 'Pause slideshow', 'Next photo']) {
    const box = await show.getByRole('button', { name }).boundingBox();
    expect(box.width).toBeGreaterThanOrEqual(44);
    expect(box.height).toBeGreaterThanOrEqual(44);
  }
  expect(await overflows(page)).toBe(false);

  await show.getByLabel('Seconds each').selectOption('3');
  await expect(show.getByText('2 of 5')).toBeVisible({ timeout: 6000 });
  await show.getByRole('button', { name: 'Pause slideshow' }).click();
  await expect(show.getByRole('button', { name: 'Play slideshow' })).toBeVisible();
  await page.waitForTimeout(3500);
  await expect(show.getByText('2 of 5')).toBeVisible();

  await show.getByRole('button', { name: 'Next photo' }).click();
  await expect(show.getByText('3 of 5')).toBeVisible();
  await show.getByRole('button', { name: 'Previous photo' }).click();
  await show.getByRole('button', { name: 'Previous photo' }).click();
  await expect(show.getByText('1 of 5')).toBeVisible();
  await show.getByRole('button', { name: 'Previous photo' }).click();
  await expect(show.getByText('5 of 5')).toBeVisible();
  await expect(show.getByText('2021', { exact: true })).toBeVisible();
  await expect(show.getByRole('img', { name: /December 24, 2021 · Paris, Île-de-France/ })).toBeVisible();
  await page.keyboard.press('ArrowRight');
  await expect(show.getByText('1 of 5')).toBeVisible();
  await page.keyboard.press('ArrowLeft');
  await expect(show.getByText('5 of 5')).toBeVisible();

  const stage = await show.locator('.stage').boundingBox();
  await page.mouse.move(stage.x + 300, stage.y + stage.height / 2);
  await page.mouse.down();
  await page.mouse.move(stage.x + 60, stage.y + stage.height / 2 + 5, { steps: 4 });
  await page.mouse.up();
  await expect(show.getByText('1 of 5')).toBeVisible();

  await page.keyboard.press(' ');
  await expect(show.getByRole('button', { name: 'Pause slideshow' })).toBeVisible();
  await page.keyboard.press(' ');
  await expect(show.getByRole('button', { name: 'Play slideshow' })).toBeVisible();

  await page.keyboard.press('Escape');
  await expect(show).toBeHidden();
  await expect(trigger).toBeFocused();
  expect(await overflows(page)).toBe(false);

  await page.getByRole('button', { name: /Open December 24, 2021 · Paris/ }).click();
  const opened = page.getByRole('dialog', { name: 'Slideshow: Alex through the years' });
  await expect(opened.getByText('5 of 5')).toBeVisible();
  await expect(opened.getByRole('button', { name: 'Play slideshow' })).toBeVisible();
  await page.getByRole('button', { name: 'Close slideshow' }).click();
  await expect(page.getByRole('dialog')).toHaveCount(0);
});

const byState = moves => moves.sort((a, b) => a.state.localeCompare(b.state));
const slide = id => photo(id, '').preview_url;

test('Memories slideshow slides photos in from the side when stepping and crossfades when playing', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await open(page);
  await page.getByRole('button', { name: /Open May 1, 2019/ }).click();
  const show = page.getByRole('dialog', { name: 'Slideshow: Alex through the years' });
  const stage = show.locator('.stage');
  await expect(show.getByRole('img', { name: /May 1, 2019/ })).toBeVisible();
  await settled(stage);
  const moves = await recordMoves(stage);

  // Next: the new photo enters from the right while the old one leaves to the left, both on screen together.
  await show.getByRole('button', { name: 'Next photo' }).click();
  await expect(show.getByRole('img', { name: /June 1, 2019/ })).toBeVisible();
  await settled(stage);
  expect(byState(await moves())).toMatchObject([
    { state: 'leaving', motion: 'next', property: 'transform', from: 0, to: -390, images: 2, src: slide(1) },
    { state: 'shown', motion: 'next', property: 'transform', from: 390, to: 0, images: 2, src: slide(2) },
  ]);

  await show.getByRole('button', { name: 'Previous photo' }).click();
  await expect(show.getByRole('img', { name: /May 1, 2019/ })).toBeVisible();
  await settled(stage);
  expect(byState(await moves())).toMatchObject([
    { state: 'leaving', motion: 'prev', property: 'transform', from: 0, to: 390, images: 2, src: slide(2) },
    { state: 'shown', motion: 'prev', property: 'transform', from: -390, to: 0, images: 2, src: slide(1) },
  ]);

  // Autoplay dissolves one photo into the next instead of sliding.
  await show.getByLabel('Seconds each').selectOption('3');
  await show.getByRole('button', { name: 'Play slideshow' }).click();
  await expect(show.getByRole('img', { name: /June 1, 2019/ })).toBeVisible({ timeout: 6000 });
  await show.getByRole('button', { name: 'Pause slideshow' }).click();
  await settled(stage);
  expect(byState(await moves())).toMatchObject([
    { state: 'leaving', motion: 'fade', property: 'opacity', from: 1, to: 0, images: 2, src: slide(1) },
    { state: 'shown', motion: 'fade', property: 'opacity', from: 0, to: 1, images: 2, src: slide(2) },
  ]);
  await expect(show.getByText('2 of 5')).toBeVisible();
});

// The app's reduced-motion rule turns every transition off, so photos change at once.
test('Memories slideshow changes photos without animation when reduced motion is requested', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.setViewportSize({ width: 390, height: 844 });
  await open(page);
  await page.getByRole('button', { name: /Open May 1, 2019/ }).click();
  const show = page.getByRole('dialog', { name: 'Slideshow: Alex through the years' });
  const stage = show.locator('.stage');
  await expect(show.getByRole('img', { name: /May 1, 2019/ })).toBeVisible();
  await settled(stage);
  const moves = await recordMoves(stage);
  await page.keyboard.press('ArrowRight');
  await expect(show.getByRole('img', { name: /June 1, 2019/ })).toBeVisible();
  await settled(stage);
  await expect(stage.locator('img')).toHaveAttribute('src', slide(2));
  expect(await moves()).toEqual([]);
});

// Slideshow previews by photo id: a tall phone shot, a portrait, a panorama and a photo smaller than the stage.
const PREVIEWS = { 1: [738, 1600], 2: [1200, 1600], 3: [1600, 600], 4: [320, 240] };

for (const [width, height] of [[390, 844], [1440, 900]]) {
  test(`Memories slideshow fits tall and portrait photos inside the stage at ${width}×${height}`, async ({ page }) => {
    await page.setViewportSize({ width, height });
    await open(page);
    await page.route(/\/photos\/media\/thumb\/\d{64}\/1600$/, route => {
      const [w, h] = PREVIEWS[Number(new URL(route.request().url()).pathname.split('/')[4])] ?? [400, 300];
      return route.fulfill({ contentType: 'image/svg+xml', body: `<svg xmlns="http://www.w3.org/2000/svg" width="${w}" height="${h}"><rect width="${w}" height="${h}" fill="#7a9a6c"/></svg>` });
    });
    await page.getByRole('button', { name: /Open May 1, 2019/ }).click();
    const show = page.getByRole('dialog', { name: 'Slideshow: Alex through the years' });
    for (const [id, [w, h]] of Object.entries(PREVIEWS)) {
      if (id !== '1') await show.getByRole('button', { name: 'Next photo' }).click();
      await expect(show.getByText(`${id} of 5`)).toBeVisible();
      await expect(show.locator('.stage img[data-state=shown]')).toHaveJSProperty('naturalWidth', w);
      await settled(show.locator('.stage'));
      const fit = await show.evaluate(dialog => {
        const stage = dialog.querySelector('.stage');
        const css = getComputedStyle(stage);
        const outer = stage.getBoundingClientRect();
        const room = { left: outer.left + parseFloat(css.paddingLeft), right: outer.right - parseFloat(css.paddingRight),
          top: outer.top + parseFloat(css.paddingTop), bottom: outer.bottom - parseFloat(css.paddingBottom) };
        const image = stage.querySelector('img[data-state=shown]').getBoundingClientRect();
        return { room, image: { left: image.left, right: image.right, top: image.top, bottom: image.bottom, width: image.width, height: image.height },
          controls: dialog.querySelector('footer').getBoundingClientRect().bottom };
      });
      const label = `${w}×${h} photo`;
      // Shown whole at the largest size that fits, never enlarged or stretched.
      const scale = Math.min(1, (fit.room.right - fit.room.left) / w, (fit.room.bottom - fit.room.top) / h);
      expect(fit.image.width, label).toBeCloseTo(w * scale, 0);
      expect(fit.image.height, label).toBeCloseTo(h * scale, 0);
      expect(fit.image.left, label).toBeGreaterThanOrEqual(fit.room.left - 0.5);
      expect(fit.image.right, label).toBeLessThanOrEqual(fit.room.right + 0.5);
      expect(fit.image.top, label).toBeGreaterThanOrEqual(fit.room.top - 0.5);
      expect(fit.image.bottom, label).toBeLessThanOrEqual(fit.room.bottom + 0.5);
      expect(fit.controls, label).toBeLessThanOrEqual(height + 0.5);
    }
    expect(await overflows(page)).toBe(false);
  });
}

test('Memories on the real server explains an undated library', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  // The fixture photos have no date taken; only the people list is replaced so naming elsewhere cannot change this test.
  await mockPeople(page, () => []);
  await page.goto('/photos/#memories');
  await expect(page.locator('.memory-card:not(.create-card)')).toHaveCount(0);
  await expect(page.getByRole('button', { name: /^Create your own:/ })).toHaveCount(4);
  await page.getByRole('button', { name: 'Create your own: This day', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'No photos for this selection' })).toBeVisible();
  await expect(page.getByText(/No photos from earlier years fall on or near this date/)).toBeVisible();
  await mode(page, 'Year recap').click();
  await expect(page.getByText('No dated photos yet, so there is no year to show.')).toBeVisible();
  await expect(page.getByRole('heading', { name: 'No photos for this selection' })).toBeVisible();
  await mode(page, 'Person over time').click();
  await expect(page.getByText(/This needs named people/)).toBeVisible();
  expect(await overflows(page)).toBe(false);
});

test('Memories slideshow with one photo has nothing to step to', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await open(page);
  await mode(page, 'This day').click();
  await page.getByRole('button', { name: 'Slideshow', exact: true }).click();
  const show = page.getByRole('dialog', { name: 'Slideshow: On this day: June 4' });
  await expect(show.getByText('1 of 1')).toBeVisible();
  await show.getByRole('button', { name: 'Next photo' }).click();
  await expect(show.getByText('1 of 1')).toBeVisible();
  await page.waitForTimeout(500);
  await expect(show.getByRole('img', { name: /June 4, 2018/ })).toBeVisible();
});

test('phone landing rows rotate single previews, pause, and open suggested or custom memories', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.clock.install();
  await open(page, { landing: true });
  const rows = page.locator('.memory-row');
  await expect(rows).toHaveCount(4);
  for (const row of await rows.all()) {
    const cards = row.locator('.memory-card');
    expect(await cards.count()).toBeGreaterThanOrEqual(3);
    expect(await cards.count()).toBeLessThanOrEqual(4);
    await expect(cards.last()).toHaveClass(/create-card/);
    await expect(cards.last().locator('.blurred')).toHaveCount(1);
    expect(await row.locator('.card-strip').evaluate(el => el.scrollWidth > el.clientWidth)).toBe(true);
    expect(await row.locator('.card-strip').evaluate(el => el.scrollLeft)).toBe(0);
  }
  expect(await overflows(page)).toBe(false);
  const landing = page.locator('.landing');
  await expect(landing.getByText('5 photos', { exact: true }).first()).toBeVisible();
  await expect(landing.getByText('1 photo', { exact: true }).first()).toBeVisible();
  await expect(rows.nth(3).locator('.hint')).toHaveText('Pairs of your most-photographed people, not inferred family.');
  await expect(landing).not.toContainText(/trip back|Pick a memory|to explore|starting points|quality-ranked/);
  await expect(landing.getByRole('heading', { level: 2 })).toHaveCount(0);
  const cover = rows.first().locator('.memory-card').first().locator('.cover');
  const preview = cover.locator('img[data-state=shown]');
  await expect(preview).toHaveJSProperty('complete', true);
  const initial = await preview.getAttribute('src');
  const moves = await recordMoves(cover);
  await page.clock.fastForward(6100);
  await expect(preview).not.toHaveAttribute('src', initial);
  await settled(cover);
  // The next preview fades in over the previous one, which stays opaque until it is removed.
  const next = await preview.getAttribute('src');
  expect(await moves()).toMatchObject([{ state: 'shown', motion: 'fade', property: 'opacity', from: 0, to: 1, images: 2, src: next }]);
  await page.getByRole('button', { name: 'Pause previews' }).click();
  await page.clock.fastForward(12000);
  await expect(preview).toHaveAttribute('src', next);
  await expect(cover.locator('img')).toHaveCount(1);
  expect(await moves()).toEqual([]);
  for (const name of ['Person over time', 'This day', 'Year recap', 'Our family']) {
    const row = page.getByRole('region', { name, exact: true });
    await row.locator('.memory-card:not(.create-card)').first().click();
    await expect(mode(page, name)).toHaveAttribute('aria-pressed', 'true');
    await expect(page.locator('.tile').first()).toBeVisible();
    await page.getByRole('button', { name: 'Slideshow', exact: true }).click();
    await expect(page.getByRole('dialog')).toBeVisible();
    await page.getByRole('button', { name: 'Close slideshow' }).click();
    await page.getByRole('button', { name: 'All memories', exact: true }).click();
    await row.getByRole('button', { name: `Create your own: ${name}` }).click();
    await expect(mode(page, name)).toHaveAttribute('aria-pressed', 'true');
    if (name === 'Our family') await expect(page.getByText('Choose at least one person to see photos.')).toBeVisible();
    await page.getByRole('button', { name: 'All memories', exact: true }).click();
  }
  expect(await overflows(page)).toBe(false);
});

test('preview motion respects reduced motion and loading errors can be retried', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await open(page, { landing: true });
  await expect(page.getByRole('button', { name: 'Play previews', exact: true })).toBeVisible();
  await page.route(/\/photos\/api\/memories\/suggestions\?/, route => route.fulfill({ status: 500, json: { detail: 'Previews unavailable.' } }));
  await page.reload();
  await expect(page.getByRole('alert')).toHaveText('Previews unavailable.');
  await page.route(/\/photos\/api\/memories\/suggestions\?/, route => route.fulfill({ json: suggestions() }));
  await page.getByRole('button', { name: 'Retry previews' }).click();
  await expect(page.locator('.memory-card:not(.create-card)').first()).toBeVisible();
  await expect(page.getByRole('alert')).toHaveCount(0);
});

test('batch replacements preserve other photos, survive landing navigation, and report exhausted alternatives', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  let failing = true;
  const edits = [];
  const pool = [...YEARS.flatMap(g => g.items), photo(6, '2021-12-25T10:00:00')];
  await page.route(/\/photos\/api\/memories\/replace\?/, route => {
    const edit = route.request().postDataJSON();
    edits.push(edit);
    if (failing) return route.fulfill({ status: 500, json: { detail: 'Replacement unavailable.' } });
    const kept = pool.filter(p => edit.keep_ids.includes(p.id));
    const extra = pool.filter(p => !edit.keep_ids.includes(p.id) && !edit.exclude_ids.includes(p.id)).slice(0, 5 - kept.length);
    const items = [...kept, ...extra].sort((a, b) => a.id - b.id);
    return route.fulfill({ json: { ...answer(new URLSearchParams({ mode: 'person_years', person_id: 7 })),
      groups: items.length ? [group('all', 'All years', items)] : [], shown: items.length,
      total_matches: pool.filter(p => !edit.exclude_ids.includes(p.id)).length } });
  });
  await open(page);
  await page.getByRole('button', { name: 'Select photos', exact: true }).click();
  await page.locator('.tile').nth(0).click();
  await page.locator('.tile').nth(1).click();
  await expect(page.getByRole('status').filter({ hasText: '2 selected' })).toBeVisible();
  await page.getByRole('button', { name: 'Cancel', exact: true }).click();
  await expect(page.locator('.tile.selected')).toHaveCount(0);
  await page.getByRole('button', { name: 'Select photos', exact: true }).click();
  await page.locator('.tile').nth(0).click();
  await page.locator('.tile').nth(1).click();
  await page.getByRole('button', { name: 'Remove & replace', exact: true }).click();
  await expect(page.getByRole('alert')).toContainText('Nothing was changed. Replacement unavailable.');
  await expect(page.locator('.tile')).toHaveCount(5);
  failing = false;
  await page.getByRole('button', { name: 'Remove & replace', exact: true }).click();
  await expect(page.locator('.tile')).toHaveCount(4);
  expect(edits.at(-1)).toEqual({ keep_ids: [3, 4, 5], exclude_ids: [1, 2] });
  await expect(page.locator('.replacement-notice')).toHaveText('Removed 2 from this memory; added 1 replacement. No more matching photos are available to fill the gaps.');
  await expect(page.getByText('Selection changes affect only this memory', { exact: false })).toBeVisible();
  await expect(page.getByRole('button', { name: /Open May 1, 2019/ })).toHaveCount(0);
  await expect(page.getByRole('button', { name: /Open June 1, 2019/ })).toHaveCount(0);
  await page.getByRole('button', { name: 'All memories', exact: true }).click();
  const editedPreview = page.locator('.memory-row').first().locator('.memory-card').first().locator('img[data-state=shown]');
  await expect(editedPreview).toHaveJSProperty('complete', true);
  await expect(editedPreview).not.toHaveAttribute('src', photo(1, '').thumbnail_url);
  await expect(editedPreview).not.toHaveAttribute('src', photo(2, '').thumbnail_url);
  await page.getByRole('button', { name: 'Create your own: Person over time', exact: true }).click();
  await expect(page.locator('.tile')).toHaveCount(4);
  await page.getByRole('button', { name: 'Slideshow', exact: true }).click();
  await expect(page.getByRole('dialog').getByText('1 of 4')).toBeVisible();
  await page.getByRole('button', { name: 'Close slideshow' }).click();
  await page.getByRole('button', { name: 'Select photos', exact: true }).click();
  for (const tile of await page.locator('.tile').all()) await tile.click();
  await page.getByRole('button', { name: 'Remove & replace', exact: true }).click();
  await expect(page.locator('.tile')).toHaveCount(0);
  expect(edits.at(-1).exclude_ids).toEqual([1, 2, 3, 4, 5, 6]);
  await expect(page.getByText(/All matching photos were removed from this memory/)).toBeVisible();
  await page.getByRole('button', { name: 'Reset selection', exact: true }).click();
  await expect(page.locator('.tile')).toHaveCount(5);
  expect(await overflows(page)).toBe(false);
});

const POOL = YEARS.flatMap(g => g.items);
const lightbox = page => page.getByRole('dialog', { name: 'Photograph viewer' });
const slideshow = page => page.getByRole('dialog', { name: 'Slideshow: Alex through the years' });
const replacement = items => ({ ...answer(new URLSearchParams({ mode: 'person_years', person_id: 7 })),
  groups: [group('all', 'All years', items)], shown: items.length, total_matches: items.length });

test('phone adjusts the memory, then explicitly saves only the displayed photos', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const saves = [];
  const edits = [];
  let fail = true;
  await page.route(/\/photos\/api\/memories\/replace\?/, route => {
    const query = new URL(route.request().url()).searchParams;
    const edit = route.request().postDataJSON();
    edits.push({ size: query.get('limit'), varied: query.get('varied'), ...edit });
    const pool = POOL.filter(p => !edit.exclude_ids.includes(p.id));
    const items = pool.slice(0, Number(query.get('limit')));
    return route.fulfill({ json: { ...replacement(items), total_matches: pool.length } });
  });
  await page.route('**/photos/api/albums', route => route.fulfill({ json: { items: [] } }));
  await page.route('**/photos/api/albums/save-selection', route => {
    saves.push(route.request().postDataJSON());
    return route.fulfill(fail ? { status: 409, json: { detail: 'Destination changed.' } }
      : { json: { id: 8, name: 'Highlights', added: 2, already_present: 1 } });
  });
  await open(page);
  const size = page.getByRole('spinbutton', { name: 'Photo limit' });
  const apply = page.getByRole('button', { name: 'Apply', exact: true });
  await expect(size).toHaveValue('60');
  await size.fill('201');
  await apply.click();
  expect(edits).toHaveLength(0);
  await size.fill('2');
  await apply.click();
  await expect(page.locator('.tile')).toHaveCount(2);
  await page.getByRole('button', { name: 'Select photos', exact: true }).click();
  await page.locator('.tile').first().click();
  await page.getByRole('button', { name: 'Remove & replace' }).click();
  await expect(page.locator('.replacement-notice')).toBeVisible();
  await size.fill('3');
  await apply.click();
  await expect(page.locator('.tile')).toHaveCount(3);
  expect(edits.at(-1)).toEqual({ size: '3', varied: 'true', keep_ids: [2, 3], exclude_ids: [1] });
  await page.getByLabel('Similar photos').selectOption({ label: 'Include similar shots' });
  await apply.click();
  await expect.poll(() => edits.at(-1).varied).toBe('false');
  await page.getByRole('button', { name: 'All memories', exact: true }).click();
  await page.getByRole('button', { name: 'Create your own: Person over time', exact: true }).click();
  await expect(size).toHaveValue('3');
  const picker = page.getByRole('dialog', { name: 'Save to album' });
  const start = page.getByRole('button', { name: 'Save to album', exact: true });
  await start.click();
  await picker.getByRole('button', { name: 'Cancel' }).click();
  expect(saves).toHaveLength(0);
  await start.click();
  await picker.getByLabel('Album name').fill('Highlights');
  await picker.getByRole('button', { name: 'Save photos' }).click();
  await expect(picker.getByRole('alert')).toContainText('Save not confirmed.');
  fail = false;
  await picker.getByRole('button', { name: 'Save photos' }).click();
  await expect(page.getByRole('status').filter({ hasText: 'Highlights: 2 added, 1 already in the album.' })).toBeVisible();
  expect(saves).toEqual(Array(2).fill({ name: 'Highlights', create_if_missing: true, photo_ids: [2, 3, 4] }));
  expect(await overflows(page)).toBe(false);
});

// Stands in for the Photo details response; `state.fail` makes it fail and `faces` labels photo 3.
async function mockDetails(page, state = {}, faces = []) {
  const requested = [];
  await page.route('**/photos/media/face/**', route => route.fulfill({ contentType: 'image/svg+xml', body: PICTURE }));
  await page.route(/\/photos\/api\/labels$/, route => route.fulfill({ json: { items: [] } }));
  await page.route(/\/photos\/api\/photos\/\d+(\?|$)/, route => {
    const id = Number(new URL(route.request().url()).pathname.split('/').pop());
    requested.push(id);
    if (state.fail) return route.fulfill({ status: 500, json: { detail: 'Could not load photo.' } });
    const item = POOL.find(p => p.id === id);
    return route.fulfill({ json: { ...item, bytes: 52000, original_url: `/photos/media/original/${item.sha256}`, source_items: [],
      faces: id === 3 ? faces : [], people: [], albums: [], labels: [], taken_at_local: item.sort_at, taken_at_source: 'EXIF',
      decision: null, photo_face_token: null } });
  });
  return requested;
}

for (const [where, viewport] of [['a phone', { width: 390, height: 844 }], ['a desktop', { width: 1280, height: 800 }]]) {
  test(`Memories slideshow opens the shown photo's details on ${where} and returns to it`, async ({ page }) => {
    await page.setViewportSize(viewport);
    const requested = await mockDetails(page);
    const edits = [];
    await page.route(/\/photos\/api\/memories\/replace\?/, route => { edits.push(route.request().postDataJSON()); return route.abort(); });
    await open(page);
    await page.getByRole('button', { name: /Open June 1, 2019/ }).click();
    const show = slideshow(page);
    await expect(show.getByText('2 of 5')).toBeVisible();
    const details = show.getByRole('button', { name: 'Photo details' });
    const box = await details.boundingBox();
    expect(box.width).toBeGreaterThanOrEqual(44);
    expect(box.height).toBeGreaterThanOrEqual(44);
    expect((await show.locator('.show-title strong').boundingBox()).width).toBeGreaterThanOrEqual(100);

    await details.click();
    const viewer = lightbox(page);
    await expect(viewer.getByRole('heading', { name: 'Photo details' })).toBeVisible();
    await expect(viewer.getByRole('img', { name: /Photo taken/ })).toHaveAttribute('src', slide(2));
    await expect(show).toBeHidden();
    expect(requested).toEqual([2]);
    expect(await overflows(page)).toBe(false);
    await viewer.getByRole('button', { name: 'Close photograph' }).click();
    await expect(viewer).toHaveCount(0);

    await expect(show.getByText('2 of 5')).toBeVisible();
    await expect(show.getByRole('button', { name: 'Play slideshow' })).toBeVisible();
    await expect(show.getByRole('img', { name: /June 1, 2019/ })).toBeVisible();
    expect(edits).toEqual([]);

    // The Slideshow button plays, Details pauses it, and the viewer's arrows move on to the next photo.
    await show.getByRole('button', { name: 'Close slideshow' }).click();
    await page.getByRole('button', { name: 'Slideshow', exact: true }).click();
    await expect(show.getByRole('button', { name: 'Pause slideshow' })).toBeVisible();
    await show.getByRole('button', { name: 'Photo details' }).click();
    await expect(lightbox(page)).toBeVisible();
    expect(requested.at(-1)).toBe(1);
    await page.keyboard.press('ArrowRight');
    await expect(lightbox(page).getByRole('img', { name: /Photo taken/ })).toHaveAttribute('src', slide(2));
    await page.keyboard.press('Escape');
    await expect(lightbox(page)).toHaveCount(0);
    await expect(show.getByText('2 of 5')).toBeVisible();
    await expect(show.getByRole('button', { name: 'Play slideshow' })).toBeVisible();
  });
}

test('Memories slideshow keeps going and says so when the photo details cannot open', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const state = { fail: true };
  await mockDetails(page, state);
  await open(page);
  await page.getByRole('button', { name: /Open August 1, 2019/ }).click();
  const show = slideshow(page);
  await show.getByRole('button', { name: 'Photo details' }).click();
  await expect(show.getByRole('alert')).toHaveText('Could not load photo.');
  await expect(show.getByText('3 of 5')).toBeVisible();
  await expect(lightbox(page)).toHaveCount(0);
  const stage = await show.locator('.stage').boundingBox();
  const caption = await show.locator('.show-caption').boundingBox();
  expect(stage.y + stage.height).toBeLessThanOrEqual(caption.y + 1);
  expect(await overflows(page)).toBe(false);
  state.fail = false;
  await show.getByRole('button', { name: 'Photo details' }).click();
  await expect(lightbox(page).getByRole('heading', { name: 'Photo details' })).toBeVisible();
  await lightbox(page).getByRole('button', { name: 'Close photograph' }).click();
  await expect(show.getByRole('alert')).toHaveCount(0);
});

test('junking a photo from its details removes it from the memory and fills its place', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await mockDetails(page);
  const decisions = [];
  const edits = [];
  await page.route(/\/photos\/api\/decisions$/, route => { decisions.push(route.request().postDataJSON()); return route.fulfill({ json: {} }); });
  await page.route(/\/photos\/api\/memories\/replace\?/, route => {
    const edit = route.request().postDataJSON();
    edits.push(edit);
    return route.fulfill({ json: replacement([...POOL.filter(p => edit.keep_ids.includes(p.id)), photo(6, '2021-12-25T10:00:00')].sort((a, b) => a.id - b.id)) });
  });
  await open(page);
  await page.getByRole('button', { name: /Open June 1, 2019/ }).click();
  const show = slideshow(page);
  await show.getByRole('button', { name: 'Photo details' }).click();
  await lightbox(page).getByRole('button', { name: 'Junk', exact: true }).click();

  // Like the library, Junk moves on to the next photo; the junked one cannot be stepped back to.
  await expect(lightbox(page).getByRole('img', { name: /Photo taken/ })).toHaveAttribute('src', slide(3));
  await expect(page.getByText('Moved to junk', { exact: true })).toBeVisible();
  await page.keyboard.press('ArrowLeft');
  await expect(lightbox(page).getByRole('img', { name: /Photo taken/ })).toHaveAttribute('src', slide(1));
  await page.keyboard.press('ArrowRight');
  await expect(lightbox(page).getByRole('img', { name: /Photo taken/ })).toHaveAttribute('src', slide(3));
  expect(edits).toEqual([]);
  await lightbox(page).getByRole('button', { name: 'Close photograph' }).click();

  await expect(show.getByText('2 of 5')).toBeVisible();
  await expect(lightbox(page)).toHaveCount(0);
  expect(decisions).toEqual([{ photo_ids: [2], decision: 'junk' }]);
  expect(edits).toEqual([{ keep_ids: [1, 3, 4, 5], exclude_ids: [] }]);
  await expect(show.getByRole('img', { name: /August 1, 2019/ })).toBeVisible();
  await expect(show.getByRole('button', { name: 'Play slideshow' })).toBeVisible();
  await show.getByRole('button', { name: 'Close slideshow' }).click();
  await expect(page.locator('.tile')).toHaveCount(5);
  await expect(page.getByRole('button', { name: /Open June 1, 2019/ })).toHaveCount(0);
  await expect(page.getByRole('button', { name: /Open December 25, 2021/ })).toHaveCount(1);
  await expect(page.locator('.replacement-notice')).toHaveText('Removed 1 from this memory; added 1 replacement.');
});

test('relabeling a face from the details keeps the memory current when the photo no longer matches', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await mockDetails(page, {}, [{ id: 31, person_id: 7, name: 'Alex' }]);
  await page.route(/\/photos\/api\/faces\/31\/people$/, route => route.fulfill({ json: { items: [{ person_id: 8, name: 'Sam' }] } }));
  await page.route(/\/photos\/api\/faces\/31\/label$/, route => route.fulfill({ json: { id: 31, person_id: null, name: null } }));
  const edits = [];
  await page.route(/\/photos\/api\/memories\/replace\?/, route => {
    const edit = route.request().postDataJSON();
    edits.push(edit);
    if (edit.keep_ids.includes(3)) return route.fulfill({ status: 422, json: { detail: 'The photos to keep no longer match this memory.' } });
    return route.fulfill({ json: replacement([...POOL.filter(p => edit.keep_ids.includes(p.id)), photo(6, '2021-12-25T10:00:00')].sort((a, b) => a.id - b.id)) });
  });
  await open(page);
  await page.getByRole('button', { name: /Open August 1, 2019/ }).click();
  const show = slideshow(page);
  await show.getByRole('button', { name: 'Photo details' }).click();
  await lightbox(page).getByRole('button', { name: 'Change person: Alex' }).click();
  await lightbox(page).getByRole('button', { name: /^Unknown/ }).click();
  await expect(lightbox(page).locator('span.saved')).toContainText('Saved: Unknown');
  await lightbox(page).getByRole('button', { name: 'Close photograph' }).click();

  await expect(show.getByText('3 of 5')).toBeVisible();
  expect(edits).toEqual([{ keep_ids: [1, 2, 3, 4, 5], exclude_ids: [] }, { keep_ids: [1, 2, 4, 5], exclude_ids: [] }]);
  await show.getByRole('button', { name: 'Close slideshow' }).click();
  await expect(page.getByRole('button', { name: /Open August 1, 2019/ })).toHaveCount(0);
  await expect(page.locator('.replacement-notice')).toHaveText('Removed 1 from this memory; added 1 replacement.');
});

test('a memory that cannot be updated after junking a photo says so and stays in the gallery', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await mockDetails(page);
  await page.route(/\/photos\/api\/decisions$/, route => route.fulfill({ json: {} }));
  await page.route(/\/photos\/api\/memories\/replace\?/, route => route.fulfill({ status: 500, json: { detail: 'Replacement unavailable.' } }));
  await open(page);
  await page.getByRole('button', { name: /Open June 1, 2019/ }).click();
  await slideshow(page).getByRole('button', { name: 'Photo details' }).click();
  await lightbox(page).getByRole('button', { name: 'Junk', exact: true }).click();
  await expect(lightbox(page).getByRole('img', { name: /Photo taken/ })).toHaveAttribute('src', slide(3));
  await lightbox(page).getByRole('button', { name: 'Close photograph' }).click();
  await expect(page.getByRole('alert')).toContainText('This memory could not be updated after your change. Replacement unavailable.');
  await expect(page.getByRole('dialog')).toHaveCount(0);
  await expect(page.locator('.tile')).toHaveCount(5);
});

test('a late replacement does not overwrite a different memory', async ({ page }) => {
  let release;
  const pending = new Promise(resolve => release = resolve);
  await page.route(/\/photos\/api\/memories\/replace\?/, async route => {
    await pending;
    await route.fulfill({ json: answer(new URLSearchParams({ mode: 'person_years', person_id: 7 })) });
  });
  await open(page);
  await page.getByRole('button', { name: 'Select photos', exact: true }).click();
  await page.locator('.tile').first().click();
  await page.getByRole('button', { name: 'Remove & replace', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Replacing…' })).toBeDisabled();
  await mode(page, 'Year recap').click();
  await expect(page.getByRole('heading', { name: '2025 in review', level: 2 })).toBeVisible();
  const response = page.waitForResponse(/\/memories\/replace\?/);
  release();
  await response;
  await expect(page.getByRole('heading', { name: '2025 in review', level: 2 })).toBeVisible();
  await expect(page.locator('.tile')).toHaveCount(1);
  await expect(page.locator('.replacement-notice')).toHaveCount(0);
});

for (const goHome of [false, true]) {
  test(`a suggested choice during setup ${goHome ? 'can be cancelled' : 'is not overwritten by defaults'}`, async ({ page }) => {
    let release;
    const pending = new Promise(resolve => release = resolve);
    await open(page, { landing: true });
    await page.route(/\/photos\/api\/memories\/options\?/, async route => {
      await pending;
      await route.fulfill({ json: { years: [{ year: 2025, count: 40 }], default_year: 2025 } });
    });
    await page.reload();
    await page.getByRole('region', { name: 'Person over time', exact: true }).locator('.memory-card').nth(1).click();
    if (goHome) await page.getByRole('button', { name: 'All memories', exact: true }).click();
    const response = page.waitForResponse(/\/memories\/options\?/);
    release();
    await response;
    if (goHome) {
      await expect(page.getByRole('region', { name: 'Person over time', exact: true })).toBeVisible();
      await expect(page.getByRole('button', { name: 'All memories', exact: true })).toHaveCount(0);
    } else {
      await expect(page.getByRole('combobox', { name: /^Person/ })).toHaveValue('8');
      await expect(page.getByRole('heading', { name: 'Sam through the years', level: 2 })).toBeVisible();
    }
  });
}
