<script>
  import { onMount, onDestroy, tick, afterUpdate } from 'svelte';
  import { mediaImage } from './mediaImage.js';
  import { isGatewayFailure } from './cutover.js';
  export let request;
  export let navigate;
  export let initialView = 'ready';
  export let reportReady;
  let items = [];
  let summary = [];
  let cursor = 0;
  let next = null;
  let history = [];
  let loading = false;
  let error = '';
  let saved = '';
  let current = null;
  let zoom = false;
  let flipped = false;
  let single = false;
  let firstPane;
  let secondPane;
  let reviewActions;
  let paneHeight = '';
  let syncing = false;
  let loaded = new Set();
  let view = ['ready', 'unreviewed', 'reviewed', 'conflicts', 'all'].includes(initialView) ? initialView : 'ready';
  let conflicts = 0;
  let pendingDecision = null;
  let conflictDone = 0;
  let conflictGoal = 0;
  let generation = 0;
  let prefetchedPage = null;
  let prefetchError = '';
  let summaryOpen = false;
  let summaryLoading = false;
  let summaryLoaded = false;
  let imagePrefetches = new Map();
  let destroyed = false;
  let pairTiming;
  let selectedPairs = 0;
  $: conflictComplete = view === 'conflicts' && conflictDone > 0
    && (conflictDone >= conflictGoal || (!loading && !items.length));
  const classes = { identical_pixels: 'Identical pixels', tone_recompression: 'Tone / recompression', uncertain: 'Uncertain / pending' };
  const labels = {
    exact_duplicate: 'Exact copy',
    redundant_near_duplicate: 'Redundant near-duplicate',
    keep_both: 'Keep both; meaningful difference'
  };
  onMount(() => {
    single = window.matchMedia('(max-width: 700px)').matches;
    window.addEventListener('resize', fitPane);
    load(0);
  });
  onDestroy(() => { destroyed = true; generation += 1; clearImages(); window.removeEventListener('resize', fitPane); });
  afterUpdate(() => { fitPane(); reportPairReady(); });
  function reportPairReady() {
    const timing = pairTiming;
    if (!timing || timing.reported || loading || error || current !== timing.pair) return;
    if (view !== 'conflicts' && !current.evaluation_id) return;
    if (![firstPane, secondPane].every(pane => {
      const image = pane?.querySelector('img');
      return image?.complete && image.naturalWidth > 0 && image.currentSrc === image.src;
    }) || !loaded.has(current.keeper_id) || !loaded.has(current.photo_id)) return;
    timing.reported = true;
    reportReady(timing.metric, view === 'conflicts' ? 'duplicate-conflicts' : 'duplicate-preview',
      timing.startedAt, () => !destroyed && pairTiming === timing && current === timing.pair && !loading && !error);
  }
  // On phones the visible image fills the space between its top and the sticky answers, so a
  // reviewer sees the photo and every answer on first load regardless of screen height.
  function fitPane() {
    const pane = single && flipped ? secondPane : firstPane;
    if (!pane || !reviewActions || !window.matchMedia('(max-width: 700px)').matches) { paneHeight = ''; return; }
    let top = pane.getBoundingClientRect().top;
    let bottom = null;
    for (let el = pane.parentElement; el; el = el.parentElement) {
      top += el.scrollTop;
      const style = getComputedStyle(el);
      if (bottom === null && el !== document.documentElement && /(auto|scroll)/.test(style.overflowY)) {
        bottom = el.getBoundingClientRect().bottom - parseFloat(style.paddingBottom || '0');
      }
    }
    // Sticky answers stop at the scroll container's padding edge, not the window bottom.
    bottom = Math.min(bottom ?? window.innerHeight, window.innerHeight);
    const available = bottom - top - reviewActions.offsetHeight - 8;
    const next = `${Math.round(Math.max(160, Math.min(available, window.innerHeight * .55)))}px`;
    if (next !== paneHeight) paneHeight = next;
  }
  function releaseImage(entry) {
    entry.controller.abort();
    if (entry.url) URL.revokeObjectURL(entry.url);
  }
  function clearImages() {
    for (const entry of imagePrefetches.values()) releaseImage(entry);
    imagePrefetches = new Map();
  }
  function originalSource(photo, entry) {
    if (entry?.url) return { src: entry.url, original: photo.original_url };
    return entry?.pending ? undefined : photo.original_url;
  }
  async function preloadOriginal(url, entry) {
    try {
      const response = await fetch(url, { signal: entry.controller.signal, priority: 'low' });
      // Leave transient preload failures to the displayed image's retry budget.
      if (isGatewayFailure(response.status)) return;
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      if (Number(response.headers.get('Content-Length')) > 12 * 1024 * 1024) {
        await response.body.cancel();
        throw new Error('Original exceeds the background preload limit');
      }
      const reader = response.body.getReader();
      const parts = [];
      let bytes = 0;
      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        bytes += value.byteLength;
        if (bytes > 12 * 1024 * 1024) {
          await reader.cancel();
          throw new Error('Original exceeds the background preload limit');
        }
        parts.push(value);
      }
      if (!entry.controller.signal.aborted) {
        entry.url = URL.createObjectURL(new Blob(parts, { type: response.headers.get('Content-Type') || 'image/jpeg' }));
        imagePrefetches = new Map(imagePrefetches);
      }
    } catch (e) {
      if (!entry.controller.signal.aborted && !destroyed) {
        prefetchError = 'Some upcoming originals could not be preloaded. They will be retried when shown.';
      }
    } finally {
      entry.pending = false;
      if (!entry.controller.signal.aborted && !destroyed) imagePrefetches = new Map(imagePrefetches);
    }
  }
  function pageRequest(after, withSummary = false) {
    return request(`/duplicate-preview?after=${after}&limit=${view === 'conflicts' ? 10 : 12}&view=${view}&include_summary=${withSummary}`);
  }
  function warmNext() {
    if (destroyed || !current) return;
    const ahead = items.slice(items.indexOf(current) + 1, items.indexOf(current) + 3);
    const urls = new Set([current, ...ahead].flatMap(pair => [pair.keeper.original_url, pair.candidate.original_url]));
    for (const url of imagePrefetches.keys()) {
      if (!urls.has(url)) { releaseImage(imagePrefetches.get(url)); imagePrefetches.delete(url); }
    }
    for (const url of new Set(ahead.flatMap(pair => [pair.keeper.original_url, pair.candidate.original_url]))) {
      if (url === current.keeper.original_url || url === current.candidate.original_url) continue;
      if (imagePrefetches.has(url)) continue;
      const entry = { controller: new AbortController(), url: null, pending: true };
      imagePrefetches.set(url, entry);
      preloadOriginal(url, entry);
    }
    if (next !== null && items.indexOf(current) >= items.length - 3 && !prefetchedPage) {
      const activeGeneration = generation;
      const after = next;
      const promise = pageRequest(after).then(data => ({ data }), e => {
        if (!destroyed && activeGeneration === generation) prefetchError = `Could not preload upcoming pairs: ${e.message}`;
        return { error: e };
      });
      prefetchedPage = { after, generation: activeGeneration, promise };
    }
  }
  async function loadSummary() {
    if (!summaryOpen || summaryLoaded || summaryLoading) return;
    summaryLoading = true;
    const activeGeneration = generation;
    try {
      const data = await pageRequest(cursor, true);
      if (activeGeneration === generation) { summary = data.summary; summaryLoaded = true; }
    } catch (e) { if (activeGeneration === generation) error = e.message; }
    finally { summaryLoading = false; }
  }
  async function load(after, preferredPhoto = current?.photo_id) {
    const startedAt = performance.now();
    const startedVisible = !document.hidden;
    pairTiming = null;
    loading = true;
    error = '';
    const activeGeneration = generation;
    try {
      const cached = prefetchedPage?.after === after && prefetchedPage.generation === generation ? prefetchedPage : null;
      prefetchedPage = null;
      const result = cached ? await cached.promise : null;
      const data = result?.data || await pageRequest(after);
      if (destroyed || activeGeneration !== generation) return;
      items = data.items;
      conflicts = data.keep_both_junk || 0;
      if (view === 'conflicts' && !conflictGoal) conflictGoal = Math.min(10, conflicts);
      next = data.next_cursor;
      cursor = after;
      selectPair(items.find(p => p.photo_id === preferredPhoto) || items[0] || null, startedAt, startedVisible);
      warmNext();
    } catch (e) { if (activeGeneration === generation) error = e.message; }
    finally { if (activeGeneration === generation) loading = false; }
  }
  async function feedback(label) {
    if (loading || !current?.evaluation_id) return;
    const startedAt = performance.now();
    pairTiming = null;
    const following = items[items.indexOf(current) + 1];
    const nextPage = next;
    loading = true;
    saved = '';
    error = '';
    const reviewed = current;
    try {
      const result = await request(`/duplicate-preview/${current.evaluation_id}/feedback`, { method: 'POST', body: { label } });
      saved = `Saved: ${labels[label].toLowerCase()}. No junk decision changed.`;
      pendingDecision = { ...reviewed, feedback_id: result.id, decision: label === 'keep_both' ? 'keep' : 'junk' };
      if (label === 'keep_both' && reviewed.candidate.decision === 'junk' && !reviewed.keep_both_conflict) conflicts += 1;
      summaryLoaded = false;
      reviewed.pair_feedback = { id: result.id, label, decision: result.decision, reviewed_at: new Date().toISOString() };
      if (view === 'ready' || view === 'unreviewed') items = items.filter(pair => pair !== reviewed);
      if (following) {
        selectPair(following, startedAt);
        loading = false;
        warmNext();
      } else if (nextPage !== null) {
        const previous = cursor;
        await load(nextPage, null);
        if (cursor === nextPage) history = [...history, previous];
      } else {
        selectPair(items[0] || null);
        loading = false;
        saved += ' Last pair reviewed.';
      }
      flipped = false;
      await tick();
      firstPane?.scrollTo(0, 0);
      secondPane?.scrollTo(0, 0);
    } catch (e) { error = e.message; loading = false; }
  }
  async function keepCandidate(pair) {
    if (view === 'conflicts') {
      await resolveConflict(pair, 'keep');
      return;
    }
    loading = true;
    error = '';
    try {
      if (pair.feedback_id || pair.pair_feedback?.id) {
        await request(`/duplicate-preview/feedback/${pair.feedback_id || pair.pair_feedback.id}/decision`,
          { method: 'POST', body: { decision: 'keep' } });
      } else {
        await request(`/photos/${pair.photo_id}/restore`, { method: 'POST' });
      }
      saved = `Kept B #${pair.photo_id}. It is no longer junk.`;
      if (pendingDecision?.photo_id === pair.photo_id) pendingDecision = null;
      await load(cursor);
    } catch (e) { error = e.message; loading = false; }
  }
  async function resolveConflict(pair, decision) {
    if (loading || !pair?.pair_feedback?.id || !loaded.has(pair.keeper_id) || !loaded.has(pair.photo_id)) return;
    const startedAt = performance.now();
    pairTiming = null;
    loading = true;
    error = '';
    saved = '';
    try {
      await request(`/duplicate-preview/feedback/${pair.pair_feedback.id}/decision`,
        { method: 'POST', body: { decision, resolve_conflict: true } });
      saved = decision === 'keep' ? `Kept B #${pair.photo_id}. It is no longer junk.`
        : decision === 'prefer_candidate' ? preferredMessage(pair)
        : 'Confirmed B should remain junk. Your not-duplicate review is unchanged.';
      conflictDone += 1;
      conflicts = Math.max(0, conflicts - 1);
      items = items.filter(item => item !== pair);
      summaryLoaded = false;
      if (conflictDone >= conflictGoal) {
        items = [];
        current = null;
        next = null;
        clearImages();
        loading = false;
      } else if (items.length) {
        selectPair(items[0], startedAt);
        loading = false;
        warmNext();
      } else if (next !== null) {
        await load(next, null);
      } else {
        current = null;
        loading = false;
      }
      flipped = false;
      await tick();
      firstPane?.scrollTo(0, 0);
      secondPane?.scrollTo(0, 0);
    } catch (e) { error = e.message; loading = false; }
  }
  function startConflictSession() {
    generation += 1;
    prefetchedPage = null;
    conflictDone = 0;
    conflictGoal = 0;
    saved = '';
    load(0, null);
  }
  function preferredMessage(pair) {
    return `Kept B #${pair.photo_id} and marked A #${pair.keeper_id} as junk (normal grace period).`;
  }
  async function preferCandidate(pair) {
    if (view === 'conflicts') {
      await resolveConflict(pair, 'prefer_candidate');
      return;
    }
    if (loading || !pair?.pair_feedback?.id) return;
    loading = true;
    error = '';
    try {
      await request(`/duplicate-preview/feedback/${pair.pair_feedback.id}/decision`,
        { method: 'POST', body: { decision: 'prefer_candidate' } });
      saved = preferredMessage(pair);
      if (pendingDecision?.photo_id === pair.photo_id) pendingDecision = null;
      await load(cursor);
    } catch (e) { error = e.message; loading = false; }
  }
  async function applyPendingDecision(decision = pendingDecision?.decision) {
    if (!pendingDecision || loading) return;
    loading = true;
    error = '';
    try {
      await request(`/duplicate-preview/feedback/${pendingDecision.feedback_id}/decision`,
        { method: 'POST', body: { decision } });
      saved = decision === 'prefer_candidate' ? preferredMessage(pendingDecision)
        : decision === 'keep'
        ? `Kept B #${pendingDecision.photo_id}. It is no longer junk.`
        : `Marked B #${pendingDecision.photo_id} as junk.`;
      pendingDecision = null;
      await load(cursor);
    } catch (e) { error = e.message; loading = false; }
  }
  async function retry() {
    loading = true;
    error = '';
    try {
      await request(`/duplicate-preview/${current.evaluation_id}/retry`, { method: 'POST' });
      saved = 'Recheck queued for the worker. Refresh to see the result.';
      await load(cursor);
    } catch (e) { error = e.message; loading = false; }
  }
  function syncScroll(event) {
    if (syncing || single) return;
    const target = event.currentTarget === firstPane ? secondPane : firstPane;
    if (!target) return;
    syncing = true;
    target.scrollTop = event.currentTarget.scrollTop;
    target.scrollLeft = event.currentTarget.scrollLeft;
    requestAnimationFrame(() => { syncing = false; });
  }
  async function flip() {
    const pane = flipped ? secondPane : firstPane;
    const { scrollLeft, scrollTop } = pane;
    flipped = !flipped;
    await tick();
    (flipped ? secondPane : firstPane).scrollTo(scrollLeft, scrollTop);
  }
  function choose(pair) {
    selectPair(pair);
    saved = '';
    pendingDecision = null;
    flipped = false;
    error = '';
    warmNext();
  }
  function selectPair(pair, startedAt = performance.now(), startedVisible = !document.hidden) {
    if (!pair) clearImages();
    const unchanged = [];
    if (pair && current?.keeper_id === pair.keeper_id) unchanged.push(pair.keeper_id);
    if (pair && current?.photo_id === pair.photo_id) unchanged.push(pair.photo_id);
    loaded = new Set([...loaded].filter(id => unchanged.includes(id)));
    current = pair;
    pairTiming = pair && startedVisible && !document.hidden
      ? { pair, startedAt, metric: selectedPairs++ ? 'next-pair' : 'pair', reported: false }
      : null;
  }
  function changeView(nextView) {
    generation += 1;
    prefetchedPage = null;
    clearImages();
    prefetchError = '';
    view = nextView;
    cursor = 0;
    next = null;
    history = [];
    current = null;
    items = [];
    conflictDone = 0;
    conflictGoal = 0;
    pendingDecision = null;
    load(0, null);
  }
</script>

<div class="duplicate-preview settings-content">
  <section class="panel intro">
    {#if view === 'conflicts'}
      <h2>Protect photos you wanted to keep</h2>
      <p>You already said these photos are meaningfully different. No need to label the pair again. Choose <strong>Keep B</strong> to protect it, <strong>Prefer B</strong> to keep B and junk A when B is the better shot, or <strong>Leave B as junk</strong> only if it is unwanted for another reason. Junk follows the normal grace period.</p>
      {#if conflictGoal}<p>{conflictDone} of {conflictGoal} decisions in this short session.</p>{/if}
    {:else}
      <h2>Check whether both photos are worth keeping</h2>
      <p>Choose whether B is an exact copy, a redundant near-duplicate, or meaningfully different. Your review helps evaluate duplicate recognition; it does not mean a model has been trained. The label alone never changes junk status; separately choose <strong>Keep B</strong> or <strong>Mark B as junk</strong> to record a junk decision.</p>
    {/if}
    <details bind:open={summaryOpen} on:toggle={loadSummary}>
    <summary>Technical evaluation details</summary>
    <p>Experimental evidence, not a calibrated probability. Only identical pixels or strict full-detail global tone/recompression checks can propose junk; uncertainty stays in triage.</p>
    <div class="table-wrap"><table>
      <thead><tr><th>Class</th><th>Pairs</th><th>Passed checks</th><th>Abstained</th><th>Pending / errors</th><th>Exact / near / keep both</th><th>Duplicate / not duplicate</th><th>Reviewed precision</th></tr></thead>
      <tbody>{#each summary as group}<tr><th>{classes[group.match_class] || group.match_class}</th><td>{group.pairs}</td><td>{group.proposed}</td><td>{group.abstained}</td><td>{group.pending} / {group.errors}</td><td>{group.exact_duplicate} / {group.redundant_near_duplicate} / {group.keep_both}</td><td>{group.correct} / {group.false_positive}</td><td>{group.reviewed_precision === null ? 'Not reviewed' : `${(group.reviewed_precision * 100).toFixed(1)}%`}</td></tr>{/each}</tbody>
    </table></div>
    <p class="muted">Precision = correct / reviewed detector matches, per current class and keeper. Keep decisions and false-positive feedback still block proposals. Self-selected reviews are not a population accuracy estimate. Counts update on refresh.</p>
    </details>
    <label>Pairs
      <select aria-label="Pair review filter" value={view} disabled={loading} on:change={event => changeView(event.currentTarget.value)}>
        <option value="ready">Ready to review (resume)</option>
        <option value="unreviewed">All unreviewed, including pending</option>
        <option value="reviewed">Reviewed pairs</option>
        <option value="conflicts">Not duplicates, but B still junk ({conflicts})</option>
        <option value="all">All pairs</option>
      </select>
    </label>
    {#if conflicts && !conflictComplete}<p class="muted">{conflicts} pair{conflicts === 1 ? '' : 's'} marked Keep both still {conflicts === 1 ? 'needs' : 'need'} a junk decision confirmed. Only Keep protects B from purging.</p>{/if}
    {#if !conflictComplete}
    <div class="button-row">
      <button class="button small" disabled={loading} on:click={() => load(cursor)}>Refresh evaluations</button>
      {#if view !== 'conflicts'}
      <button class="button small" disabled={loading || !history.length} on:click={() => { const previous = history.at(-1); history = history.slice(0, -1); load(previous); }}>Previous pairs</button>
      <button class="button small" disabled={loading || next === null} on:click={() => { history = [...history, cursor]; load(next); }}>Next pairs</button>
      {/if}
    </div>
    {/if}
  </section>
  {#if error}<p role="alert" class="error-banner">{error}</p>{/if}
  {#if prefetchError}<p class="muted">{prefetchError}</p>{/if}
  {#if saved}<p role="status" class="saved-status">{saved}</p>{/if}
  {#if pendingDecision}
    <p class="keep-notice pending-notice" class:three-actions={pendingDecision.decision === 'keep' && pendingDecision.candidate.decision !== 'keep'}>
      <span class="notice-lead"><span class="notice-subject">Previous pair, B #{pendingDecision.photo_id}:</span>{#if pendingDecision.candidate.decision === 'junk'} <span>B is still marked junk.</span>{/if}</span>
      <span class="notice-detail">Duplicate feedback is saved. {pendingDecision.decision === 'keep' ? 'If you also want to protect B, record an explicit Keep.' : 'If you also want B marked junk, record that decision explicitly; it follows the normal grace period.'}</span>
      {#if pendingDecision.decision === 'keep'}
        <button class="button small" disabled={loading} on:click={() => applyPendingDecision('prefer_candidate')}>Prefer B; junk A #{pendingDecision.keeper_id}</button>
      {/if}
      {#if pendingDecision.candidate.decision !== pendingDecision.decision}
        <button class="button small" disabled={loading} on:click={() => applyPendingDecision()}>
          {pendingDecision.decision === 'keep' ? `Keep B #${pendingDecision.photo_id}` : `Mark B #${pendingDecision.photo_id} as junk`}
        </button>
      {:else}
        <span>B is already {pendingDecision.decision === 'keep' ? 'kept' : 'marked junk'}.</span>
      {/if}
      <button class="button small" disabled={loading} on:click={() => pendingDecision = null}>Leave junk decision unchanged</button>
    </p>
  {/if}
  {#if conflictComplete}
    <section class="panel" aria-label="Conflict session complete">
      <h2>Good stopping point</h2>
      <p>You made {conflictDone} explicit photo decision{conflictDone === 1 ? '' : 's'}. Your duplicate reviews are unchanged. You can stop here.</p>
      <a class="button" href="#contribute" on:click|preventDefault={() => navigate('contribute')}>Choose another task</a>
      <button class="button small" disabled={loading} on:click={startConflictSession}>Review another short session</button>
    </section>
  {:else if items.length}
    <section class="panel review-panel">
      <label class="pair-picker"><span>Comparison</span> <select aria-label="Duplicate pair" disabled={loading} value={current?.photo_id} on:change={e => choose(items.find(p => String(p.photo_id) === e.currentTarget.value))}>
        {#each items as pair}<option value={pair.photo_id}>B #{pair.photo_id} vs A #{pair.keeper_id} - {pair.proposal ? 'would propose junk' : pair.outcome || 'pending'}{pair.feedback ? ' (reviewed)' : ''}</option>{/each}
      </select></label>
      {#if current}
        <h3 class="pair-heading">A: keeper #{current.keeper_id} / B: candidate #{current.photo_id}</h3>
        <p class="pair-status">Photo B is currently {current.candidate.decision === 'junk' ? 'marked junk' : current.candidate.decision === 'keep' ? 'kept' : 'undecided'}.{view === 'conflicts' ? ' Keep protects it; leaving it as junk confirms your decision.' : ''}{#if view !== 'conflicts'}<span class="status-detail"> Your comparison below does not change that decision.</span>{/if}</p>
        <details><summary>Why this pair was suggested</summary>
        <p><strong>Existing:</strong> B {current.candidate.decision || 'undecided'}; tier {current.candidate.junk_tier || 'pending'}; {current.candidate.junk_reason || 'no junk reason'}. <strong>Shadow:</strong> {current.proposal ? 'would propose auto-junk' : current.protected_keep ? 'explicit Keep protected' : current.rejected ? 'blocked by false-positive feedback' : current.outcome === 'propose' ? 'proposal blocked by existing photo state' : current.outcome || 'pending worker evaluation'}.</p>
        {#if current.evidence}
          <p><strong>{classes[current.evidence.match_class] || 'Uncertain'}</strong>: {current.evidence.reason}</p>
          <details><summary>Measured checks and limits (RGB error in 0-255 units)</summary><pre>{JSON.stringify({ version: current.version, measured: current.evidence.checks, limits: current.evidence.limits }, null, 2)}</pre></details>
        {/if}
        </details>
        <div class="button-row compare-controls">
          <button class="button small" aria-pressed={zoom} on:click={() => zoom = !zoom}>{zoom ? 'Fit images' : '100% detail'}</button>
          <button class="button small" aria-pressed={single} on:click={() => single = !single}>{single ? 'Side by side' : 'Single-image flip'}</button>
        </div>
        <div class="comparison" class:single>
          {#each [current.keeper, current.candidate] as photo, index}
            <figure class:concealed={single && index !== Number(flipped)}>
              <figcaption>{index === 0 ? 'A - Keeper' : 'B - Candidate'} #{photo.id} | {photo.taken_at_local || photo.ingested_at} | {photo.width || '?'} x {photo.height || '?'} | {photo.decision || 'undecided'}</figcaption>
              {#if index === 0}
                <div class="image-pane" aria-busy={imagePrefetches.get(photo.original_url)?.pending || false} style:height={paneHeight || null} bind:this={firstPane} on:scroll={syncScroll}><img class:native={zoom} use:mediaImage={originalSource(photo, imagePrefetches.get(photo.original_url))} alt={`A keeper photo ${photo.id}`} on:load={() => loaded = new Set([...loaded, photo.id])} on:mediaerror={() => { loaded = new Set([...loaded].filter(id => id !== photo.id)); error = `Cannot load original photo ${photo.id}. No comparison judgment can be made.`; }}/></div>
              {:else}
                <div class="image-pane" aria-busy={imagePrefetches.get(photo.original_url)?.pending || false} style:height={paneHeight || null} bind:this={secondPane} on:scroll={syncScroll}><img class:native={zoom} use:mediaImage={originalSource(photo, imagePrefetches.get(photo.original_url))} alt={`B candidate photo ${photo.id}`} on:load={() => loaded = new Set([...loaded, photo.id])} on:mediaerror={() => { loaded = new Set([...loaded].filter(id => id !== photo.id)); error = `Cannot load original photo ${photo.id}. No comparison judgment can be made.`; }}/></div>
              {/if}
              <a href={photo.original_url} target="_blank" rel="noreferrer">Open original {index === 0 ? 'A' : 'B'}</a>
            </figure>
          {/each}
        </div>
        <div class="review-actions" bind:this={reviewActions} class:with-flip={single} class:conflict-actions={view === 'conflicts'}>
          {#if single}<button class="button flip-action" on:click={flip}>Flip A/B - showing {flipped ? 'B' : 'A'}</button>{/if}
          <div class="button-row">
          {#if view === 'conflicts'}
            <button class="button primary" disabled={loading || !loaded.has(current.keeper_id) || !loaded.has(current.photo_id)} on:click={() => keepCandidate(current)}>Keep B #{current.photo_id}</button>
            <button class="button" disabled={loading || !loaded.has(current.keeper_id) || !loaded.has(current.photo_id)} on:click={() => preferCandidate(current)}>Prefer B; junk A</button>
            <button class="button" disabled={loading || !loaded.has(current.keeper_id) || !loaded.has(current.photo_id)} on:click={() => resolveConflict(current, 'junk')}>Leave B as junk</button>
          {:else}
          <button class="button primary" disabled={loading || !current.evaluation_id || !loaded.has(current.keeper_id) || !loaded.has(current.photo_id)} on:click={() => feedback('exact_duplicate')}>Exact copy</button>
          <button class="button" disabled={loading || !current.evaluation_id || !loaded.has(current.keeper_id) || !loaded.has(current.photo_id)} on:click={() => feedback('redundant_near_duplicate')}>Near-duplicate; B is redundant</button>
          <button class="button" disabled={loading || !current.evaluation_id || !loaded.has(current.keeper_id) || !loaded.has(current.photo_id)} on:click={() => feedback('keep_both')}>Keep both; meaningful difference</button>
          {#if current.outcome === 'error'}<button class="button" disabled={loading} on:click={retry}>Retry evaluation</button>{/if}
          {/if}
          </div>
        </div>
        {#if current.pair_feedback}<p>Saved feedback: {current.pair_feedback.label ? labels[current.pair_feedback.label] : current.pair_feedback.decision === 'correct' ? 'Duplicate (exact or near not specified)' : 'Keep both'} at {current.pair_feedback.reviewed_at}{current.feedback ? '' : ' (prior evaluation of this pair)'}.</p>{/if}
        {#if current.keep_both_conflict && view !== 'conflicts'}<p class="keep-notice">You chose Keep both, but B is still marked junk. <button class="button small" disabled={loading} on:click={() => keepCandidate(current)}>Keep B #{current.photo_id}</button> <button class="button small" disabled={loading} on:click={() => preferCandidate(current)}>Prefer B; junk A #{current.keeper_id}</button></p>{/if}
      {/if}
    </section>
  {:else if !loading}<section class="panel"><p>{view === 'ready' ? 'No comparisons need your review right now.' : view === 'unreviewed' ? 'No unreviewed pairs remain.' : view === 'reviewed' ? 'No reviewed pairs yet.' : view === 'conflicts' ? 'No Keep-both pairs have B marked junk.' : 'No duplicate pairs on this page.'} You do not need to repeat completed reviews.</p></section>{/if}
</div>

<style>
  .duplicate-preview { max-width: none; }
  .comparison { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 1rem; }
  .comparison.single { grid-template-columns: minmax(0, 1fr); }
  figure { margin: 0; min-width: 0; }
  figcaption { margin: .5rem 0; overflow-wrap: anywhere; }
  .image-pane { height: 55vh; overflow: auto; background: #17191c; }
  img { display: block; width: 100%; height: 100%; object-fit: contain; }
  img.native { width: auto; height: auto; max-width: none; }
  .concealed { display: none; }
  .notice-subject { display: none; font-weight: 600; }
  .compare-controls { margin: 1rem 0; }
  .review-actions { margin-top: .75rem; }
  .flip-action { margin-bottom: .5rem; }
  pre { overflow: auto; max-height: 16rem; }
  select { max-width: 100%; }
  @media(max-width: 700px) {
    /* Phones lead with the comparison so the image and the answers fit one screen; the queue
       explanation and filters follow below. */
    .duplicate-preview { display: flex; flex-direction: column; }
    .intro { order: 1; }
    /* The saved status already says no junk decision changed; keep the optional follow-up to one compact row. */
    .saved-status { margin: 0 0 .25rem; font-size: .75rem; line-height: 1.25; }
    .pending-notice { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); align-items: center; gap: .3rem; margin: 0 0 .4rem; padding: .3rem .4rem; font-size: .75rem; line-height: 1.25; }
    .pending-notice > :not(.button) { grid-column: 1 / -1; }
    /* Keep B, Prefer B and Leave unchanged share one row so the image and answers still fit. */
    .pending-notice.three-actions { grid-template-columns: repeat(3, minmax(0, 1fr)); }
    .pending-notice .notice-detail { display: none; }
    .pending-notice .notice-subject { display: inline; }
    .pending-notice .button { min-height: 44px; padding: .2rem .4rem; font-size: .8rem; line-height: 1.2; white-space: normal; margin: 0; }
    .pair-heading, .pair-picker > span, .status-detail { display: none; }
    .review-panel { padding: .6rem; }
    .pair-status { margin: .3rem 0; font-size: .8rem; line-height: 1.3; }
    .review-panel details { margin: .2rem 0; }
    .compare-controls { margin: .4rem 0; display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: .4rem; }
    figcaption { margin: .3rem 0; font-size: .8rem; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .comparison { grid-template-columns: minmax(0, 1fr); }
    .image-pane { height: 38vh; height: 38dvh; }
    .review-actions { position: sticky; bottom: 0; z-index: 2; background: var(--surface, #fff); padding: .5rem 0 max(.5rem, env(safe-area-inset-bottom)); display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: .4rem; margin-top: .4rem; }
    .review-actions .button-row { display: contents; }
    .review-actions:not(.with-flip) .button-row .button:last-child:nth-child(3), .conflict-actions .flip-action { grid-column: 1 / -1; }
    .review-actions .button { min-height: 44px; white-space: normal; margin: 0; font-size: .85rem; line-height: 1.2; padding-block: .35rem; }
    .flip-action { width: 100%; }
  }
</style>
