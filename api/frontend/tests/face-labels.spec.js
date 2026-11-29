import { test, expect } from '@playwright/test';

async function faceFixture(page, width = 1280) {
  const response = await page.request.get('/photos/api/photos/1');
  const detail = await response.json();
  detail.faces = [{ id: 1, photo_id: 1, person_id: 1, name: `Alex ${width}` }];
  const saves = [];
  await page.route('**/photos/api/photos?*', route => route.fulfill({ json: { items: [detail], total: 1 } }));
  await page.route('**/photos/api/photos/1', route => route.fulfill({ json: detail }));
  await page.route('**/photos/api/faces/1/people', route => route.fulfill({ json: { items: [
    { person_id: 1, name: `Alex ${width}` }, { person_id: 2, name: `Taylor ${width}` },
  ] } }));
  await page.route('**/photos/api/faces/1/label', route => {
    const body = route.request().postDataJSON();
    saves.push(body);
    const name = body.person_id === 1 ? `Alex ${width}` : body.person_id === 2 ? `Taylor ${width}` : null;
    detail.faces[0] = { ...detail.faces[0], person_id: body.person_id, name, unnamed_cluster_id: null };
    return route.fulfill({ json: detail.faces[0] });
  });
  return saves;
}

for (const width of [1280, 390]) {
  test(`photo face relabeling saves a person or Unknown in two taps at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    const saves = await faceFixture(page, width);
    await page.goto('/photos/');
    await page.getByRole('button', { name: 'Open photo from' }).first().click();
    const viewer = page.getByRole('dialog', { name: 'Photograph viewer', exact: true });
    const face = viewer.getByRole('button', { name: `Change person: Alex ${width}`, exact: true });
    await expect(face).toHaveText(`Alex ${width}`);
    await face.click();
    const picker = page.getByRole('dialog', { name: 'Choose a person', exact: true });
    await picker.getByRole('button', { name: `Taylor ${width}`, exact: true }).click();
    await expect(viewer.getByRole('button', { name: `Change person: Taylor ${width}`, exact: true })).toBeVisible();
    await expect(viewer.getByRole('button', { name: `Change person: Taylor ${width}`, exact: true })).toBeFocused();
    await expect(picker).toHaveCount(0);
    expect(saves).toEqual([{ person_id: 2, picker_prior_person_id: 1 }]);

    await viewer.getByRole('button', { name: `Change person: Taylor ${width}`, exact: true }).click();
    await picker.getByRole('button', { name: 'Unknown Not a known person', exact: true }).click();
    await expect(viewer.getByRole('button', { name: 'Change person: Unknown', exact: true })).toBeVisible();
    await expect(viewer.getByRole('status')).toContainText('Saved: Unknown');
    expect(saves).toEqual([{ person_id: 2, picker_prior_person_id: 1 }, { person_id: null, picker_prior_person_id: 2 }]);
    expect(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth)).toBe(false);
    await viewer.getByRole('button', { name: 'Change person: Unknown', exact: true }).click();
    await picker.getByRole('searchbox', { name: 'Search people' }).fill(`Alex ${width}`);
    await expect(picker.getByRole('button', { name: `Taylor ${width}`, exact: true })).toHaveCount(0);
    await picker.getByRole('searchbox', { name: 'Search people' }).press('Escape');
    await expect(picker).toHaveCount(0);
    await expect(viewer).toBeVisible();
    await expect(viewer.getByRole('button', { name: 'Change person: Unknown', exact: true })).toBeFocused();
  });
}

test('a person missed by face detection can be added and removed from the photo', async ({ page }) => {
  const response = await page.request.get('/photos/api/photos/1');
  const detail = await response.json();
  detail.faces = [];
  detail.people = [];
  const requests = [];
  const sam = { person_id: 3, name: 'Sam', cover_face_id: null };
  await page.route('**/photos/api/photos?*', route => route.fulfill({ json: { items: [detail], total: 1 } }));
  await page.route('**/photos/api/photos/1', route => route.fulfill({ json: detail }));
  await page.route('**/photos/api/photos/1/people**', route => {
    const request = route.request();
    if (request.method() === 'GET') return route.fulfill({ json: { items: [sam, { person_id: 4, name: 'Robin' }] } });
    requests.push([request.method(), request.url().split('/api')[1], request.postDataJSON()]);
    return route.fulfill({ status: request.method() === 'POST' ? 201 : 200, json: { items: request.method() === 'POST' ? [sam] : [] } });
  });
  await page.goto('/photos/');
  await page.getByRole('button', { name: 'Open photo from' }).first().click();
  const viewer = page.getByRole('dialog', { name: 'Photograph viewer', exact: true });
  await expect(viewer.getByText('No faces detected yet.')).toBeVisible();
  await viewer.getByRole('button', { name: 'Add person', exact: true }).click();
  const picker = page.getByRole('dialog', { name: 'Add a person', exact: true });
  await expect(picker.getByRole('button', { name: 'Unknown Not a known person' })).toHaveCount(0);
  await picker.getByRole('button', { name: 'Sam', exact: true }).click();
  await expect(picker).toHaveCount(0);
  await expect(viewer.getByText('No faces detected yet.')).toHaveCount(0);
  await expect(viewer.getByRole('status').filter({ hasText: 'Added: Sam' })).toBeVisible();
  await viewer.getByRole('button', { name: 'Add person', exact: true }).click();
  await expect(picker.getByRole('button', { name: 'Sam', exact: true })).toHaveCount(0);
  await expect(picker.getByRole('button', { name: 'Robin', exact: true })).toBeVisible();
  await picker.getByRole('button', { name: 'Cancel' }).click();
  await viewer.getByRole('button', { name: 'Remove Sam from this photo', exact: true }).click();
  await expect(viewer.getByRole('button', { name: 'Remove Sam from this photo' })).toHaveCount(0);
  expect(requests).toEqual([['POST', '/photos/1/people', { person_id: 3 }], ['DELETE', '/photos/1/people/3', null]]);
});

test('a manual tag stays accessible when a matching face appears or is corrected', async ({ page }) => {
  const response = await page.request.get('/photos/api/photos/1');
  const detail = await response.json();
  const sam = { person_id: 3, name: 'Sam', cover_face_id: null };
  detail.faces = [{ id: 1, photo_id: 1, person_id: 3, name: 'Sam' }];
  detail.people = [sam];
  const robin = { person_id: 4, name: 'Robin', cover_face_id: null };
  await page.route('**/photos/api/photos?*', route => route.fulfill({ json: { items: [detail], total: 1 } }));
  await page.route('**/photos/api/photos/1', route => route.fulfill({ json: detail }));
  await page.route('**/photos/api/faces/1/people', route => route.fulfill({ json: { items: [robin] } }));
  await page.route('**/photos/api/faces/1/label', route => {
    detail.faces[0] = { ...detail.faces[0], person_id: robin.person_id, name: robin.name };
    return route.fulfill({ json: detail.faces[0] });
  });
  await page.route('**/photos/api/photos/1/people/3', route => route.fulfill({ json: { items: [] } }));
  await page.goto('/photos/');
  await page.getByRole('button', { name: 'Open photo from' }).first().click();
  const viewer = page.getByRole('dialog', { name: 'Photograph viewer', exact: true });
  await expect(viewer.getByText('Also tagged manually')).toBeVisible();
  await viewer.getByRole('button', { name: 'Change person: Sam', exact: true }).click();
  const picker = page.getByRole('dialog', { name: 'Choose a person', exact: true });
  await picker.getByRole('button', { name: 'Robin', exact: true }).click();
  await expect(viewer.getByRole('button', { name: 'Change person: Robin', exact: true })).toBeVisible();
  await expect(viewer.getByText('Sam').last()).toBeVisible();
  await expect(viewer.getByText('Added manually')).toBeVisible();
  await viewer.getByRole('button', { name: 'Remove Sam from this photo', exact: true }).click();
  await expect(viewer.getByText('Added manually')).toHaveCount(0);
  await expect(viewer.getByRole('button', { name: 'Change person: Robin', exact: true })).toBeVisible();
});

test('a failed face correction stays open and can be retried without losing the label', async ({ page }) => {
  await faceFixture(page);
  await page.goto('/photos/');
  await page.getByRole('button', { name: 'Open photo from' }).first().click();
  const viewer = page.getByRole('dialog', { name: 'Photograph viewer', exact: true });
  const face = viewer.locator('.face-label');
  const original = await face.getAttribute('aria-label');
  await face.click();
  const picker = page.getByRole('dialog', { name: 'Choose a person', exact: true });
  await page.route('**/photos/api/faces/1/label', route => route.fulfill({ status: 503, json: { detail: 'Please retry' } }), { times: 1 });
  await picker.getByRole('button', { name: 'Unknown Not a known person', exact: true }).click();
  await expect(picker.getByRole('alert')).toHaveText('Please retry');
  await expect(face).toHaveAttribute('aria-label', original);
  await picker.getByRole('button', { name: 'Unknown Not a known person', exact: true }).click();
  await expect(picker).toHaveCount(0);
  await expect(face).toHaveAttribute('aria-label', 'Change person: Unknown');
});

for (const stale of [false, true]) {
  test(`editing a second face after ${stale ? 'stale' : 'matching'} photo context on a phone`, async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 740 });
    const detail = await (await page.request.get('/photos/api/photos/1')).json();
    const token = 'a'.repeat(64), saves = [];
    detail.photo_face_token = token;
    detail.faces = [{ id: 1, person_id: 1, name: 'Alex' }, { id: 2, person_id: null, name: null }];
    await page.route('**/photos/api/photos?*', r => r.fulfill({ json: { items: [detail], total: 1 } }));
    await page.route('**/photos/api/photos/1', r => r.fulfill({ json: detail }));
    await page.route('**/photos/api/faces/*/people', r => r.fulfill({ json: { items: [{ person_id: 2, name: 'Taylor' }] } }));
    await page.route('**/photos/api/faces/*/label', r => {
      const body = r.request().postDataJSON(); saves.push(body);
      return r.fulfill({ json: { name: body.person_id ? 'Taylor' : null, person_id: body.person_id,
        ...(saves.length === 1 ? stale ? { photo_context_changed: true } : { other_faces_confirmed: 1 } : {}) } });
    });
    await page.goto('/photos/');
    await page.getByRole('button', { name: 'Open photo from' }).first().click();
    const viewer = page.getByRole('dialog', { name: 'Photograph viewer', exact: true });
    await expect(viewer.getByText(/confirms the other automatic names and Unknowns/)).toBeVisible();
    await viewer.getByRole('button', { name: 'Change person: Alex', exact: true }).click();
    await page.getByRole('button', { name: 'Taylor', exact: true }).click();
    await expect(viewer.getByRole('status').filter({ hasText: stale ? 'Only this face was saved' : '1 other face confirmed' })).toBeVisible();
    await viewer.getByRole('button', { name: 'Change person: Unknown', exact: true }).click();
    await page.getByRole('button', { name: 'Taylor', exact: true }).click();
    await expect(viewer.getByRole('button', { name: 'Change person: Taylor', exact: true })).toHaveCount(2);
    expect(saves).toEqual([{ person_id: 2, picker_prior_person_id: 1, photo_face_token: token },
      { person_id: 2, picker_prior_person_id: null }]);
  });
}
