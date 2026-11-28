import { test, expect } from '@playwright/test';

test.use({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });

test('reviewing unnamed faces on a phone offers every exit and never repeats an answer', async ({ page }) => {
  const people = [{ person_id: 1, name: 'Alex' }, { person_id: 2, name: 'Blair' }];
  const pending = new Set([31, 32, 33, 34, 35, 36]);
  const offered = id => ({ face_id: id, person_id: 1, photo_id: 1, name: 'Alex',
    proposal_key: String(id).padStart(64, '0'), thumbnail_url: `/photos/media/thumb/${'1'.padStart(64, '0')}/256` });
  const answers = [];
  await page.route('**/photos/api/contributions', route => route.fulfill({ json: {
    tasks: { face_proposals: pending.size }, progress: {}, window_days: 7,
  } }));
  await page.route('**/photos/api/people?named_only=true', route => route.fulfill({ json: { items: people } }));
  await page.route('**/photos/media/face/*', route => route.fulfill({ contentType: 'image/svg+xml',
    body: '<svg xmlns="http://www.w3.org/2000/svg" width="160" height="160"><circle cx="80" cy="80" r="60" fill="teal"/></svg>' }));
  await page.route('**/photos/api/face-proposals/queue', route =>
    route.fulfill({ json: { enabled: true, eligible: pending.size, items: [...pending].map(offered) } }));
  await page.route('**/photos/api/face-proposals/*/exposed', route => route.fulfill({ status: 204 }));
  await page.route('**/photos/api/face-proposals/*/answer', route => {
    const body = route.request().postDataJSON();
    const id = Number(route.request().url().split('/').at(-2));
    expect(body.proposal_key).toBe(offered(id).proposal_key);
    expect(pending.delete(id)).toBe(true);
    answers.push(body);
    return route.fulfill({ json: { response: body.response } });
  });
  await page.goto('/photos/#contribute');
  await page.getByRole('button', { name: 'Review suggested names' }).click();
  await expect(page).toHaveURL(/#face-proposals$/);
  const controls = ['Yes, Alex', 'Not Alex · leave unnamed', 'No, not anyone named', "Can't tell", 'Skip', 'Save'];
  const button = name => page.getByRole('button', { name, exact: true });
  await expect(page.getByRole('img', { name: 'Face to check' })).toBeInViewport({ ratio: 1 });
  for (const name of controls) await expect(button(name)).toBeInViewport({ ratio: 1 });
  await expect(page.getByRole('combobox', { name: 'Who is this?' })).toBeInViewport({ ratio: 1 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await button('Yes, Alex').click();
  await page.getByRole('combobox', { name: 'Who is this?' }).selectOption('2');
  await button('Save').click();
  await button('Not Alex · leave unnamed').click();
  await button('No, not anyone named').click();
  await button("Can't tell").click();
  await button('Skip').click();
  await expect(page.getByText('No more face name suggestions. Thank you.')).toBeVisible();
  expect(answers.map(a => a.response)).toEqual(['yes', 'no_other', 'not_this_person', 'no_unknown', 'unsure', 'skipped']);
  expect(answers[1].person_id).toBe(2);
  await page.reload();
  await expect(page.getByText('No face name suggestions to review.')).toBeVisible();
  await page.getByRole('button', { name: 'Return to Help improve' }).click();
  await expect(page.getByRole('button', { name: 'Review suggested names' })).toHaveCount(0);
});
