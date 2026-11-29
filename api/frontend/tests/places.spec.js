import { test, expect } from '@playwright/test';

test('place, date, and semantic search remain intersected', async ({ page }) => {
  await page.route('**/photos/api/categories', route => route.fulfill({ json: { items: [{ id: 9999, name: 'No matching photos' }] } }));
  await page.goto('/photos/#places');
  await page.getByRole('button', { name: 'Open state Illinois, United States' }).click();
  await page.getByRole('button', { name: 'Open city Springfield, United States' }).click();
  const toolbar = page.locator('.grid-toolbar');
  await toolbar.getByRole('button', { name: 'All dates' }).click();
  const picker = page.getByRole('dialog', { name: 'Date range' });
  await picker.getByLabel('Start date').fill('2024-12-01');
  await picker.getByLabel('End date').fill('2024-12-02');
  await picker.getByRole('button', { name: 'Apply' }).click();
  await expect(toolbar).toContainText('1 photos');
  const search = page.getByRole('textbox', { name: 'Search photos' });
  await search.fill('sunny');
  await search.press('Enter');
  await expect(toolbar).toContainText('1 matches');
  await expect(page.locator('.photo-tile img[alt="Photo 1"]')).toBeVisible();
  await expect(page.getByRole('navigation', { name: 'Recent pages' }).getByRole('button')).toHaveText([
    'Illinois, United States', 'Springfield, Illinois, United States', 'Springfield, Illinois, United States · 2024-12-01 – 2024-12-02']);
  await page.getByRole('button', { name: 'Return to Springfield, Illinois, United States · 2024-12-01 – 2024-12-02' }).click();
  await expect(toolbar).toContainText('1 photos');
  await page.goForward();
  await expect(toolbar).toContainText('1 matches');
  await toolbar.getByRole('button', { name: 'Filters', exact: true }).click();
  const filters = page.getByRole('dialog', { name: 'Photo filters' });
  await expect(filters.getByLabel('State or region').locator('option:checked')).toHaveText('Illinois, United States');
  await expect(filters.getByRole('combobox', { name: 'City', exact: true }).locator('option:checked')).toHaveText('Springfield');
  await filters.getByLabel('Category').selectOption({ label: 'No matching photos' });
  await filters.getByRole('button', { name: 'Apply' }).click();
  await expect(toolbar).toContainText('0 matches');
  const direct = await page.context().newPage();
  await direct.goto(page.url());
  await expect(direct.getByRole('navigation', { name: 'Recent pages' })).toHaveCount(0);
  await expect(direct.getByRole('textbox', { name: 'Search photos' })).toHaveValue('sunny');
  await expect(direct.locator('.grid-toolbar')).toContainText('0 matches');
  await direct.locator('.grid-toolbar').getByRole('button', { name: 'Filters', exact: true }).click();
  const restored = direct.getByRole('dialog', { name: 'Photo filters' });
  await expect(restored.getByLabel('Category').locator('option:checked')).toHaveText('Category 9999');
  await direct.close();
});

test('phone place filters go from a state to a city or back to all places', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/photos/#library');
  const toolbar = page.locator('.grid-toolbar');
  const open = () => toolbar.getByRole('button', { name: 'Filters', exact: true }).click();
  const dialog = page.getByRole('dialog', { name: 'Photo filters' });
  const state = dialog.getByLabel('State or region');
  const city = dialog.getByRole('combobox', { name: 'City', exact: true });
  const apply = dialog.getByRole('button', { name: 'Apply' });
  await open();
  await expect(city).toHaveCount(0);
  await state.selectOption({ label: 'Illinois, United States' });
  await expect(city.locator('option')).toHaveText(['All cities', 'Chicago', 'Springfield', 'Unknown city']);
  await expect(dialog).toBeInViewport({ ratio: 1 });
  await expect(apply).toBeInViewport({ ratio: 1 });
  await apply.click();
  await expect(toolbar).toContainText('5 photos');
  await open();
  await city.selectOption({ label: 'Unknown city' });
  await apply.click();
  await expect(toolbar).toContainText('2 photos');
  await expect(page.locator('.photo-tile img[alt="Photo 4"]')).toBeVisible();
  await page.reload();
  await open();
  await expect(city.locator('option:checked')).toHaveText('Unknown city');
  await state.selectOption({ label: 'Unknown state or region, United States' });
  await expect(city.locator('option:checked')).toHaveText('All cities');
  await apply.click();
  await expect(toolbar).toContainText('2 photos');
  await expect(page.locator('.photo-tile img[alt="Photo 8"]')).toBeVisible();
  await open();
  await state.selectOption({ label: 'All places' });
  await apply.click();
  await expect(toolbar).toContainText('240 photos');
});

test('a partial location link keeps its wildcard country when reopened and applied', async ({ page }) => {
  await page.goto('/photos/#library?region=Illinois');
  const toolbar = page.locator('.grid-toolbar');
  await expect(toolbar).toContainText('6 photos');
  await toolbar.getByRole('button', { name: 'Filters', exact: true }).click();
  const dialog = page.getByRole('dialog', { name: 'Photo filters' });
  await expect(dialog.getByLabel('State or region').locator('option:checked')).toHaveText('Illinois, All countries');
  await dialog.getByRole('combobox', { name: 'City', exact: true }).selectOption({ label: 'Toronto' });
  await dialog.getByRole('button', { name: 'Apply' }).click();
  await expect(toolbar).toContainText('1 photos');
  await expect(page.locator('.photo-tile img[alt="Photo 7"]')).toBeVisible();
});

test('Places drills down from states to cities and back', async ({ page }) => {
  await page.goto('/photos/#places');
  const state = page.locator('.collection-card').filter({
    has: page.getByRole('button', { name: 'Open state Illinois, United States' }),
  });
  await expect(state).toContainText('5 photographs');
  await expect(page.getByRole('heading', { name: 'Chicago', exact: true })).toHaveCount(0);
  await state.getByRole('button').click();

  await expect(page.getByRole('heading', { name: 'Illinois, United States', level: 1 })).toBeVisible();
  await expect(page.locator('.collection-info h3')).toHaveText(['Chicago', 'Springfield', 'Unknown city']);
  const city = page.locator('.collection-card').filter({
    has: page.getByRole('button', { name: 'Open city Springfield, United States' }),
  });
  await expect(city).toContainText('2 photographs');
  await city.getByRole('button').click();
  await expect(page.getByRole('heading', { name: 'Springfield, Illinois, United States' })).toBeVisible();
  await expect(page.locator('.grid-toolbar')).toContainText('2 photos');
  await expect(page.locator('.photo-tile img')).toHaveCount(2);
  await expect(page.locator('.photo-tile img[alt="Photo 1"]')).toBeVisible();
  await expect(page.locator('.photo-tile img[alt="Photo 3"]')).toBeVisible();
  await page.locator('.photo-tile').filter({ has: page.locator('img[alt="Photo 1"]') }).locator('.photo-open').click();
  const metadata = page.locator('.metadata');
  await expect(metadata.getByRole('link', { name: 'GeoNames' })).toHaveAttribute('href', 'https://www.geonames.org/');
  await expect(metadata.getByRole('link', { name: 'CC BY 4.0' })).toHaveAttribute('href', 'https://creativecommons.org/licenses/by/4.0/');
  await page.keyboard.press('Escape');
  await expect(page.getByRole('dialog')).toHaveCount(0);

  await page.goBack();
  await expect(page.getByRole('heading', { name: 'Illinois, United States', level: 1 })).toBeVisible();
  await page.goBack();
  await expect(page.getByRole('heading', { name: 'Places', level: 1 })).toBeVisible();
  await page.goForward();
  await expect(page.getByRole('heading', { name: 'Illinois, United States', level: 1 })).toBeVisible();
  await page.goForward();
  await expect(page.getByRole('heading', { name: 'Springfield, Illinois, United States' })).toBeVisible();
  await page.reload();
  await expect(page.locator('.grid-toolbar')).toContainText('2 photos');
  await expect(page.locator('.photo-tile img[alt="Photo 3"]')).toBeVisible();

  await page.getByRole('button', { name: 'Return to Illinois, United States' }).click();
  await page.getByRole('button', { name: 'Open city Unknown city, United States' }).click();
  await expect(page.locator('.grid-toolbar')).toContainText('2 photos');
  await expect(page.locator('.photo-tile img[alt="Photo 4"]')).toBeVisible();
  await expect(page.locator('.photo-tile img[alt="Photo 5"]')).toBeVisible();
  await page.locator('.photo-tile .photo-open').first().click();
  await page.getByRole('dialog', { name: 'Photograph viewer' }).getByRole('button', { name: 'Keep', exact: true }).click();
  await expect(page.getByRole('dialog')).toHaveCount(0);
  await page.getByRole('button', { name: 'Return to Illinois, United States' }).click();
  await expect(page.getByRole('heading', { name: 'Illinois, United States', level: 1 })).toBeVisible();
  await page.getByRole('button', { name: 'Return to Places' }).click();
  await expect(page.getByRole('heading', { name: 'Places', level: 1 })).toBeVisible();
});

test('Places keeps duplicate names and missing location components separate on mobile', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/photos/#places');
  await page.getByRole('button', { name: 'Open state Illinois, Canada' }).click();
  await expect(page.getByRole('heading', { name: 'Toronto' })).toBeVisible();
  await expect(page.getByRole('heading', { name: 'Springfield' })).toHaveCount(0);
  await page.getByRole('button', { name: 'Return to Places' }).click();
  await page.getByRole('button', { name: 'Open state Missouri, United States' }).click();
  await page.getByRole('button', { name: 'Open city Springfield, United States' }).click();
  await expect(page.locator('.grid-toolbar')).toContainText('1 photos');
  await expect(page.locator('.photo-tile img[alt="Photo 6"]')).toBeVisible();

  await page.getByRole('button', { name: 'Return to Places' }).click();
  await page.getByRole('button', { name: 'Open state Unknown state or region, United States' }).click();
  await page.getByRole('button', { name: 'Open city Paris, United States' }).click();
  await expect(page.locator('.grid-toolbar')).toContainText('2 photos');
  await expect(page.locator('.photo-tile img[alt="Photo 8"]')).toBeVisible();
  await expect(page.locator('.photo-tile img[alt="Photo 9"]')).toBeVisible();

  await page.getByRole('button', { name: 'Return to Places' }).click();
  await page.getByRole('button', { name: 'Open state Texas, Unknown country' }).click();
  await page.getByRole('button', { name: 'Open city Austin, Unknown country' }).click();
  await expect(page.locator('.grid-toolbar')).toContainText('2 photos');
  await expect(page.locator('.photo-tile img[alt="Photo 10"]')).toBeVisible();
  await expect(page.locator('.photo-tile img[alt="Photo 11"]')).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth)).toBe(false);
});
