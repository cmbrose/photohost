import { test, expect } from '@playwright/test';
import { mockPeople } from './people-fixture.js';
import { textContrast } from './contrast.js';

test.use({ hasTouch: true, isMobile: true });

const longName = 'UnbrokenCollectionName'.repeat(7);

test('keyboard skips closed phone navigation and can open, dismiss, and navigate', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/photos/#albums');
  const toggle = page.getByRole('button', { name: 'Toggle navigation' });
  const nav = page.getByRole('navigation', { name: 'Main navigation' });
  const first = nav.getByRole('button', { name: 'Timeline' });
  await expect(toggle).toBeVisible();
  await page.keyboard.press('Tab');
  await expect(toggle).toBeFocused();
  await page.keyboard.press('Tab');
  await expect(page.getByRole('textbox', { name: 'Search photos' })).toBeFocused();
  await page.keyboard.press('Shift+Tab');
  await page.keyboard.press('Enter');
  await expect(toggle).toHaveAttribute('aria-expanded', 'true');
  await expect(first).toBeFocused();
  await expect(first).toBeInViewport({ ratio: 1 });
  await page.keyboard.press('Escape');
  await expect(toggle).toBeFocused();
  await expect(toggle).toHaveAttribute('aria-expanded', 'false');
  await expect(nav).toHaveCount(0);
  await toggle.press('Space');
  await expect(first).toBeFocused();
  await toggle.press('Space');
  await expect(nav).toHaveCount(0);
  await expect(toggle).toBeFocused();
  await page.keyboard.press('Enter');
  await expect(first).toBeFocused();
  await page.keyboard.press('Tab');
  await expect(nav.getByRole('button', { name: 'People' })).toBeFocused();
  await page.keyboard.press('Enter');
  await expect(page.getByRole('heading', { name: 'People', exact: true })).toBeVisible();
  await expect(toggle).toBeFocused();
  await expect(nav).toHaveCount(0);

  await page.setViewportSize({ width: 1000, height: 844 });
  await expect(nav).toBeVisible();
  await page.locator('.brand').press('Tab');
  await expect(first).toBeFocused();
});

test('phone search applies as you type and its clear button is a full-size target', async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/photos/#library');
  const box = page.locator('.search-box');
  const search = page.getByRole('textbox', { name: 'Search photos' });
  const clear = page.getByRole('button', { name: 'Clear search' });
  await expect(page.locator('.grid-toolbar')).toContainText('240 photos');
  await expect(clear).toHaveCount(0);
  const emptyHeight = (await box.boundingBox()).height;
  await search.pressSequentially('sunset', { delay: 40 });
  await expect(page.getByRole('heading', { name: 'Search', exact: true })).toBeVisible();
  await expect(page.locator('.grid-toolbar')).toContainText('matches');
  await expect(clear).toBeInViewport({ ratio: 1 });
  const target = await clear.boundingBox();
  expect(target.width).toBeGreaterThanOrEqual(44);
  expect(target.height).toBeGreaterThanOrEqual(44);
  expect((await box.boundingBox()).height).toBe(emptyHeight);
  const input = await search.boundingBox();
  expect(input.x + input.width).toBeLessThanOrEqual(target.x);
  await expect(page.getByRole('combobox', { name: 'Sort photos' })).toBeInViewport({ ratio: 1 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ path: testInfo.outputPath('live-search-390.png') });
  await clear.tap();
  await expect(search).toHaveValue('');
  await expect(search).toBeFocused();
  await expect(page.getByRole('heading', { name: 'Timeline', exact: true })).toBeVisible();
  await expect(search).toBeInViewport({ ratio: 1 });
  await expect(clear).toHaveCount(0);
});

test('instruction text on phone panels meets normal-text contrast', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  for (const [route, ready] of [
    ['contribute', 'Your contributions'],
    ['settings', 'Resource limits'],
    ['sources', 'Connected folders'],
  ]) {
    await page.goto(`/photos/#${route}`);
    await expect(page.getByRole('heading', { name: new RegExp(ready) })).toBeVisible();
    const copy = page.locator('.panel p:visible, .setting-row small:visible');
    expect(await copy.count()).toBeGreaterThan(0);
    for (const paragraph of await copy.all()) {
      expect(await paragraph.evaluate(textContrast), await paragraph.textContent()).toBeGreaterThanOrEqual(4.5);
    }
  }
});

async function fitsPhone(page, selector) {
  const sizes = await page.locator(selector).evaluate(element => ({
    width: element.clientWidth,
    scroll: element.scrollWidth,
    right: element.getBoundingClientRect().right,
    viewport: window.innerWidth,
  }));
  expect(sizes.scroll).toBeLessThanOrEqual(sizes.width + 1);
  expect(sizes.right).toBeLessThanOrEqual(sizes.viewport + 1);
}

for (const route of ['people', 'face-backlog']) {
  test(`${route}: face actions and group counts meet normal-text contrast at 390px`, async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await mockPeople(page, () => [
      { person_id: 1, name: 'Alex', photo_count: 1 },
      ...Array.from({ length: 25 }, (_, i) => ({ cluster_id: i + 1, photo_count: 2 })),
    ]);
    await page.goto(`/photos/#${route}`);
    const progress = page.getByRole('status').filter({ hasText: 'groups loaded' });
    await expect(progress).toHaveText(`${route === 'people' ? 24 : 25} of 25 groups loaded`);
    expect.soft(await progress.evaluate(textContrast), 'groups loaded').toBeGreaterThanOrEqual(4.5);

    const group = page.locator('.unknown-face-card').first();
    await group.getByRole('combobox', { name: 'Merge into person' }).selectOption('1');
    for (const selected of [false, true]) {
      await group.getByRole('checkbox').setChecked(selected);
      for (const label of ['Add a name', 'Mark as unknown', 'Merge']) {
        const action = group.getByRole('button', { name: label, exact: true });
        await expect(action).toBeEnabled();
        expect.soft(await action.evaluate(textContrast), `${label}, selected=${selected}`).toBeGreaterThanOrEqual(4.5);
      }
      const count = group.getByText('2 photographs', { exact: true });
      expect.soft(await count.evaluate(textContrast), `photograph count, selected=${selected}`).toBeGreaterThanOrEqual(4.5);
    }
  });
}

test('touch devices retain visible selection controls above the phone breakpoint', async ({ page }) => {
  await page.setViewportSize({ width: 900, height: 900 });
  await page.goto('/photos/');
  const select = page.locator('.select-photo').first();
  await expect(select).toHaveCSS('opacity', '1');
  await touchTarget(select);
});

async function touchTarget(locator) {
  const box = await locator.boundingBox();
  expect(box.width).toBeGreaterThanOrEqual(44);
  expect(box.height).toBeGreaterThanOrEqual(44);
}

test('triage turns the same cached previews in the grid and viewer without changing decisions', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const photos = await Promise.all([1, 2].map(async id => (await page.request.get(`/photos/api/photos/${id}`)).json()));
  const decisions = [];
  await page.route('**/photos/api/triage', route => {
    const items = photos.filter(p => !decisions.some(d => d.photo_ids.includes(p.id)));
    return route.fulfill({ json: { items, total: items.length, groups: {} } });
  });
  await page.route('**/photos/api/decisions', route => {
    decisions.push(route.request().postDataJSON());
    return route.fulfill({ json: { updated: 1 } });
  });
  const fixture = await page.evaluate(() => {
    const canvas = document.createElement('canvas');
    canvas.width = 200; canvas.height = 100;
    const ctx = canvas.getContext('2d');
    ['red', 'lime', 'blue', 'yellow'].forEach((color, i) => {
      ctx.fillStyle = color;
      ctx.fillRect(i % 2 * 100, Math.floor(i / 2) * 50, 100, 50);
    });
    return canvas.toDataURL('image/webp').split(',')[1];
  });
  await page.route('**/photos/media/thumb/**', route => route.fulfill({
    contentType: 'image/webp', body: Buffer.from(fixture, 'base64'),
  }));
  async function quadrants(frame) {
    const screenshot = (await frame.screenshot()).toString('base64');
    return page.evaluate(async data => {
      const img = new Image();
      img.src = `data:image/png;base64,${data}`;
      await img.decode();
      const canvas = document.createElement('canvas');
      canvas.width = img.width; canvas.height = img.height;
      const ctx = canvas.getContext('2d');
      ctx.drawImage(img, 0, 0);
      const d = Math.min(img.width, img.height) / 8;
      return [[-1,-1], [1,-1], [-1,1], [1,1]].map(([x,y]) => {
        const [r,g,b] = ctx.getImageData(img.width / 2 + x*d, img.height / 2 + y*d, 1, 1).data;
        return (r > 200 ? 'R' : '') + (g > 200 ? 'G' : '') + (b > 200 ? 'B' : '');
      });
    }, screenshot);
  }
  await page.goto('/photos/#triage');
  const selector = page.getByRole('main').getByLabel('Review rotation');
  const card = page.locator('.review-image').first();
  await expect(card.locator('img')).toHaveAttribute('src', photos[0].thumbnail_url);
  await card.locator('img').evaluate(img => img.decode());
  expect(await quadrants(card)).toEqual(['R', 'G', 'B', 'RG']);
  await selector.selectOption('right');
  expect(await quadrants(card)).toEqual(['B', 'R', 'RG', 'G']);
  await card.click();
  const viewer = page.getByRole('dialog', { name: 'Photograph viewer' });
  const frame = viewer.locator('.turned-preview');
  await expect(frame.locator('img')).toHaveAttribute('src', photos[0].preview_url);
  await expect(frame).toBeInViewport({ ratio: 1 });
  for (const name of ['Keep', 'Junk']) {
    await expect(viewer.getByRole('button', { name, exact: true })).toBeInViewport({ ratio: 1 });
  }
  expect(await quadrants(frame)).toEqual(['B', 'R', 'RG', 'G']);
  await viewer.getByLabel('Review rotation').selectOption('left');
  expect(await quadrants(frame)).toEqual(['G', 'RG', 'R', 'B']);
  await viewer.getByLabel('Review rotation').selectOption('half');
  expect(await quadrants(frame)).toEqual(['RG', 'B', 'G', 'R']);
  expect(decisions).toEqual([]);
  await viewer.getByRole('button', { name: 'Keep', exact: true }).click();
  await expect(viewer).toBeHidden();
  await expect(selector).toHaveValue('half');
  await expect(card.locator('img')).toHaveAttribute('src', photos[1].thumbnail_url);
  await page.getByRole('link', { name: 'Review duplicates' }).click();
  await page.goBack();
  await expect(selector).toHaveValue('none');
  expect(await quadrants(card)).toEqual(['R', 'G', 'B', 'RG']);
  await card.click();
  await viewer.getByRole('button', { name: 'Junk', exact: true }).click();
  await expect(viewer).toBeHidden();
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'No photos to review' })).toBeVisible();
  expect(decisions).toEqual([{ photo_ids: [1], decision: 'keep' }, { photo_ids: [2], decision: 'junk' }]);
});

for (const width of [360, 390, 430]) {
  test(`phone ${width}px: selection, details, and settings remain usable`, async ({ page }) => {
    await page.setViewportSize({ width, height: 740 });
    await page.route(/\/photos\/api\/photos\/\d+$/, async route => {
      const response = await route.fetch();
      const photo = await response.json();
      return route.fulfill({ response, json: { ...photo, city: photo.city || 'Springfield', labels: [
        { id: 1, name: longName, included: true, decision: null },
        { id: 2, name: 'Human category', included: true, decision: 'added' },
      ] } });
    });
    await page.goto('/photos/');
    await touchTarget(page.locator('.date-trigger'));
    await touchTarget(page.getByRole('button', { name: 'Filters', exact: true }));
    const select = page.locator('.select-photo').first();
    await touchTarget(select);
    await expect(select).toHaveCSS('opacity', '1');
    await select.click();
    await touchTarget(page.getByRole('button', { name: 'Keep', exact: true }));
    await fitsPhone(page, '.selection-bar');
    await page.getByRole('button', { name: 'Clear selection' }).click();
    await page.locator('.photo-open').first().click();
    await expect(page.getByRole('heading', { name: 'Photo details' })).toBeVisible();
    await fitsPhone(page, '.lightbox-toolbar');
    await fitsPhone(page, '.metadata');
    const attribution = await page.locator('.metadata dd small a').evaluateAll(links => links.map(link => link.getBoundingClientRect()));
    expect(attribution).toHaveLength(2);
    for (const link of attribution) expect(link.height).toBeGreaterThanOrEqual(44);
    expect(await page.locator('.metadata dd small', { has: page.locator('a') }).evaluate(el => el.getBoundingClientRect().height)).toBeLessThanOrEqual(92);
    for (const control of [page.locator('.add-category input'), page.locator('.album-picker select')]) {
      await expect(control).toHaveCSS('font-size', '16px');
      await touchTarget(control);
    }
    await fitsPhone(page, '.category-pills');
    for (const pill of await page.locator('.category').all()) {
      expect((await pill.boundingBox()).height).toBeLessThanOrEqual(44);
    }
    for (const action of await page.locator('.category-action').all()) await touchTarget(action);
    await touchTarget(page.getByRole('button', { name: 'Close photograph' }));
    await touchTarget(page.getByRole('button', { name: 'Next photograph' }));
    await page.getByRole('button', { name: 'Close photograph' }).click();

    await page.goto('/photos/#settings');
    const clientId = page.getByRole('textbox', { name: 'Application (client) ID' });
    await expect(clientId).toBeVisible();
    await expect(clientId).toHaveCSS('font-size', '16px');
    await fitsPhone(page, '.settings-content');
    await page.getByText('Add a category', { exact: true }).click();
    await fitsPhone(page, '.label-editor details:last-child .label-fields');
    await touchTarget(page.getByRole('textbox', { name: 'New label name', exact: true }));

    await page.route('**/photos/api/folders?*', route => route.fulfill({ json: { folders: [
      { id: 'long-folder', name: longName, drive_id: 'test-drive', path: `/${longName}` },
    ] } }));
    await page.goto('/photos/#sources');
    await page.getByRole('button', { name: 'Browse OneDrive', exact: true }).click();
    await expect(page.getByRole('button', { name: longName, exact: true })).toBeVisible();
    await fitsPhone(page, '.settings-content');
    await touchTarget(page.getByRole('button', { name: 'Connect folder', exact: true }));
    await page.goto('/photos/#status');
    await expect(page.getByRole('heading', { name: 'Processing', exact: true })).toBeVisible();
    await fitsPhone(page, '.status-content');
    await page.goto('/photos/#triage');
    await expect(page.locator('.triage-content')).toBeVisible();
    await fitsPhone(page, '.triage-content');
    await expect(page.locator('.keyboard-hint')).toBeHidden();
  });

  test(`phone ${width}px: long names, suggestions, and short viewports fit`, async ({ page }) => {
    await page.setViewportSize({ width, height: 740 });
    await mockPeople(page, () => [
      { person_id: 1, cluster_id: null, name: longName, photo_count: 2 },
    ]);
    await page.route('**/photos/api/people/1/suggestions', route => route.fulfill({ json: {
      items: Array.from({ length: 12 }, (_, i) => ({ cluster_id: i + 2, face_id: 1 })),
    } }));
    await page.goto('/photos/#people');
    await expect(page.getByRole('heading', { name: longName, exact: true })).toBeVisible();
    await fitsPhone(page, '.cards-grid');
    await touchTarget(page.getByRole('button', { name: 'Rename', exact: true }));
    await page.getByRole('button', { name: `Is this ${longName}?`, exact: true }).click();
    await expect(page.getByRole('button', { name: 'Yes', exact: true }).first()).toBeVisible();
    await fitsPhone(page, '.is-this');
    await touchTarget(page.getByRole('button', { name: 'Yes', exact: true }).first());
    await touchTarget(page.getByRole('button', { name: 'No', exact: true }).first());
    await page.setViewportSize({ width, height: 320 });
    const dialog = page.locator('.is-this');
    expect((await dialog.boundingBox()).height).toBeLessThanOrEqual(296);
    await dialog.locator('.suggestion-body').evaluate(element => { element.scrollTop = element.scrollHeight; });
    await expect(page.getByRole('button', { name: 'No', exact: true }).last()).toBeInViewport();
    await expect(dialog.getByRole('button', { name: 'Done', exact: true })).toBeInViewport();

    await page.goto('/photos/#albums');
    await page.getByRole('button', { name: 'New album', exact: true }).click();
    await fitsPhone(page, '.modal');
    await page.getByRole('button', { name: 'Cancel', exact: true }).scrollIntoViewIfNeeded();
    await expect(page.getByRole('button', { name: 'Cancel', exact: true })).toBeInViewport();
    await page.getByRole('button', { name: 'Cancel', exact: true }).click();
    await page.getByRole('button', { name: 'Toggle navigation' }).click();
    await page.getByRole('button', { name: 'Settings', exact: true }).scrollIntoViewIfNeeded();
    await expect(page.getByRole('button', { name: 'Settings', exact: true })).toBeInViewport();
    await page.getByRole('button', { name: 'Settings', exact: true }).click();
    await expect(page.getByRole('heading', { name: 'Settings', exact: true })).toBeVisible();
  });
}

test('home screen icon is a served 180px PNG, not the generated letter tile', async ({ page, request }) => {
  await page.goto('/photos/');
  const href = await page.locator('link[rel="apple-touch-icon"]').getAttribute('href');
  expect(href).toMatch(/^\/photos\/assets\/apple-touch-icon-[\w-]+\.png$/);
  const icon = await request.get(href);
  expect(icon.status()).toBe(200);
  expect(icon.headers()['content-type']).toBe('image/png');
  const png = await icon.body();
  expect([png.readUInt32BE(16), png.readUInt32BE(20)]).toEqual([180, 180]);
  expect(await page.locator('link[rel="icon"]').getAttribute('href')).toBeTruthy();
});
