import { test, expect } from '@playwright/test';

const entries = [
  { date: '2026-11-24', text: 'Prefer B keeps photo B and marks A as junk. Keep B leaves A unchanged.' },
  { date: '2026-11-24', text: 'Suggestion box conversations show the owner’s request and every reply in one thread.' },
  { date: '2026-11-21', text: 'Review duplicates compares photos side by side.' },
];

test('changelog lists dated changes newest first with no intro text at 390px', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.route('**/photos/api/changelog', route => route.fulfill({ json: { entries } }));
  await page.goto('/photos/#library');
  await page.getByRole('button', { name: 'Toggle navigation' }).click();
  await page.getByRole('navigation', { name: 'Library management' }).getByRole('button', { name: 'Changelog', exact: true }).click();
  await expect(page).toHaveURL(/#changelog$/);
  await expect(page.getByRole('heading', { level: 1, name: 'Changelog' })).toBeVisible();

  const days = page.locator('.changelog section');
  await expect(days).toHaveCount(2);
  await expect(days.nth(0).getByRole('heading')).toHaveText('Nov 24, 2026');
  await expect(days.nth(1).getByRole('heading')).toHaveText('Nov 21, 2026');
  await expect(days.nth(0).getByRole('listitem')).toHaveText(entries.slice(0, 2).map(entry => entry.text));
  await expect(page.getByRole('listitem').last()).toBeInViewport();

  // Nothing but the dated entries: no intro, subtitle, tags or buttons.
  await expect(page.locator('.changelog p, .changelog button, .changelog a')).toHaveCount(0);
  expect(await page.locator('main').evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
});

test('a failed or empty changelog says so plainly', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  let mode = 'fail';
  await page.route('**/photos/api/changelog', route => route.fulfill(mode === 'fail'
    ? { status: 503, json: { detail: 'The changelog is unavailable.' } }
    : { json: { entries: [] } }));
  await page.goto('/photos/#changelog');
  await expect(page.getByRole('alert')).toHaveText('The changelog is unavailable.');
  mode = 'empty';
  await page.getByRole('button', { name: 'Retry' }).click();
  await expect(page.getByRole('alert')).toHaveCount(0);
  await expect(page.getByText('No changes yet.')).toBeVisible();
});

test('the shipped changelog renders every entry newest first', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const { entries: shipped } = await (await page.request.get('/photos/api/changelog')).json();
  expect(shipped.length).toBeGreaterThan(0);
  await page.goto('/photos/#changelog');
  await expect(page.locator('.changelog li')).toHaveCount(shipped.length);
  const dates = await page.locator('.changelog time').evaluateAll(nodes => nodes.map(node => node.dateTime));
  expect(dates).toEqual([...new Set(shipped.map(entry => entry.date))]);
  expect([...dates].sort().reverse()).toEqual(dates);
  expect(await page.locator('main').evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
});
