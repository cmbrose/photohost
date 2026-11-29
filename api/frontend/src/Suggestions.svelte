<script>
  import { onMount, tick } from 'svelte';
  import Icon from './Icon.svelte';
  import { cutoverWindowMs, isGatewayFailure } from './cutover.js';
  export let request;
  export let navigate;
  export let id = null;
  export let contextPage = null;
  export let obscured = false;

  const pageNames = {
    library: 'Timeline', people: 'People', places: 'Places', categories: 'Categories',
    albums: 'Albums', memories: 'Memories', triage: 'Triage', contribute: 'Help improve', changelog: 'Changelog', sources: 'Sources',
    status: 'Status', settings: 'Settings', 'face-backlog': 'Unknown face backlog', 'additional-groups': 'Additional face groups',
    'face-check': 'Check face matches', 'face-proposals': 'Identify unnamed faces', 'blind-faces': 'Blind face review', 'duplicate-preview': 'Review duplicates',
  };
  const states = {
    received: ['Received', 'Saved; waiting for the agent.'],
    reply_received: ['Reply received', 'Your answer is saved. The agent will review it next.'],
    routing: ['Routing', 'The router is finding the right owner.'],
    waiting_owner: ['Waiting on owner', 'Delivery was accepted; work has not been acknowledged yet.'],
    working: ['Working', 'The assigned owner is working on this request.'],
    needs_you: ['Needs you', 'Answer the question, choose an alternative, or close the request.'],
    blocked: ['Blocked', 'More information or an external change is needed. You can request a safe retry.'],
    ready_for_main: ['Ready for main', 'A candidate is ready for the deployment owner. It is not live yet.'],
    awaiting_verification: ['Awaiting verification', 'Deployment or the requested behavior still needs verification.'],
    completed: ['Completed', 'The outcome is recorded below. Reopen with details to request more work.'],
    not_planned: ['Not planned', 'See the explanation below. You can reopen with details.'],
    duplicate: ['Duplicate', 'See the related work described below. You can reopen with details.'],
    closed: ['Closed', 'Closed by you. History is kept; reopening requires details.'],
    withdrawn: ['Withdrawn', 'Stop requested. Already running work or deployed changes cannot be undone here.'],
  };
  const terminalStates = new Set(['completed', 'not_planned', 'duplicate', 'closed', 'withdrawn']);
  const filters = [['active', 'Active'], ['needs_you', 'Needs you'], ['closed', 'Closed'], ['all', 'All']];
  const draftKey = `photohost:suggestions:draft:${id || 'new'}`;
  const listKey = 'photohost:suggestions:list';
  let storageError = '';
  function readStorage(key) {
    try {
      const value = JSON.parse(sessionStorage.getItem(key) || '{}');
      return value && typeof value === 'object' ? value : {};
    }
    catch { storageError = 'Draft storage is unavailable. Keep this page open and copy your text before leaving.'; return {}; }
  }
  const saved = readStorage(draftKey);
  const savedList = readStorage(listKey);
  let text = typeof saved.text === 'string' ? saved.text : '';
  let draftTitle = typeof saved.title === 'string' ? saved.title : '';
  let selectedContext = (saved.text || saved.title || saved.composing || saved.pending) && Object.hasOwn(pageNames, saved.context_page) ? saved.context_page
    : Object.hasOwn(pageNames, contextPage) ? contextPage : null;
  let includeContext = !!saved.includeContext;
  let pending = saved.pending || null;
  let composing = !!(saved.composing || pending);
  let view = filters.some(([key]) => key === savedList.view) ? savedList.view : 'active';
  let unreadOnly = !!savedList.unread;
  let items = [];
  let listCursor = null;
  let listPages = 1;
  let listLoaded = false;
  let suggestion = null;
  let events = [];
  let olderCursor = null;
  let router = null;
  let loading = false;
  let loadingOlder = false;
  let busy = false;
  let stale = false;
  let loadError = '';
  let mutationError = '';
  let readError = '';
  let notice = '';
  let newReplies = false;
  let wrapper;
  let historyNode;
  let textarea;
  let alive = false;
  let requestVersion = 0;
  let readController;
  let pollTimer;
  let readTimer;
  let pollDelay = 15000;
  let markingRead = false;
  const startsSeen = new Set();
  const endsSeen = new Set();
  const seen = new Set();

  $: terminal = suggestion && terminalStates.has(suggestion.status);
  $: needsYou = suggestion?.status === 'needs_you';
  $: locked = busy || !!pending;
  $: validText = !!text.trim() && text.length <= 16000;
  $: state = states[suggestion?.status] || ['Suggestion', ''];
  $: hiddenUnread = suggestion && olderCursor !== null && events.length && suggestion.read_through < events[0].id;
  $: currentQuestion = needsYou ? events.find(event => event.id === suggestion.question_id) : null;
  $: if (alive && !obscured) tick().then(scanRead);

  function persistDraft() {
    try {
      sessionStorage.setItem(draftKey, JSON.stringify({
        text, title: draftTitle, context_page: selectedContext, includeContext, composing, pending,
      }));
      storageError = '';
      return true;
    } catch {
      storageError = 'Draft storage is unavailable. Copy your text before leaving. Sending is paused so an uncertain request cannot be lost.';
      return false;
    }
  }
  function discardDraft() {
    if (busy || pending) return;
    text = ''; draftTitle = ''; includeContext = false; composing = false;
    mutationError = ''; notice = 'Draft discarded.';
    persistDraft();
  }
  async function openComposer() {
    composing = true; persistDraft();
    await tick();
    textarea?.focus();
  }
  function requestKey() {
    // getRandomValues is also available on trusted LAN HTTP, unlike randomUUID.
    const bytes = new Uint8Array(20);
    globalThis.crypto.getRandomValues(bytes);
    return Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
  }
  function date(value) { return value ? new Date(value).toLocaleString() : 'Not yet'; }
  function statusName(value) { return states[value]?.[0] || 'Awaiting update'; }
  function isAtBottom() {
    return !historyNode || historyNode.scrollHeight - historyNode.scrollTop - historyNode.clientHeight < 35;
  }
  function mergeEvents(incoming) {
    return [...new Map([...events, ...incoming].map(event => [event.id, event])).values()].sort((a, b) => a.id - b.id);
  }
  async function displayDetail(data, { initial = false, older = false, manual = false, sent = false } = {}) {
    const atBottom = isAtBottom();
    const scrollTop = historyNode?.scrollTop || 0;
    const height = historyNode?.scrollHeight || 0;
    const last = events.at(-1)?.id || 0;
    if (!sent && !manual && suggestion && data.suggestion.revision !== suggestion.revision && text.trim() && !pending) {
      stale = true;
      mutationError = 'This conversation changed while you were writing. Refresh and review the latest question before sending. Your draft is preserved.';
    }
    if (!suggestion || data.suggestion.revision >= suggestion.revision) {
      suggestion = { ...data.suggestion, read_through: Math.max(suggestion?.read_through || 0, data.suggestion.read_through) };
    }
    if (initial || older || data.next_cursor === null || data.events[0]?.id < events[0]?.id) olderCursor = data.next_cursor;
    router = data.router;
    events = mergeEvents(data.events);
    if (manual) { stale = false; if (!pending) mutationError = ''; }
    await tick();
    if (!alive || !historyNode) return;
    if (older) historyNode.scrollTop = scrollTop + historyNode.scrollHeight - height;
    else if (initial || sent || (atBottom && events.at(-1)?.id > last)) jumpLatest();
    else if (events.at(-1)?.id > last) newReplies = true;
    scanRead();
  }
  function jumpLatest() {
    if (historyNode) historyNode.scrollTop = historyNode.scrollHeight;
    newReplies = false;
    scanRead();
  }
  function schedulePoll(retry = false) {
    clearTimeout(pollTimer);
    if (alive && !document.hidden) pollTimer = setTimeout(() => load({ retry }), retry ? cutoverWindowMs : pollDelay);
  }
  function cancelReads() {
    requestVersion++;
    readController?.abort();
    loading = false; loadingOlder = false;
  }
  async function load({ manual = false, more = false, retry = false } = {}) {
    if (!alive || document.hidden || busy || loading || loadingOlder) { schedulePoll(); return; }
    const version = ++requestVersion;
    readController?.abort();
    readController = new AbortController();
    const options = { signal: readController.signal };
    // Background polls already have their own bounded retry; don't stack the two budgets.
    const retryCutover = manual || more || !(listLoaded || suggestion);
    const read = path => request(path, options, retryCutover);
    let retryPoll = false;
    loading = true;
    try {
      if (id) {
        const initial = !suggestion;
        const data = await read(`/suggestions/${id}?limit=50`);
        // A long gap between polls can span several pages. Fill the gap before
        // merging, so a read cursor never jumps over events we did not fetch.
        // Keep an outstanding question visible even behind newer status events.
        const previousLast = events.at(-1)?.id;
        const question = data.suggestion.status === 'needs_you' ? data.suggestion.question_id : null;
        const target = previousLast ? Math.min(previousLast, question || previousLast) : question;
        let cursor = data.next_cursor;
        let batch = data.events;
        while (target && cursor !== null && batch.length && batch[0].id > target) {
          const older = await read(`/suggestions/${id}?before=${cursor}&limit=50`);
          batch = older.events;
          data.events = [...batch, ...data.events];
          cursor = older.next_cursor;
        }
        data.next_cursor = cursor;
        if (version !== requestVersion || !alive || document.hidden) return;
        await displayDetail(data, { initial, manual });
      } else {
        let cursor = more ? listCursor : null;
        const count = more ? 1 : listPages;
        let loaded = more ? [...items] : [];
        let data;
        for (let index = 0; index < count; index++) {
          const query = new URLSearchParams({ view, unread: String(unreadOnly), limit: '25' });
          if (cursor !== null) query.set('after', cursor);
          data = await read(`/suggestions?${query}`);
          loaded.push(...data.items);
          cursor = data.next_cursor;
          if (cursor === null) break;
        }
        if (version !== requestVersion || !alive || document.hidden) return;
        items = [...new Map(loaded.map(item => [item.id, item])).values()];
        listCursor = cursor; router = data.router; listLoaded = true;
        if (more) listPages++;
      }
      loadError = ''; pollDelay = 15000;
    } catch (e) {
      if (version === requestVersion && alive && e.name !== 'AbortError') {
        retryPoll = !manual && !more && !retry && (listLoaded || !!suggestion) && isGatewayFailure(e.status);
        if (!retryPoll) {
          loadError = `Could not refresh: ${e.message}. Existing conversations and drafts are kept. Automatic refresh will retry more slowly.`;
          pollDelay = Math.min(pollDelay * 2, 120000);
        }
      }
    } finally {
      if (version === requestVersion) { loading = false; schedulePoll(retryPoll); }
    }
  }
  async function loadOlder() {
    if (olderCursor === null || loading || loadingOlder || busy) return;
    const version = ++requestVersion;
    readController = new AbortController();
    loadingOlder = true;
    try {
      const data = await request(`/suggestions/${id}?before=${olderCursor}&limit=50`, { signal: readController.signal });
      if (alive && version === requestVersion && !document.hidden) {
        await displayDetail(data, { older: true });
        loadError = '';
      }
    } catch (e) {
      if (alive && version === requestVersion && e.name !== 'AbortError') loadError = `Earlier messages could not be loaded: ${e.message}. Loaded history is kept.`;
    } finally {
      if (version === requestVersion) { loadingOlder = false; schedulePoll(); }
    }
  }
  function changeFilter() {
    cancelReads();
    items = []; listCursor = null; listPages = 1; listLoaded = false; loadError = '';
    try { sessionStorage.setItem(listKey, JSON.stringify({ view, unread: unreadOnly })); } catch { /* Draft storage has its own visible error. */ }
    load();
  }

  function scanRead() {
    if (!alive || obscured || document.hidden || !historyNode || !wrapper || !suggestion) return;
    const bounds = historyNode.getBoundingClientRect();
    const outer = wrapper.getBoundingClientRect();
    const top = Math.max(0, bounds.top, outer.top);
    const bottom = Math.min(window.innerHeight, bounds.bottom, outer.bottom);
    if (bottom <= top) return;
    for (const node of historyNode.querySelectorAll('[data-event-id]')) {
      const rect = node.getBoundingClientRect();
      const eventId = Number(node.dataset.eventId);
      if (rect.top >= top && rect.top < bottom) startsSeen.add(eventId);
      if (rect.bottom > top && rect.bottom <= bottom) endsSeen.add(eventId);
      if (startsSeen.has(eventId) && endsSeen.has(eventId)) seen.add(eventId);
    }
    clearTimeout(readTimer);
    readTimer = setTimeout(markDisplayedRead, 300);
  }
  async function markDisplayedRead() {
    if (!alive || obscured || document.hidden || !suggestion || markingRead || hiddenUnread) return;
    let through = suggestion.read_through;
    for (const event of events) {
      if (event.id <= through) continue;
      if (!seen.has(event.id)) break;
      through = event.id;
    }
    if (through <= suggestion.read_through) return;
    markingRead = true;
    try {
      const data = await request(`/suggestions/${id}/read`, { method: 'POST', body: { through_event_id: through } });
      if (alive) {
        suggestion = { ...suggestion, read_through: Math.max(suggestion.read_through, data.read_through) };
        readError = '';
      }
    } catch (e) {
      if (alive) readError = `Read receipt was not confirmed: ${e.message}. Unread messages are kept.`;
    } finally { markingRead = false; }
  }
  async function send(kind) {
    if (busy || pending || stale) return;
    if (['create', 'message', 'reopen'].includes(kind) && !validText) {
      mutationError = 'Write a message of 1–16,000 characters; spaces alone are not a message.';
      textarea?.focus();
      return;
    }
    let body;
    try {
      body = { request_key: requestKey() };
    } catch {
      mutationError = 'This browser cannot generate a safe request key. Nothing was sent; your draft is preserved.';
      return;
    }
    if (kind === 'create') {
      body.text = text;
      if (draftTitle.trim()) body.title = draftTitle;
      if (includeContext && Object.hasOwn(pageNames, selectedContext)) body.context_page = selectedContext;
    } else {
      body.expected_revision = suggestion.revision;
      if (kind === 'message' || kind === 'reopen') body.text = text;
      if (kind !== 'message') body.action = kind;
      if ((kind === 'message' && needsYou) || ['answer_use_judgment', 'answer_unknown'].includes(kind)) body.question_id = suggestion.question_id;
    }
    pending = { kind, path: kind === 'create' ? '/suggestions' : `/suggestions/${id}/${kind === 'message' ? 'messages' : 'actions'}`, body };
    if (!persistDraft()) { pending = null; return; }
    await retryPending();
  }
  async function retryPending() {
    if (!pending || busy) return;
    cancelReads(); clearTimeout(pollTimer);
    busy = true; mutationError = ''; notice = '';
    const operation = pending;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 30000);
    try {
      const data = await request(operation.path, { method: 'POST', body: operation.body, signal: controller.signal });
      pending = null;
      if (['create', 'message', 'reopen'].includes(operation.kind)) text = '';
      if (operation.kind === 'create') { composing = false; draftTitle = ''; includeContext = false; }
      // A response may arrive after navigation. Only settle this exact stored
      // operation; never overwrite a draft edited by a newer mounted page.
      const current = readStorage(draftKey);
      if (current.pending?.body.request_key === operation.body.request_key) persistDraft();
      if (!alive) return;
      stale = false;
      if (operation.kind === 'create') {
        navigate('suggestions', { id: String(data.suggestion.id) });
      } else {
        notice = operation.kind === 'request_retry' ? 'Retry requested. The agent will reconcile first; uncertain work will not be duplicated.'
          : operation.kind === 'withdraw' ? 'Withdrawn; stop requested. Running work may still finish.'
          : operation.kind === 'close' ? 'Request closed. History is kept.'
          : 'Saved. The agent will review your update.';
        await displayDetail(data, { sent: true });
      }
    } catch (e) {
      const knownRefusal = [400, 401, 403, 404, 409, 422].includes(e.status);
      if (knownRefusal) {
        pending = null;
        const current = readStorage(draftKey);
        if (current.pending?.body.request_key === operation.body.request_key) persistDraft();
      }
      if (alive) {
        stale = e.status === 409;
        mutationError = knownRefusal
          ? `${e.message}. Your draft is preserved.${stale ? ' Refresh and review the latest conversation before sending again.' : ''}`
          : 'Save not confirmed. The original request is preserved and locked. Retry the original request to find out whether it was saved; do not submit a second copy.';
      }
    } finally {
      clearTimeout(timeout);
      busy = false;
      if (alive) schedulePoll();
    }
  }
  onMount(() => {
    alive = true;
    const visibility = () => {
      if (document.hidden) { clearTimeout(pollTimer); clearTimeout(readTimer); cancelReads(); }
      else { load(); scanRead(); }
    };
    const focus = () => { if (!document.hidden) { load(); scanRead(); } };
    document.addEventListener('visibilitychange', visibility);
    window.addEventListener('focus', focus);
    load();
    return () => {
      alive = false; cancelReads(); clearTimeout(pollTimer); clearTimeout(readTimer);
      document.removeEventListener('visibilitychange', visibility);
      window.removeEventListener('focus', focus);
    };
  });
</script>

<div class="settings-content suggestion-page" bind:this={wrapper} on:scroll={scanRead}>
  <div class="suggestion-toolbar">
    {#if id}
      <a class="button subtle" href="#suggestions" on:click|preventDefault={() => navigate('suggestions')}><Icon name="back" size={17}/>All suggestions</a>
    {:else}
      <button class="button primary" on:click={openComposer}>{text || pending ? 'Resume draft' : 'New suggestion'}</button>
    {/if}
    {#if busy}<span class="draft-note" role="status">Saving…</span>{/if}
    <button class="button subtle" disabled={loading || busy || loadingOlder} on:click={() => load({ manual: true })}>Refresh</button>
  </div>
  {#if storageError}<p class="suggestion-error" role="alert">{storageError}</p>{/if}
  {#if loadError}<p class="suggestion-error" role="alert">{loadError}</p>{/if}
  {#if mutationError}<p class="suggestion-error" role="alert">{mutationError}</p>{/if}
  {#if pending && !busy}
    <section class="pending-request" aria-label="Unconfirmed request">
      <p>An original request is awaiting confirmation. Its content and request key will stay unchanged on retry.</p>
      <button class="button primary" on:click={retryPending}>Retry original request</button>
    </section>
  {/if}
  {#if notice}<p class="suggestion-notice" role="status">{notice}</p>{/if}

  {#if !id}
    {#if composing}
      <form class="panel new-suggestion" aria-label="New suggestion" on:submit|preventDefault={() => send('create')}>
        <h2>What would you like to improve?</h2>
        <p>Text is saved privately in PhotoHost and processed by the configured Copilot agents. Do not include passwords or other secrets.</p>
        <label for="suggestion-text">Your suggestion</label>
        <textarea id="suggestion-text" bind:this={textarea} bind:value={text} on:input={event => { text = event.currentTarget.value; persistDraft(); }} readonly={locked} maxlength="16000" rows="4" required></textarea>
        <details>
          <summary>Optional title and page link</summary>
          <label for="suggestion-title">Title (optional)</label>
          <input id="suggestion-title" bind:value={draftTitle} on:input={event => { draftTitle = event.currentTarget.value; persistDraft(); }} readonly={locked} maxlength="160"/>
          {#if selectedContext}
            <label class="check-label"><input type="checkbox" bind:checked={includeContext} on:change={event => { includeContext = event.currentTarget.checked; persistDraft(); }} disabled={locked}/>Include {pageNames[selectedContext]} page</label>
            <p>Only the page name is included: #{selectedContext}. No searches, filters, photo details, or names.</p>
          {:else}<p>No page is attached. Enter from an app page to optionally include its name.</p>{/if}
        </details>
        <div class="suggestion-toolbar">
          <button class="button primary" disabled={locked || !validText} type="submit">Submit suggestion</button>
          <button class="button subtle" type="button" on:click={() => { composing = false; persistDraft(); }}>Back to list</button>
          <button class="button subtle" type="button" disabled={locked} on:click={discardDraft}>Discard draft</button>
        </div>
        <p class="draft-note">Draft kept in this tab until submitted or discarded. {text.length.toLocaleString()}/16,000 characters.</p>
      </form>
    {/if}
    <div class="list-filters" aria-label="Suggestion filters">
      {#each filters as [key, label]}
        <button class="button" class:primary={view === key} aria-pressed={view === key} on:click={() => { view = key; changeFilter(); }}>{label}</button>
      {/each}
      <label class="check-label"><input type="checkbox" bind:checked={unreadOnly} on:change={event => { unreadOnly = event.currentTarget.checked; changeFilter(); }}/>Unread only</label>
    </div>
    {#if loading && !listLoaded}<p role="status">Loading suggestions…</p>{/if}
    {#each items as item (item.id)}
      <a class="panel suggestion-card" href={`#suggestions?id=${item.id}`} on:click|preventDefault={() => navigate('suggestions', { id: String(item.id) })}>
        <h2>{item.title || `Suggestion ${item.id}`}</h2>
        <div class="card-state"><strong>{statusName(item.status)}</strong>{#if item.unread}<span class="unread-badge">Unread</span>{/if}</div>
        <p>{item.owner_name || 'Awaiting an owner'} · Updated {date(item.updated_at || item.created_at)}</p>
        {#if item.next_action && !terminalStates.has(item.status)}<p>{item.next_action}</p>{/if}
      </a>
    {:else}
      {#if listLoaded && !loadError}<p class="list-empty">{unreadOnly ? 'No unread suggestions in this view.' : view === 'needs_you' ? 'No questions are waiting for you.' : view === 'closed' ? 'No closed suggestions yet.' : 'No suggestions in this view yet.'}</p>{/if}
    {/each}
    {#if listCursor !== null}<button class="button subtle" disabled={loading} on:click={() => load({ more: true })}>Load more suggestions</button>{/if}
  {:else if suggestion}
    <section class="panel conversation-status" aria-label="Conversation status">
      <h2>{suggestion.title || `Suggestion ${id}`}</h2>
      <p><strong>{state[0]}</strong>{#if suggestion.owner_name} · {suggestion.owner_name}{/if}</p>
      <p>{terminal ? state[1] : suggestion.next_action || state[1]}</p>
      {#if !terminal && router?.state === 'not_connected'}<p>Agent processing is not connected yet. Saved requests will wait.</p>
      {:else if !terminal && router?.state === 'delayed'}<p>Agent processing is delayed. Your conversation is saved.</p>{/if}
    </section>
    {#if newReplies}<button class="button primary" on:click={jumpLatest}>New replies · Jump to latest</button>{/if}
    <!-- svelte-ignore a11y_no_noninteractive_tabindex (The scrollable transcript needs keyboard focus for reading history.) -->
    <section class="thread-history" aria-label="Conversation history" tabindex="0" bind:this={historyNode} on:scroll={scanRead}>
      {#if olderCursor !== null}<button class="button subtle older" disabled={loading || loadingOlder || busy} on:click={loadOlder}>{loadingOlder ? 'Loading earlier messages…' : 'Load earlier messages'}</button>{/if}
      {#each events as event (event.id)}
        <article data-event-id={event.id} class:owner-message={event.actor === 'owner'}>
          <header><strong>{event.actor === 'owner' ? 'You' : event.actor === 'agent' ? 'Agent' : 'PhotoHost'}</strong><time datetime={event.created_at}>{date(event.created_at)}</time></header>
          <p class="event-body">{event.body || event.kind.replaceAll('_', ' ')}</p>
        </article>
      {/each}
    </section>
    <form class="reply-composer" aria-label={terminal ? 'Reopen conversation' : 'Reply to conversation'} on:submit|preventDefault={() => send(terminal ? 'reopen' : 'message')}>
      {#if currentQuestion && currentQuestion.id !== events.at(-1)?.id}
        <div class="current-question"><strong>Current question</strong><p>{currentQuestion.body}</p></div>
      {/if}
      <label for="suggestion-reply">{terminal ? 'What would you like reconsidered?' : needsYou ? 'Your answer to the current question' : 'Add a reply'}</label>
      <textarea id="suggestion-reply" bind:this={textarea} bind:value={text} on:input={event => { text = event.currentTarget.value; persistDraft(); }} readonly={locked} maxlength="16000" rows="2" required></textarea>
      <div class="answer-grid">
        <button class="button primary" type="submit" disabled={locked || stale || !validText}>{terminal ? 'Reopen with details' : needsYou ? 'Send answer' : 'Send reply'}</button>
        {#if !terminal}<button class="button subtle" type="button" disabled={locked || stale} on:click={() => send('close')}>Close request</button>{/if}
        {#if needsYou}
          <button class="button subtle" type="button" disabled={locked || stale} on:click={() => send('answer_use_judgment')}>Use your judgment</button>
          <button class="button subtle" type="button" disabled={locked || stale} on:click={() => send('answer_unknown')}>I don't know</button>
        {/if}
      </div>
      {#if terminal}<p>Reopening explicitly starts a new request for reconsideration. Previous history stays intact.</p>{/if}
      <p class="draft-note">Unsent text is kept in this tab. {text.length.toLocaleString()}/16,000 characters.</p>
    </form>
    {#if readError}
      <div class="suggestion-error" role="alert"><p>{readError}</p><button class="button subtle" on:click={markDisplayedRead}>Retry read receipt</button></div>
    {/if}
    {#if hiddenUnread}<p class="draft-note">Earlier messages are still unread. Load and view earlier messages to advance the read receipt.</p>{/if}
    <details class="request-details">
      <summary>Processing and request details</summary>
      <p>{state[1]}</p>
      <p>Created {date(suggestion.created_at)} · Updated {date(suggestion.updated_at || suggestion.created_at)}</p>
      {#if suggestion.next_check_at}<p>Next check: {date(suggestion.next_check_at)}</p>{/if}
      {#if Object.hasOwn(pageNames, suggestion.context_page)}
        <a class="button subtle" href={`#${suggestion.context_page}`} on:click|preventDefault={() => navigate(suggestion.context_page)}>Related page: {pageNames[suggestion.context_page]}</a>
      {/if}
      {#if Number.isSafeInteger(suggestion.duplicate_of) && suggestion.duplicate_of > 0}
        <a class="button subtle" href={`#suggestions?id=${suggestion.duplicate_of}`} on:click|preventDefault={() => navigate('suggestions', { id: String(suggestion.duplicate_of) })}>Related suggestion #{suggestion.duplicate_of}</a>
      {/if}
      {#if suggestion.result_kind}<p>Outcome: {suggestion.result_kind.replaceAll('_', ' ')}</p>{/if}
      {#if suggestion.handoff_commit}<p>Candidate commit: <code>{suggestion.handoff_commit}</code> (not proof of deployment)</p>{/if}
      {#if suggestion.deployed_commit}<p>Recorded deployment: <code>{suggestion.deployed_commit}</code></p>{/if}
      <div class="suggestion-toolbar">
        {#if !terminal}
          {#if !needsYou}<button class="button subtle" disabled={locked || stale} on:click={() => send('request_retry')}>Request retry</button>{/if}
          <button class="button subtle" disabled={locked || stale} on:click={() => send('withdraw')}>Withdraw request</button>
        {/if}
        {#if text}<button class="button subtle" disabled={locked} on:click={discardDraft}>Discard draft</button>{/if}
      </div>
      {#if !terminal}<p>Withdrawal stops queued work and requests a stop for work in progress. It cannot forcibly stop a running command or undo changes already made.</p>{/if}
    </details>
  {:else if loading}<p role="status">Loading conversation…</p>{/if}
  {#if router}
    <p class="router-status">Agent processing: {router.state === 'not_connected' ? 'Not connected yet' : router.state === 'delayed' ? 'Delayed' : 'Connected'}.
      Last actual run: {date(router.last_run_at)}. Saved requests wait while the agent or host is unavailable.</p>
  {/if}
</div>

<style>
  .suggestion-page { flex: 1; gap: 12px; color: #292e28; }
  .suggestion-page p { line-height: 1.5; }
  .suggestion-toolbar, .card-state { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
  .suggestion-toolbar > :last-child { margin-left: auto; }
  .suggestion-page .button { min-height: 44px; min-width: 44px; font-size: 14px; white-space: normal; overflow-wrap: anywhere; text-decoration: none; }
  .suggestion-page label { display: block; font-weight: 600; }
  .suggestion-page input:not([type=checkbox]), textarea { width: 100%; font: 16px/1.45 system-ui, sans-serif; border: 1px solid #85917e; border-radius: 7px; padding: 9px; color: #292e28; background: white; }
  textarea { resize: vertical; min-height: 64px; max-height: 35dvh; display: block; }
  textarea:focus-visible, summary:focus-visible, .thread-history:focus-visible { outline: 2px solid #466448; outline-offset: 2px; }
  .suggestion-page .check-label { display: flex; align-items: center; gap: 9px; min-height: 44px; font-weight: 500; }
  .check-label input { width: 20px; height: 20px; flex-shrink: 0; }
  .suggestion-page summary { min-height: 44px; padding: 12px 0; cursor: pointer; color: #384f39; }
  .new-suggestion { display: grid; gap: 10px; }
  .new-suggestion > p { margin: 0; max-width: none; }
  .new-suggestion details p { margin-top: 8px; font-size: 13px; }
  .new-suggestion details input:not([type=checkbox]) { margin-top: 8px; }
  .list-filters { display: flex; flex-wrap: wrap; gap: 6px; }
  .list-filters .button { flex: 1; padding: 8px; }
  .list-filters .check-label { flex-basis: 100%; }
  .suggestion-card { display: block; text-decoration: none; color: #292e28; }
  .suggestion-card h2, .conversation-status h2 { overflow-wrap: anywhere; }
  .suggestion-card p { overflow-wrap: anywhere; }
  .card-state { margin-top: 10px; }
  .unread-badge { background: #e0ead8; color: #30472e; padding: 3px 8px; border-radius: 5px; font-size: 12px; font-weight: 600; }
  .list-empty { padding: 16px 0; }
  .conversation-status { padding: 12px; }
  .conversation-status p { margin-top: 5px; font-size: 13px; overflow-wrap: anywhere; }
  .thread-history { height: clamp(100px, 22dvh, 260px); min-height: 100px; flex-shrink: 0; overflow: auto; overscroll-behavior: contain; border: 1px solid #d8dfd1; border-radius: 8px; background: #f1f4ed; padding: 8px; overflow-anchor: none; }
  .thread-history article { padding: 9px; border-radius: 6px; background: white; margin-bottom: 8px; }
  .thread-history article:last-child { margin-bottom: 0; }
  .thread-history .owner-message { background: #e3ebdc; }
  .thread-history header { display: flex; flex-wrap: wrap; justify-content: space-between; column-gap: 8px; font-size: 12px; color: #42533b; margin-bottom: 5px; }
  .event-body { white-space: pre-wrap; overflow-wrap: anywhere; font-size: 14px; }
  .older { width: 100%; margin-bottom: 8px; }
  .reply-composer { display: grid; gap: 8px; flex-shrink: 0; }
  .current-question { border-left: 3px solid #466448; padding: 8px; background: #e3ebdc; }
  .current-question p { white-space: pre-wrap; overflow-wrap: anywhere; max-height: 22dvh; overflow: auto; }
  .answer-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
  .draft-note, .router-status, .reply-composer > p, .request-details p { font-size: 12px; color: #505e4e; overflow-wrap: anywhere; }
  .request-details .suggestion-toolbar { margin-top: 12px; }
  .request-details code { overflow-wrap: anywhere; }
  .suggestion-error, .pending-request { padding: 12px; background: #fcf1ec; border: 1px solid #e6baaa; color: #743d30; border-radius: 7px; overflow-wrap: anywhere; font-size: 14px; flex-shrink: 0; }
  .pending-request .button { margin-top: 8px; }
  .suggestion-notice { padding: 8px 12px; border-radius: 7px; background: #e3ebdc; color: #334b31; }
  @media (max-width:760px) {
    .suggestion-page { padding-bottom: max(20px, env(safe-area-inset-bottom)); }
    .new-suggestion, .suggestion-card { padding: 14px; }
    .new-suggestion .suggestion-toolbar { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); align-items: stretch; }
    .new-suggestion .suggestion-toolbar .button { margin-left: 0; padding: 8px; }
  }
  @media (max-height:600px) {
    .thread-history { height: 100px; }
    .reply-composer textarea { max-height: 110px; }
  }
</style>
