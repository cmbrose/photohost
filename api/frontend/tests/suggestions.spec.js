import { test, expect } from '@playwright/test';
import { textContrast } from './contrast.js';

test.use({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true });

const terminal = new Set(['closed', 'withdrawn', 'completed', 'not_planned', 'duplicate']);
const timestamp = '2026-11-23T12:00:00Z';
const router = { state: 'ready', last_run_at: timestamp };
const event = (id, body, actor = 'agent', kind = 'reply') => ({
  id, body, actor, kind, generation: 1, question_id: null, created_at: timestamp,
});
function conversation(id, status = 'working', title = `Suggestion ${id}`) {
  const question = status === 'needs_you';
  const events = [
    event(id * 100, `Please improve task ${id}.`, 'owner', 'submitted'),
    event(id * 100 + 1, question ? 'Should this apply to all albums?' : terminal.has(status) ? 'The outcome and explanation are recorded here.' : 'I am looking into this request.', 'agent', question ? 'question' : 'reply'),
  ];
  return { header: {
    id, title, context_page: null, created_at: timestamp, updated_at: timestamp,
    generation: 1, disposition: status === 'withdrawn' ? 'withdrawn' : status === 'closed' ? 'closed' : 'open',
    read_through: id * 100, revision: events.at(-1).id, unread: 1, status,
    owner_name: null, request_kind: 'implementation', next_action: null, next_check_at: null,
    question_id: question ? events.at(-1).id : null,
    result_kind: null, handoff_commit: null, gate_tree: null, deployed_commit: null,
  }, events };
}

async function mockSuggestions(page, initial = []) {
  const records = new Map(initial.map(record => [record.header.id, record]));
  const calls = [];
  const receipts = new Map();
  let sequence = Math.max(0, ...initial.flatMap(record => record.events.map(row => row.id))) + 1;
  const api = { records, calls, router, getFailure: false, refuseNext: null, loseNext: false, detailLimit: 50 };
  const header = record => ({
    ...record.header,
    unread: Number(record.events.some(row => row.actor !== 'owner' && row.id > record.header.read_through)),
  });
  function append(record, body, actor = 'owner', kind = 'message') {
    const row = { ...event(sequence++, body, actor, kind), generation: record.header.generation };
    record.events.push(row);
    record.header.revision = row.id;
    return row;
  }
  api.addReply = (id, body, status = 'working') => {
    const record = records.get(id);
    const row = append(record, body, 'agent', status === 'needs_you' ? 'question' : 'reply');
    record.header.status = status;
    record.header.question_id = status === 'needs_you' ? row.id : null;
    return row;
  };
  function detail(record, before = null) {
    const all = record.events.filter(row => before === null || row.id < before);
    const rows = all.slice(-api.detailLimit);
    return { suggestion: header(record), events: rows, next_cursor: all.length > rows.length ? rows[0].id : null, router: api.router };
  }
  await page.route('**/photos/api/suggestions**', async route => {
    const request = route.request();
    const url = new URL(request.url());
    const suffix = url.pathname.slice('/photos/api/suggestions'.length);
    const method = request.method();
    const payload = method === 'POST' ? request.postDataJSON() : null;
    calls.push({ method, suffix, query: Object.fromEntries(url.searchParams), payload });
    const refuse = (status, message) => route.fulfill({ status, json: { detail: message } });
    if (method === 'GET' && api.getFailure) return refuse(503, 'Fixture refresh unavailable');
    if (method === 'GET' && !suffix) {
      const view = url.searchParams.get('view');
      const after = Number(url.searchParams.get('after')) || Infinity;
      const limit = Number(url.searchParams.get('limit')) || 25;
      const rows = [...records.values()].map(header).filter(row => row.id < after
        && (view === 'all' || view === 'closed' ? view === 'all' || terminal.has(row.status)
          : view === 'needs_you' ? row.status === 'needs_you' : !terminal.has(row.status))
        && (url.searchParams.get('unread') !== 'true' || row.unread)).sort((a, b) => b.id - a.id);
      return route.fulfill({ json: { items: rows.slice(0, limit), next_cursor: rows.length > limit ? rows[limit - 1].id : null, router: api.router } });
    }
    const [, identifier, action] = /^\/(\d+)(?:\/(\w+))?$/.exec(suffix) || [];
    let record = records.get(Number(identifier));
    if (method === 'GET') {
      if (!record) return refuse(404, 'Suggestion not found');
      return route.fulfill({ json: detail(record, Number(url.searchParams.get('before')) || null) });
    }
    if (action === 'read') {
      record.header.read_through = Math.max(record.header.read_through, payload.through_event_id);
      return route.fulfill({ json: { read_through: record.header.read_through } });
    }
    if (api.refuseNext) {
      const status = api.refuseNext;
      api.refuseNext = null;
      return refuse(status, status === 409 ? 'This conversation changed. Refresh before sending' : 'Fixture refused this message');
    }
    if (receipts.has(payload.request_key)) {
      const previous = receipts.get(payload.request_key);
      if (JSON.stringify(previous.payload) !== JSON.stringify(payload)) return refuse(409, 'Request key content changed');
      return route.fulfill({ status: suffix ? 200 : 201, json: detail(records.get(previous.id)) });
    }
    if (!suffix) {
      const id = Math.max(0, ...records.keys()) + 1;
      record = conversation(id, 'received', payload.title || payload.text.split('\n')[0].slice(0, 160));
      record.events = [];
      record.header.read_through = 0;
      record.header.context_page = payload.context_page || null;
      records.set(id, record);
      append(record, payload.text, 'owner', 'submitted');
    } else {
      if (record.header.revision !== payload.expected_revision) return refuse(409, 'This conversation changed. Refresh before sending');
      const kind = action === 'messages' ? 'message' : payload.action;
      if (kind === 'reopen') {
        if (!terminal.has(record.header.status) || !payload.text?.trim()) return refuse(422, 'Explain what to reconsider');
        record.header.generation++;
        record.header.status = 'received';
        record.header.disposition = 'open';
      } else if (terminal.has(record.header.status)) return refuse(409, 'Reopen before replying');
      else if (kind === 'close' || kind === 'withdraw') {
        record.header.status = kind === 'close' ? 'closed' : 'withdrawn';
        record.header.disposition = record.header.status;
      } else if (record.header.status === 'needs_you' && kind !== 'request_retry') {
        if (payload.question_id !== record.header.question_id) return refuse(409, 'That question is no longer awaiting an answer');
        record.header.status = 'reply_received';
        record.header.question_id = null;
      } else if (record.header.status === 'blocked' && ['message', 'request_retry'].includes(kind)) {
        record.header.status = 'reply_received';
      }
      append(record, payload.text || ({
        answer_use_judgment: 'Use your judgment within the existing project rules.',
        answer_unknown: "I don't know. Please proceed where possible.",
        withdraw: 'Withdrawn; stop requested.', close: 'Closed by the owner.',
        request_retry: 'Please reconcile and retry where safe.',
      }[kind]), 'owner', kind);
    }
    receipts.set(payload.request_key, { payload, id: record.header.id });
    if (api.loseNext) { api.loseNext = false; return route.abort('failed'); }
    return route.fulfill({ status: suffix ? 200 : 201, json: detail(record) });
  });
  return api;
}

async function phoneFits(page) {
  for (const selector of ['main', '.suggestion-page', '.thread-history']) {
    const node = page.locator(selector);
    if (await node.count()) {
      expect(await node.evaluate(element => element.scrollWidth <= element.clientWidth + 1), selector).toBe(true);
    }
  }
}
async function target44(locator) {
  const box = await locator.boundingBox();
  expect(box.width).toBeGreaterThanOrEqual(44);
  expect(box.height).toBeGreaterThanOrEqual(44);
}
const writes = api => api.calls.filter(call => call.method === 'POST' && !call.suffix.endsWith('/read'));

for (const width of [390, 360]) {
  test(`new suggestion actions stay aligned and usable at ${width}px`, async ({ page }, testInfo) => {
    await page.setViewportSize({ width, height: 844 });
    const api = await mockSuggestions(page);
    await page.goto('/photos/#suggestions');
    await page.getByRole('button', { name: 'New suggestion', exact: true }).click();
    const form = page.getByRole('form', { name: 'New suggestion', exact: true });
    const input = page.getByLabel('Your suggestion', { exact: true });
    const submit = form.getByRole('button', { name: 'Submit suggestion', exact: true });
    const back = form.getByRole('button', { name: 'Back to list', exact: true });
    const discard = form.getByRole('button', { name: 'Discard draft', exact: true });
    await expect(submit).toBeDisabled();
    await input.fill('Make the suggestion buttons easier to use.');
    await submit.scrollIntoViewIfNeeded();
    const boxes = [];
    for (const button of [submit, back, discard]) {
      await expect(button).toBeInViewport({ ratio: 1 });
      await target44(button);
      boxes.push(await button.boundingBox());
    }
    const screenshot = testInfo.outputPath(`new-suggestion-${width}px.png`);
    await page.screenshot({ path: screenshot });
    await testInfo.attach(`new-suggestion-${width}px`, { path: screenshot, contentType: 'image/png' });
    for (const box of boxes) {
      expect(Math.abs(box.y - boxes[0].y)).toBeLessThanOrEqual(1);
      expect(box.x).toBeGreaterThanOrEqual(0);
      expect(box.x + box.width).toBeLessThanOrEqual(width);
    }
    await phoneFits(page);
    await back.click();
    await expect(form).toHaveCount(0);
    await page.getByRole('button', { name: 'Resume draft', exact: true }).click();
    await expect(input).toHaveValue('Make the suggestion buttons easier to use.');
    await discard.click();
    await expect(form).toHaveCount(0);
    expect(writes(api)).toHaveLength(0);
    await page.getByRole('button', { name: 'New suggestion', exact: true }).click();
    await expect(input).toHaveValue('');
    await input.fill('A fresh suggestion after discarding.');
    await submit.click();
    await expect(page).toHaveURL(/#suggestions\?id=1$/);
    await expect(page.locator('.event-body')).toHaveText('A fresh suggestion after discarding.');
    expect(writes(api)).toHaveLength(1);
  });
}

test('real HTTP submission persists escaped text, optional safe context, and direct navigation', async ({ page }) => {
  await page.addInitScript(() => Object.defineProperty(crypto, 'randomUUID', { value: undefined }));
  const posted = [];
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  await page.route('**/photos/api/suggestions', async route => {
    if (route.request().method() === 'POST') {
      posted.push(route.request().postDataJSON());
      await gate;
    }
    await route.continue();
  });
  await page.goto('/photos/#people');
  await page.getByRole('button', { name: 'Toggle navigation' }).click();
  await page.getByRole('navigation', { name: 'Library management' }).getByRole('button', { name: 'Suggestion box' }).click();
  await page.getByRole('button', { name: 'New suggestion', exact: true }).click();
  const text = `Browser suggestion ${Date.now()}\n<script>window.suggestionExecuted = true</script>\n**Keep this literal**`;
  await page.getByLabel('Your suggestion', { exact: true }).fill(text);
  await page.getByText('Optional title and page link', { exact: true }).click();
  await page.getByRole('checkbox', { name: 'Include People page' }).check();
  await page.getByRole('button', { name: 'Submit suggestion', exact: true }).click();
  try {
    await expect(page.getByRole('status').filter({ hasText: 'Saving…' })).toBeVisible();
    await expect(page.getByRole('alert')).toHaveCount(0);
    await expect(page.getByRole('region', { name: 'Unconfirmed request' })).toHaveCount(0);
  } finally { release(); }
  await expect(page).toHaveURL(/#suggestions\?id=\d+$/);
  await expect(page.getByRole('region', { name: 'Conversation status' })).toContainText('Received');
  await expect(page.locator('.event-body').first()).toHaveText(text);
  expect(await page.evaluate(() => window.suggestionExecuted)).toBeUndefined();
  expect(posted).toHaveLength(1);
  expect(posted[0]).toEqual({ text, context_page: 'people', request_key: expect.stringMatching(/^[A-Za-z0-9_-]{1,100}$/) });
  const id = new URLSearchParams(new URL(page.url()).hash.split('?')[1]).get('id');
  const stored = await (await page.request.get(`/photos/api/suggestions/${id}`)).json();
  expect(stored.events[0].body).toBe(text);
  expect(stored.suggestion.context_page).toBe('people');
  await page.reload();
  await expect(page.locator('.event-body').first()).toHaveText(text);
  await expect(page.getByRole('button', { name: 'All suggestions', exact: true })).toHaveCount(0);
  await page.getByRole('link', { name: 'All suggestions', exact: true }).click();
  await page.goBack();
  await expect(page).toHaveURL(new RegExp(`#suggestions\\?id=${id}$`));
  await expect(page.locator('.event-body').first()).toHaveText(text);
  await phoneFits(page);
  await page.getByRole('button', { name: 'Close request', exact: true }).click();
  await expect(page.getByRole('region', { name: 'Conversation status' })).toContainText('Closed');
});

test('real HTTP lost receipt survives reload and retries the identical saved submission once', async ({ page }) => {
  const payloads = [];
  let savedId;
  await page.route('**/photos/api/suggestions', async route => {
    if (route.request().method() !== 'POST') return route.continue();
    payloads.push(route.request().postDataJSON());
    const response = await route.fetch();
    savedId = (await response.json()).suggestion.id;
    if (payloads.length === 1) return route.abort('failed');
    return route.fulfill({ response });
  });
  await page.goto('/photos/#suggestions');
  await page.getByRole('button', { name: 'New suggestion', exact: true }).click();
  const text = `Uncertain browser receipt ${Date.now()}`;
  await page.getByLabel('Your suggestion', { exact: true }).fill(text);
  await page.getByRole('button', { name: 'Submit suggestion', exact: true }).evaluate(button => { button.click(); button.click(); });
  await expect(page.getByRole('alert')).toContainText('Save not confirmed');
  expect(payloads).toHaveLength(1);
  await expect(page.getByLabel('Your suggestion', { exact: true })).toHaveAttribute('readonly', '');
  await page.reload();
  await expect(page.getByLabel('Your suggestion', { exact: true })).toHaveValue(text);
  await page.getByRole('button', { name: 'Retry original request' }).click();
  await expect(page).toHaveURL(new RegExp(`#suggestions\\?id=${savedId}$`));
  expect(payloads).toHaveLength(2);
  expect(payloads[1]).toEqual(payloads[0]);
  const stored = await (await page.request.get(`/photos/api/suggestions/${savedId}`)).json();
  expect(stored.events.filter(row => row.kind === 'submitted')).toHaveLength(1);
  await page.getByRole('button', { name: 'Close request', exact: true }).click();
  await expect(page.getByRole('region', { name: 'Conversation status' })).toContainText('Closed');
});

// Enumerate legitimate exits independently of whatever buttons the UI happens to offer.
const requiredQuestionExits = [
  { label: 'Send answer', action: 'message', answer: 'Only albums I own.' },
  { label: 'Use your judgment', action: 'answer_use_judgment' },
  { label: "I don't know", action: 'answer_unknown' },
  { label: 'Close request', action: 'close' },
];
for (const outcome of requiredQuestionExits) {
  test(`needs-you exit: ${outcome.label} retires every answered question on phone and after reload`, async ({ page }, testInfo) => {
    const api = await mockSuggestions(page, [conversation(1, 'needs_you'), conversation(2, 'needs_you')]);
    await page.goto('/photos/#suggestions');
    await page.getByRole('button', { name: 'Needs you', exact: true }).click();
    for (const id of [2, 1]) {
      await page.getByRole('link', { name: new RegExp(`^Suggestion ${id}\\b`) }).click();
      await expect(page.getByRole('region', { name: 'Conversation history' })).toContainText('Should this apply');
      await expect(page.getByRole('button', { name: 'Request retry', exact: true })).toHaveCount(0);
      for (const required of requiredQuestionExits) {
        const button = page.getByRole('button', { name: required.label, exact: true });
        await expect(button).toBeInViewport({ ratio: 1 });
        await target44(button);
      }
      await phoneFits(page);
      if (outcome.answer) {
        await page.getByLabel('Your answer to the current question').fill(outcome.answer);
        if (id === 2) await testInfo.attach('needs-you-390px', { body: await page.screenshot(), contentType: 'image/png' });
      }
      await page.getByRole('button', { name: outcome.label, exact: true }).click();
      await expect(page.getByRole('region', { name: 'Conversation status' })).toContainText(outcome.action === 'close' ? 'Closed' : 'Reply received');
      const written = writes(api).at(-1);
      expect(written.payload.expected_revision).toBe(id * 100 + 1);
      if (outcome.action !== 'close') expect(written.payload.question_id).toBe(id * 100 + 1);
      if (outcome.answer) {
        expect(written.suffix).toBe(`/${id}/messages`);
        expect(written.payload.text).toBe(outcome.answer);
      } else expect(written.payload.action).toBe(outcome.action);
      await page.getByRole('link', { name: 'All suggestions', exact: true }).click();
      await expect(page.locator('.suggestion-card').filter({ hasText: `Suggestion ${id}` })).toHaveCount(0);
    }
    await page.getByRole('button', { name: 'Refresh', exact: true }).click();
    await page.reload();
    await expect(page.getByText('No questions are waiting for you.', { exact: true })).toBeVisible();
    expect(writes(api)).toHaveLength(2);
  });
}

test('every terminal result requires explicit reopen details and preserves its history', async ({ page }) => {
  const values = [...terminal];
  const api = await mockSuggestions(page, values.map((value, index) => conversation(index + 1, value)));
  for (let index = 0; index < values.length; index++) {
    const id = index + 1;
    await page.goto(`/photos/#suggestions?id=${id}`);
    await expect(page.getByRole('button', { name: 'Send reply' })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Reopen with details' })).toBeDisabled();
    await page.getByLabel('What would you like reconsidered?').fill(`Reconsider ${values[index]} because the requirement has changed.`);
    await page.getByRole('button', { name: 'Reopen with details' }).click();
    await expect(page.getByRole('region', { name: 'Conversation status' })).toContainText('Received');
    expect(api.records.get(id).header.generation).toBe(2);
    expect(api.records.get(id).events).toHaveLength(3);
    expect(writes(api).at(-1).payload).toMatchObject({ action: 'reopen', expected_revision: id * 100 + 1 });
    await page.reload();
    await expect(page.getByRole('button', { name: 'Send reply' })).toBeVisible();
  }
});

test('duplicate explanations link to the canonical same-app conversation and back', async ({ page }) => {
  const duplicate = conversation(2, 'duplicate');
  duplicate.header.duplicate_of = 1;
  await mockSuggestions(page, [conversation(1), duplicate]);
  await page.goto('/photos/#suggestions?id=2');
  await page.getByText('Processing and request details', { exact: true }).click();
  await page.getByRole('link', { name: 'Related suggestion #1', exact: true }).click();
  await expect(page).toHaveURL(/#suggestions\?id=1$/);
  await expect(page.getByRole('region', { name: 'Conversation status' })).toContainText('Working');
  await page.goBack();
  await expect(page.getByRole('region', { name: 'Conversation status' })).toContainText('Duplicate');
});

test('real HTTP reply, withdrawal, closed history and reopening survive reload', async ({ page, request }) => {
  const created = await (await request.post('/photos/api/suggestions', {
    data: { text: `Persistent lifecycle ${Date.now()}`, request_key: `lifecycle_${Date.now()}` },
  })).json();
  const id = created.suggestion.id;
  await page.goto(`/photos/#suggestions?id=${id}`);
  await page.getByLabel('Add a reply').fill('More context to retain.');
  await page.getByRole('button', { name: 'Send reply', exact: true }).click();
  await expect(page.getByLabel('Add a reply')).toHaveValue('');
  await page.getByText('Processing and request details', { exact: true }).click();
  await page.getByRole('button', { name: 'Withdraw request', exact: true }).click();
  await expect(page.getByRole('region', { name: 'Conversation status' })).toContainText('Withdrawn');
  await expect(page.getByRole('region', { name: 'Conversation status' })).toContainText('cannot be undone');
  await page.reload();
  await expect(page.getByRole('region', { name: 'Conversation status' })).toContainText('Withdrawn');
  const active = await (await request.get('/photos/api/suggestions?view=active&limit=100')).json();
  expect(active.items.some(item => item.id === id)).toBe(false);
  await page.getByRole('link', { name: 'All suggestions' }).click();
  await page.getByRole('button', { name: 'Closed', exact: true }).click();
  await page.getByRole('link', { name: new RegExp(`^${created.suggestion.title}`) }).click();
  await page.getByLabel('What would you like reconsidered?').fill('Please reconsider with this narrower scope.');
  await page.getByRole('button', { name: 'Reopen with details' }).click();
  await expect(page.getByRole('region', { name: 'Conversation status' })).toContainText('Received');
  const stored = await (await request.get(`/photos/api/suggestions/${id}`)).json();
  expect(stored.suggestion.generation).toBe(2);
  expect(stored.events.map(row => row.kind)).toEqual(['submitted', 'message', 'withdraw', 'reopen']);
  expect(stored.events[1].body).toBe('More context to retain.');
  await page.getByRole('button', { name: 'Close request', exact: true }).click();
  await expect(page.getByRole('region', { name: 'Conversation status' })).toContainText('Closed');
});

test('a stale question refusal preserves text until explicit refresh and uses the replacement question', async ({ page }) => {
  const api = await mockSuggestions(page, [conversation(1, 'needs_you')]);
  await page.goto('/photos/#suggestions?id=1');
  await page.getByLabel('Your answer to the current question').fill('Only the newest albums.');
  const replacement = api.addReply(1, 'Do you mean shared albums too?', 'needs_you');
  await page.getByRole('button', { name: 'Send answer', exact: true }).click();
  await expect(page.getByRole('alert')).toContainText('Refresh');
  await expect(page.getByLabel('Your answer to the current question')).toHaveValue('Only the newest albums.');
  await expect(page.getByRole('button', { name: 'Send answer', exact: true })).toBeDisabled();
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(page.getByRole('region', { name: 'Conversation history' })).toContainText(replacement.body);
  await expect(page.getByLabel('Your answer to the current question')).toHaveValue('Only the newest albums.');
  await page.getByRole('button', { name: 'Send answer', exact: true }).click();
  await expect(page.getByRole('region', { name: 'Conversation status' })).toContainText('Reply received');
  const sent = writes(api);
  expect(sent).toHaveLength(2);
  expect(sent[1].payload.question_id).toBe(replacement.id);
  expect(sent[1].payload.request_key).not.toBe(sent[0].payload.request_key);
});

test('an outstanding question behind newer status pages is shown next to its answer controls', async ({ page }) => {
  const record = conversation(1, 'needs_you');
  record.events.push(...Array.from({ length: 5 }, (_, index) => event(102 + index, `Status update ${index}`, 'system')));
  record.header.revision = 106;
  const api = await mockSuggestions(page, [record]);
  api.detailLimit = 3;
  await page.goto('/photos/#suggestions?id=1');
  await expect(page.locator('.current-question')).toContainText('Should this apply to all albums?');
  await page.getByLabel('Your answer to the current question').fill('Yes, all albums.');
  await page.getByRole('button', { name: 'Send answer', exact: true }).click();
  await expect(page.getByRole('region', { name: 'Conversation status' })).toContainText('Reply received');
  expect(writes(api)[0].payload.question_id).toBe(101);
});

for (const kind of ['message', 'close']) {
  test(`uncertain ${kind} retries retain the exact payload and do not duplicate events`, async ({ page }) => {
    const api = await mockSuggestions(page, [conversation(1, 'needs_you')]);
    await page.goto('/photos/#suggestions?id=1');
    await page.getByLabel('Your answer to the current question').fill('My answer must not disappear.');
    api.loseNext = true;
    await page.getByRole('button', { name: kind === 'message' ? 'Send answer' : 'Close request', exact: true }).click();
    await expect(page.getByRole('alert')).toContainText('Save not confirmed');
    await page.reload();
    await page.getByRole('button', { name: 'Retry original request' }).click();
    await expect(page.getByRole('region', { name: 'Unconfirmed request' })).toHaveCount(0);
    const sent = writes(api);
    expect(sent).toHaveLength(2);
    expect(sent[1].payload).toEqual(sent[0].payload);
    expect(api.records.get(1).events).toHaveLength(3);
    if (kind === 'close') await expect(page.getByLabel('What would you like reconsidered?')).toHaveValue('My answer must not disappear.');
  });
}

test('the Changelog page can be attached to a suggestion', async ({ page }) => {
  const api = await mockSuggestions(page);
  await page.goto('/photos/#changelog');
  await page.getByRole('button', { name: 'Toggle navigation' }).click();
  await page.getByRole('navigation', { name: 'Library management' }).getByRole('button', { name: 'Suggestion box' }).click();
  await page.getByRole('button', { name: 'New suggestion', exact: true }).click();
  await page.getByLabel('Your suggestion', { exact: true }).fill('About the changelog.');
  await page.getByText('Optional title and page link', { exact: true }).click();
  await page.getByRole('checkbox', { name: 'Include Changelog page' }).check();
  await page.getByRole('button', { name: 'Submit suggestion' }).click();
  await expect(page).toHaveURL(/#suggestions\?id=1$/);
  expect(writes(api)[0].payload).toMatchObject({ context_page: 'changelog' });
  await page.getByText('Processing and request details', { exact: true }).click();
  await expect(page.getByRole('link', { name: 'Related page: Changelog' })).toBeVisible();
});

test('known validation errors allow edits with a new key; drafts survive navigation and build reload', async ({ page }) => {
  const api = await mockSuggestions(page);
  await page.goto('/photos/#contribute');
  await page.getByRole('link', { name: 'Suggestion box', exact: true }).click();
  await page.getByRole('button', { name: 'New suggestion', exact: true }).click();
  await page.getByLabel('Your suggestion', { exact: true }).fill('   ');
  await expect(page.getByRole('button', { name: 'Submit suggestion' })).toBeDisabled();
  await page.getByLabel('Your suggestion', { exact: true }).fill('Keep this draft.');
  await page.getByText('Optional title and page link', { exact: true }).click();
  await page.getByLabel('Title (optional)', { exact: true }).fill('An optional title');
  await page.getByRole('checkbox', { name: 'Include Help improve page' }).check();
  await page.goBack();
  await expect(page).toHaveURL(/#contribute$/);
  await page.goForward();
  await expect(page.getByLabel('Your suggestion', { exact: true })).toHaveValue('Keep this draft.');
  await page.reload();
  await expect(page.getByLabel('Your suggestion', { exact: true })).toHaveValue('Keep this draft.');
  api.refuseNext = 422;
  await page.getByRole('button', { name: 'Submit suggestion' }).click();
  await expect(page.getByRole('alert')).toContainText('Your draft is preserved');
  await page.getByLabel('Your suggestion', { exact: true }).fill('Keep this edited draft.');
  await page.getByRole('button', { name: 'Submit suggestion' }).click();
  await expect(page).toHaveURL(/#suggestions\?id=1$/);
  const sent = writes(api);
  expect(sent[1].payload.request_key).not.toBe(sent[0].payload.request_key);
  expect(sent[1].payload).toMatchObject({ text: 'Keep this edited draft.', title: 'An optional title', context_page: 'contribute' });
});

test('closed pagination and filter survive refresh, failure and a conversation round trip', async ({ page }) => {
  const api = await mockSuggestions(page, Array.from({ length: 30 }, (_, index) => conversation(index + 1, 'completed')));
  await page.goto('/photos/#suggestions');
  await page.getByRole('button', { name: 'Closed', exact: true }).click();
  await expect(page.locator('.suggestion-card')).toHaveCount(25);
  await page.getByRole('button', { name: 'Load more suggestions' }).click();
  await expect(page.locator('.suggestion-card')).toHaveCount(30);
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(page.locator('.suggestion-card')).toHaveCount(30);
  api.getFailure = true;
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(page.getByRole('alert')).toContainText('Existing conversations and drafts are kept');
  await expect(page.locator('.suggestion-card')).toHaveCount(30);
  api.getFailure = false;
  await page.getByRole('link', { name: /^Suggestion 30\b/ }).click();
  await page.getByRole('link', { name: 'All suggestions', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Closed', exact: true })).toHaveAttribute('aria-pressed', 'true');
  await expect(page.locator('.suggestion-card')).toHaveCount(25);
  await page.getByRole('checkbox', { name: 'Unread only' }).check();
  await page.reload();
  await expect(page.getByRole('checkbox', { name: 'Unread only' })).toBeChecked();
});

test('read receipts never skip older unloaded history and later replies stay unread until displayed', async ({ page }) => {
  const record = conversation(1);
  record.events = Array.from({ length: 6 }, (_, index) => event(100 + index, `History message ${index}`));
  record.header.revision = 105;
  record.header.read_through = 0;
  const api = await mockSuggestions(page, [record]);
  api.detailLimit = 3;
  await page.clock.install();
  await page.goto('/photos/#suggestions?id=1');
  await expect(page.locator('.thread-history article')).toHaveCount(3);
  await page.clock.runFor(500);
  expect(api.calls.filter(call => call.suffix === '/1/read')).toHaveLength(0);
  await expect(page.getByText('Earlier messages are still unread.', { exact: false })).toBeVisible();
  await page.getByRole('button', { name: 'Load earlier messages' }).click();
  await expect(page.locator('.thread-history article')).toHaveCount(6);
  for (const article of await page.locator('.thread-history article').all()) {
    await article.scrollIntoViewIfNeeded();
    await page.locator('.thread-history').dispatchEvent('scroll');
  }
  await page.clock.runFor(500);
  await expect.poll(() => record.header.read_through).toBe(105);
  await page.getByRole('link', { name: 'All suggestions' }).click();
  await page.getByRole('checkbox', { name: 'Unread only' }).check();
  await expect(page.locator('.suggestion-card')).toHaveCount(0);
  const reply = api.addReply(1, 'A later reply must be read separately.');
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(page.getByText('Unread', { exact: true })).toBeVisible();
  expect(record.header.read_through).toBe(105);
  await page.getByRole('link', { name: /^Suggestion 1\b/ }).click();
  await expect(page.getByRole('region', { name: 'Conversation history' })).toContainText(reply.body);
  await page.clock.runFor(500);
  await expect.poll(() => record.header.read_through).toBe(reply.id);
  await page.getByRole('button', { name: 'Toggle navigation' }).click();
  const covered = api.addReply(1, 'This reply arrived behind the open navigation drawer.');
  await page.clock.runFor(16000);
  await expect(page.locator('.thread-history')).toContainText(covered.body);
  expect(record.header.read_through).toBe(reply.id);
  await page.keyboard.press('Escape');
  await page.clock.runFor(500);
  await expect.poll(() => record.header.read_through).toBe(covered.id);
});

test('a background gateway failure keeps the conversation visible; a failed retry warns', async ({ page }) => {
  const api = await mockSuggestions(page, [conversation(1)]);
  await page.clock.install();
  await page.goto('/photos/#suggestions?id=1');
  const history = page.getByRole('region', { name: 'Conversation history' });
  await expect(history).toBeVisible();
  api.getFailure = true;
  const failedRead = () => page.waitForResponse(r => r.url().includes('/suggestions/1?') && r.status() === 503);
  const first = failedRead();
  await page.clock.runFor(16000);
  await first;
  await expect(page.getByRole('alert')).toHaveCount(0);
  await expect(history).toBeVisible();
  const retry = failedRead();
  await page.clock.runFor(7500);
  await retry;
  await expect(page.getByRole('alert')).toContainText('Could not refresh');
  api.getFailure = false;
  await page.clock.runFor(31000);
  await expect(page.getByRole('alert')).toHaveCount(0);
});

test('visible-route polling preserves typed answers, pauses when hidden, and stops after navigation', async ({ page }) => {
  const api = await mockSuggestions(page, [conversation(1, 'needs_you')]);
  await page.clock.install();
  await page.goto('/photos/#suggestions?id=1');
  await page.getByLabel('Your answer to the current question').fill('This is still my draft.');
  api.addReply(1, 'There is a revised question.', 'needs_you');
  await page.clock.runFor(16000);
  await expect(page.getByRole('alert')).toContainText('changed while you were writing');
  await expect(page.getByLabel('Your answer to the current question')).toHaveValue('This is still my draft.');
  await expect(page.getByRole('button', { name: 'Send answer' })).toBeDisabled();
  await page.evaluate(() => {
    Object.defineProperty(document, 'hidden', { configurable: true, get: () => window.fixtureHidden });
    window.fixtureHidden = true;
    document.dispatchEvent(new Event('visibilitychange'));
  });
  const count = api.calls.length;
  await page.clock.runFor(65000);
  expect(api.calls).toHaveLength(count);
  await page.evaluate(() => { window.fixtureHidden = false; document.dispatchEvent(new Event('visibilitychange')); });
  await expect.poll(() => api.calls.length).toBeGreaterThan(count);
  await page.getByRole('button', { name: 'Toggle navigation' }).click();
  await page.getByRole('navigation', { name: 'Main navigation' }).getByRole('button', { name: 'Timeline', exact: true }).click();
  await expect(page).toHaveURL(/#library$/);
  const stopped = api.calls.length;
  await page.clock.runFor(65000);
  expect(api.calls).toHaveLength(stopped);
});

test('phone keyboard-height layout wraps long text and retains reachable composer and errors', async ({ page }, testInfo) => {
  const record = conversation(1, 'blocked', 'LongTitle'.repeat(25));
  record.events[1].body = 'LongMessage'.repeat(200) + '\nhttps://example.invalid/' + 'path'.repeat(100);
  record.header.next_action = 'Provide details or request a retry when the external blocker is resolved.';
  const api = await mockSuggestions(page, [record]);
  api.router = { state: 'delayed', last_run_at: timestamp };
  await page.goto('/photos/#suggestions?id=1');
  await phoneFits(page);
  for (const copy of await page.locator('.conversation-status p, .event-body, .draft-note, .router-status').all()) {
    expect(await copy.evaluate(textContrast)).toBeGreaterThanOrEqual(4.5);
  }
  await page.getByText('Processing and request details', { exact: true }).click();
  await page.getByRole('button', { name: 'Request retry' }).click();
  await expect(page.getByRole('status')).toContainText('reconcile first');
  expect(writes(api).at(-1).payload.action).toBe('request_retry');
  await page.setViewportSize({ width: 390, height: 480 });
  await page.getByLabel('Add a reply').fill('Draft with the keyboard open.');
  api.refuseNext = 422;
  const send = page.getByRole('button', { name: 'Send reply' });
  await send.scrollIntoViewIfNeeded();
  await expect(send).toBeInViewport({ ratio: 1 });
  await target44(send);
  await send.click();
  await expect(page.getByRole('alert')).toContainText('preserved');
  await page.getByLabel('Add a reply').scrollIntoViewIfNeeded();
  await expect(page.getByLabel('Add a reply')).toHaveValue('Draft with the keyboard open.');
  await phoneFits(page);
  await testInfo.attach('keyboard-height-390px', { body: await page.screenshot(), contentType: 'image/png' });
});

test('empty, unavailable and unconnected states are distinct; only id restores from suggestion URLs', async ({ page }) => {
  const api = await mockSuggestions(page);
  api.getFailure = true;
  await page.goto('/photos/#suggestions');
  await expect(page.getByRole('alert')).toContainText('Could not refresh');
  await expect(page.getByText('No suggestions in this view yet.', { exact: true })).toHaveCount(0);
  api.getFailure = false;
  api.router = { state: 'not_connected', last_run_at: null };
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(page.getByText('No suggestions in this view yet.', { exact: true })).toBeVisible();
  await expect(page.locator('.router-status')).toContainText('Not connected yet');
  api.records.set(7, conversation(7, 'received'));
  await page.goto('/photos/#suggestions?id=7&q=private-name&person_id=88');
  await expect(page.getByRole('region', { name: 'Conversation status' })).toContainText('not connected yet');
  await expect(page.getByRole('textbox', { name: 'Search photos' })).toHaveValue('');
  await expect(page).toHaveURL(/#suggestions\?id=7$/);
  await expect(page.locator('.heading-actions')).not.toContainText('All suggestions');
  await page.reload();
  await expect(page.getByRole('region', { name: 'Conversation status' })).toContainText('Received');
  await page.evaluate(() => { location.hash = '#suggestions'; });
  await expect(page.getByRole('region', { name: 'Conversation status' })).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'New suggestion', exact: true })).toBeVisible();
});

test('leaving a loading conversation discards its late response without replacing the next route', async ({ page }) => {
  await mockSuggestions(page, [conversation(1), conversation(2, 'needs_you')]);
  let release;
  let started = false;
  let settled = false;
  await page.route('**/photos/api/suggestions/1?*', async route => {
    started = true;
    await new Promise(resolve => { release = resolve; });
    try { await route.fallback(); } finally { settled = true; }
  });
  await page.goto('/photos/#suggestions?id=1');
  await expect.poll(() => started).toBe(true);
  await expect(page.getByText('Loading conversation…', { exact: true })).toBeVisible();
  await page.getByRole('link', { name: 'All suggestions', exact: true }).click();
  await page.getByRole('link', { name: /^Suggestion 2\b/ }).click();
  await expect(page.getByRole('region', { name: 'Conversation status' })).toContainText('Needs you');
  release();
  await expect.poll(() => settled).toBe(true);
  await expect(page).toHaveURL(/#suggestions\?id=2$/);
  await expect(page.getByRole('region', { name: 'Conversation status' }).getByRole('heading')).toHaveText('Suggestion 2');
  await expect(page.getByLabel('Your answer to the current question')).toBeVisible();
});
