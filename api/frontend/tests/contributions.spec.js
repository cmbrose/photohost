import { test, expect } from '@playwright/test';

const data = (tasks = { conflicts: 2, faces: 80, triage: 7, duplicates: 3 }) => ({
  tasks, window_days: 7, progress: { faces_verified: 20, face_checks: 10, face_corrections: 2,
    triaged_photos: 4, duplicate_pairs: 3, category_reviews: 1 },
});

test('phone breadcrumbs follow in-page links and restart from the menu', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 667 });
  await page.route('**/photos/api/contributions', route => route.fulfill({ json: data() }));
  const trail = page.getByRole('navigation', { name: 'Recent pages' });
  const stops = trail.getByRole('button');
  const menu = async name => {
    await page.getByRole('button', { name: 'Toggle navigation' }).click();
    await page.locator('#site-navigation').getByRole('button', { name, exact: true }).click();
    await expect(page.locator('#site-navigation')).not.toHaveClass(/mobile-open/);
  };
  await page.goto('/photos/#duplicate-preview');
  await expect(page.getByRole('heading', { name: 'Review duplicates', level: 1 })).toBeVisible();
  await expect(trail).toHaveCount(0);
  await expect(page.getByText('Back to Triage')).toHaveCount(0);

  await menu('Timeline');
  await expect(page.getByRole('heading', { name: 'Timeline', level: 1 })).toBeVisible();
  await expect(trail).toHaveCount(0);
  await page.getByRole('link', { name: 'Help improve', exact: true }).click();
  await page.getByRole('button', { name: 'Review suggested junk' }).click();
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await page.getByRole('link', { name: 'Review duplicates' }).click();
  await page.reload();
  await expect(stops).toHaveText(['Timeline', 'Help improve', 'Triage']);
  await expect(trail.locator('[aria-current="page"]')).toHaveText('Review duplicates');
  for (const stop of await stops.all()) await expect(stop).toBeInViewport({ ratio: 1 });
  expect(await page.locator('main').evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);

  await trail.getByRole('button', { name: 'Return to Help improve' }).focus();
  await page.keyboard.press('Enter');
  await expect(page).toHaveURL(/#contribute$/);
  await expect(stops).toHaveText(['Timeline']);
  await page.goForward();
  await expect(page).toHaveURL(/#triage$/);
  await expect(stops).toHaveText(['Timeline', 'Help improve']);

  await menu('Triage');
  await expect(page).toHaveURL(/#triage$/);
  await expect(trail).toHaveCount(0);
  await menu('Help improve');
  await expect(trail).toHaveCount(0);
  await page.getByRole('button', { name: 'Review suggested junk' }).click();
  await expect(stops).toHaveText(['Help improve']);
  await page.goBack();
  await expect(page).toHaveURL(/#contribute$/);
  await expect(trail).toHaveCount(0);
  await page.goBack();
  await expect(page).toHaveURL(/#triage$/);
  await expect(trail).toHaveCount(0);
  await page.goBack();
  await expect(page).toHaveURL(/#contribute$/);
  await expect(stops).toHaveText(['Timeline']);
});

test('Help improve ranks urgent work, shows honest progress and deep links straight to conflicts', async ({ page }) => {
  await page.route('**/photos/api/contributions', route => route.fulfill({ json: data() }));
  await page.goto('/photos/#library');
  await page.getByRole('link', { name: 'Help improve', exact: true }).click();
  const sections = page.locator('.contributions section[aria-label]');
  await expect(sections.first()).toHaveAttribute('aria-label', 'Protect photos you wanted to keep');
  await expect(sections.nth(1)).toHaveAttribute('aria-label', 'Check automatic face names');
  await expect(page.getByRole('region', { name: 'Your contributions' })).toContainText('not proof');
  await page.getByRole('button', { name: 'Resolve junk conflicts' }).click();
  await expect(page).toHaveURL(/#duplicate-preview\?view=conflicts$/);
  await expect(page.getByRole('combobox', { name: 'Pair review filter' })).toHaveValue('conflicts');
  await page.reload();
  await expect(page.getByRole('combobox', { name: 'Pair review filter' })).toHaveValue('conflicts');
  await expect(page.getByText('Experimental evidence, not a calibrated probability.', { exact: false })).toBeHidden();
});

test('empty tasks disappear, and failed progress never looks like caught-up work', async ({ page }) => {
  await page.setViewportSize({ width: 360, height: 740 });
  let fail = false;
  await page.route('**/photos/api/contributions', route => route.fulfill(fail
    ? { status: 503, json: { detail: 'Progress unavailable' } }
    : { json: data({ faces: 4, conflicts: 0, triage: 0, duplicates: 0 }) }));
  await page.goto('/photos/#contribute');
  await expect(page.getByRole('button', { name: 'Check 10 faces' })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Resolve junk conflicts' })).toHaveCount(0);
  expect(await page.locator('main').evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
  fail = true;
  await page.reload();
  await expect(page.getByRole('alert')).toHaveText('Progress unavailable');
  await expect(page.getByRole('heading', { name: 'You are caught up' })).toHaveCount(0);
  fail = false;
  await page.route('**/photos/api/contributions', route => route.fulfill({
    json: data({ faces: 0, conflicts: 0, triage: 0, duplicates: 0 }),
  }));
  await page.reload();
  await expect(page.getByRole('heading', { name: 'You are caught up' })).toBeVisible();
});

test('routine confirmations move only triage ahead of face checks on a phone', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 667 });
  let routine = true, conflicts = 0;
  await page.route('**/photos/api/contributions', route => route.fulfill({ json: {
    ...data({ conflicts, faces: 90, triage: 6, duplicates: 2 }),
    ...(routine && { recent_routine_confirmations: 50 }),
  } }));
  await page.goto('/photos/#contribute');
  const sections = page.locator('.contributions section[aria-label]');
  await expect(sections.first()).toHaveAttribute('aria-label', 'Decide what is worth keeping');
  await expect(sections.first().getByRole('button', { name: 'Review suggested junk' })).toBeInViewport({ ratio: 1 });
  await expect(sections.nth(1)).toContainText('last 50 routine face checks');
  await expect(sections.nth(1).getByRole('button', { name: 'Check 10 faces' })).toBeVisible();
  await sections.first().getByRole('button').click();
  await expect(page).toHaveURL(/#triage$/);
  conflicts = 2;
  await page.goBack();
  await expect(sections.first()).toHaveAttribute('aria-label', 'Protect photos you wanted to keep');
  await expect(sections.nth(1)).toHaveAttribute('aria-label', 'Decide what is worth keeping');
  routine = false;
  await page.getByRole('button', { name: 'Refresh priorities' }).click();
  await expect(sections.nth(1)).toHaveAttribute('aria-label', 'Check automatic face names');
  await expect(page.getByText(/last 50 routine face checks/)).toHaveCount(0);
});
