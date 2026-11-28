<script>
  import { onMount, onDestroy, tick } from 'svelte';
  import { mediaImage } from './mediaImage.js';
  export let request;
  export let navigate;
  export let reportReady;
  export let proposals = false;
  const batch = 10;
  let items = [];
  let people = [];
  let peopleLoaded = false;
  let enabled = true;
  let loading = true;
  let busy = false;
  let error = '';
  let loggingWarning = '';
  let saved = '';
  let answered = 0;
  let other = '';
  let exposed = new Set();
  let destroyed = false;
  let completed = false;
  let batchSize = 0;
  let remaining = 0;
  let questionHeading;
  let completionHeading;
  let cropImage;
  let contextImage;
  let batchTiming;
  let requestedBatches = 0;
  let keepGoing = false;
  let prepared = null;
  let retriedPreparation = false;
  const warmed = new Map();
  const retired = new Set();
  const lifetime = new AbortController();
  onDestroy(() => { destroyed = true; lifetime.abort(); warmed.clear(); });

  $: current = items[0];
  $: choices = people.filter(person => person.person_id !== current?.person_id);

  function queue(inHand = []) {
    return request(proposals ? '/face-proposals/queue' : '/face-check/queue', {
      method: 'POST', body: { limit: batch, ...(inHand.length ? { in_hand: inHand } : {}) }, signal: lifetime.signal,
    });
  }
  function warmImages() {
    if (destroyed || document.hidden || !keepGoing) return;
    const urls = new Set([items[1], prepared?.first].filter(Boolean)
      .flatMap(item => [`/photos/media/face/${item.face_id}`, item.thumbnail_url]));
    for (const url of warmed.keys()) if (!urls.has(url)) warmed.delete(url);
    for (const url of urls) {
      if (warmed.has(url)) continue;
      const image = new Image();
      image.fetchPriority = 'low'; image.src = url; warmed.set(url, image);
    }
  }
  function prepareMore() {
    if (destroyed || document.hidden || !keepGoing || !current || !exposed.has(current.face_id)) return;
    if (prepared?.conflictAt && prepared.conflictAt !== current.face_id && !retriedPreparation) {
      retriedPreparation = true;
      prepared = null;
    }
    if (!prepared && remaining > 0 && items.length <= batch / 2) {
      const job = { first: null, promise: null, conflictAt: null };
      prepared = job;
      job.promise = queue(items.map(item => item.face_id)).then(data => {
        job.first = data.items[0];
        if (prepared === job) warmImages();
        return { data };
      }, error => {
        if (error.status === 412) job.conflictAt = current?.face_id;
        return { error };
      });
    }
    warmImages();
  }
  function setContinuation(value) {
    keepGoing = value;
    if (value) prepareMore();
    else warmed.clear();
  }
  async function load(startedAt = performance.now(), startedVisible = !document.hidden, usePrepared = false) {
    if (destroyed) return;
    const metric = requestedBatches++ ? 'next-batch' : 'batch';
    batchTiming = null;
    loading = true;
    completed = false;
    error = '';
    try {
      const staged = prepared ? await prepared.promise : null;
      prepared = null;
      if (destroyed) return;
      // Only a refused snapshot is safe to replace on demand. An uncertain
      // queue write must not trigger an automatic POST retry.
      if (staged?.error && staged.error.status !== 412) throw staged.error;
      // An explicit restart after stopping may be much later. Recheck the
      // current state and resume valid assignments instead of showing old cards.
      const result = (usePrepared && staged?.data) || await queue();
      if (destroyed) return;
      enabled = result.enabled;
      items = result.items.filter(item => !retired.has(item.face_id));
      batchSize = items.length;
      remaining = Math.max(0, (result.eligible ?? 0) - result.items.length);
      retriedPreparation = false;
      batchTiming = startedVisible && !proposals ? { startedAt, metric, faceId: items[0]?.face_id, reported: false } : null;
      await tick();
      reportBatchReady();
    } catch (e) {
      if (!destroyed) { error = e.message; keepGoing = false; }
    } finally {
      loading = false;
    }
  }

  onMount(async () => {
    load();
    try {
      people = (await request('/people?named_only=true')).items;
      peopleLoaded = true;
      reportBatchReady();
    } catch (e) { error = e.message; }
  });

  function reportBatchReady() {
    const timing = batchTiming;
    if (!timing || timing.reported || !enabled || !peopleLoaded || current?.face_id !== timing.faceId) return;
    if (![cropImage, contextImage].every(image => image?.complete && image.naturalWidth > 0 && image.currentSrc === image.src)) return;
    timing.reported = true;
    reportReady(timing.metric, timing.startedAt, () => !destroyed && batchTiming === timing && current?.face_id === timing.faceId);
  }

  async function markExposed(item) {
    if (destroyed || document.hidden || !item || item !== current || !cropImage?.complete || !cropImage.naturalWidth ||
        !cropImage.currentSrc || cropImage.currentSrc !== cropImage.src ||
        new URL(cropImage.currentSrc).pathname !== `/photos/media/face/${item.face_id}`) return;
    if (exposed.has(item.face_id)) { prepareMore(); return; }
    exposed = new Set([...exposed, item.face_id]);
    try {
      if (proposals) await request(`/face-proposals/${item.face_id}/exposed`, { method: 'POST', body: { proposal_key: item.proposal_key } });
      else await request('/face-check/events', { method: 'POST', body: { event: 'exposed', surface: 'page', face_id: item.face_id } });
    } catch (e) { loggingWarning = `Face check exposure was not recorded: ${e.message}`; }
    if (item === current) prepareMore();
  }

  async function next(message) {
    saved = message;
    other = '';
    retired.add(items[0].face_id);
    items = items.slice(1);
    if (items.length) return;
    const boundary = performance.now(), visible = !document.hidden;
    loading = true;
    try { if (!proposals) await request('/face-check/events', { method: 'POST', body: { event: 'completed', surface: 'page' } }); }
    catch (e) { loggingWarning = `Face check completion was not recorded: ${e.message}`; }
    if (destroyed) return;
    if (keepGoing && remaining && !document.hidden) await load(boundary, visible, true);
    else { loading = false; completed = true; }
  }

  async function act(action, message) {
    if (busy || !current) return;
    const previousFace = current;
    const previousFocus = document.activeElement;
    busy = true;
    error = '';
    try {
      await action(current);
      if (!destroyed) await next(message);
    } catch (e) {
      error = e.message;
      if (/no longer|changed/.test(e.message)) {
        other = '';
        retired.add(previousFace.face_id);
        items = items.slice(1);
        if (!items.length) completed = true;
      }
    } finally {
      busy = false;
      await tick();
      // Disabling or removing the submitted control can leave focus on the body.
      // Don't take focus back if the reviewer moved elsewhere during the request.
      if (!destroyed && (document.activeElement === document.body || document.activeElement === previousFocus)) {
        if (current !== previousFace) (completed ? completionHeading : questionHeading)?.focus();
        else if (previousFocus instanceof HTMLElement) previousFocus.focus();
      }
    }
  }

  const answer = (response, message, person_id) => act(item => request(`/${proposals ? 'face-proposals' : 'face-check'}/${item.face_id}/answer`, {
    method: 'POST', body: { response, ...(proposals ? { proposal_key: item.proposal_key } : { prior_person_id: item.person_id }), ...(person_id ? { person_id } : {}) },
  }).then(() => { if (['yes', 'no_other', 'no_unknown'].includes(response)) answered++; }), message);
  const skip = () => proposals ? answer('skipped', "Skipped. This suggestion won't return.") : act(item => request('/face-check/events', {
    method: 'POST', body: { event: 'skipped', surface: 'page', face_id: item.face_id },
  }), 'Skipped. That face will not be asked again.');
</script>

<svelte:document on:visibilitychange={() => { if (!document.hidden) markExposed(current); }}/>
<div class="face-check settings-content">
  {#if enabled && (loading || current)}
    <div class="face-check-summary">
      <p>{proposals ? 'This face is unnamed. Your choice applies only to this face, not the group.' : "This name is an unconfirmed automatic match. Yes and No save a label. Can't tell and Skip leave the label unchanged; this face won't appear here again."}</p>
      <div class="session-controls">
        <p class="muted" role="status">{loading ? 'Loading faces…' : `${items.length} of ${batchSize} left · ${answered} label${answered === 1 ? '' : 's'} saved`}</p>
        {#if remaining && !loading}<label><input type="checkbox" checked={keepGoing} on:change={e => setContinuation(e.currentTarget.checked)}/> Keep going</label>{/if}
        <button class="text-button" on:click={() => navigate('contribute')}>Finish</button>
      </div>
    </div>
  {/if}
  {#if error}
    <p role="alert" class="error-banner">{error}</p>
    {#if !items.length && !completed}<button class="button" on:click={() => load()} disabled={loading}>Retry loading faces</button>{/if}
  {/if}
  {#if loggingWarning}<p role="status" class="error-banner">{loggingWarning} You can continue checking faces.</p>{/if}
  {#if saved}<p role="status" class="muted">{saved}</p>{/if}
  {#if !enabled}
    <section class="panel"><p>{proposals ? 'Face name suggestions are paused.' : 'Face check is paused.'} Existing answers are kept.</p></section>
  {:else if completed}
    <section class="panel">
      <h2 tabindex="-1" bind:this={completionHeading}>That is enough for now. Thank you.</h2>
      <p>{remaining ? 'Your answers are saved. You do not need to finish the library.' : proposals ? 'No more face name suggestions. Thank you.' : 'No unchecked automatic matches remain. Thank you.'}</p>
      <div class="button-row">
        <button class="button primary" on:click={() => navigate('contribute')}>Choose another task</button>
        {#if remaining}<button class="button" on:click={() => load()}>Check another 10</button>{/if}
      </div>
    </section>
  {:else if current}
    <section class="panel face-check-item">
      <div class="face-check-images">
        <img bind:this={cropImage} class="face-check-crop" use:mediaImage={`/photos/media/face/${current.face_id}`} alt="Face to check" on:load={() => { markExposed(current); reportBatchReady(); }}/>
        <img bind:this={contextImage} class="face-check-photo" use:mediaImage={current.thumbnail_url} alt="Context containing the face" loading="lazy" on:load={reportBatchReady}/>
      </div>
      <h2 tabindex="-1" bind:this={questionHeading}>Is this {current.name}?</h2>
      {#if current.taken_at_local}<p class="muted">Taken {current.taken_at_local}</p>{/if}
      <div class="button-row face-check-answers">
        <button class="button primary" disabled={busy} on:click={() => answer('yes', `Confirmed ${current.name}.`)}>Yes, {current.name}</button>
        {#if proposals}<button class="button" disabled={busy} on:click={() => answer('not_this_person', 'Suggestion rejected. The face is still unnamed.')}>Not {current.name} · leave unnamed</button>{/if}
        <button class="button" disabled={busy} on:click={() => answer('no_unknown', 'Saved as not anyone named.')}>No, not anyone named</button>
        <button class="button" disabled={busy} on:click={() => answer('unsure', "Label unchanged. That face won't appear here again.")}>Can't tell</button>
        <button class="button subtle" disabled={busy} on:click={skip}>Skip</button>
      </div>
      <div class="button-row face-check-picker">
        <select aria-label="Who is this?" bind:value={other} disabled={busy}>
          <option value="">No, it's…</option>
          {#each choices as person}<option value={String(person.person_id)}>{person.name}</option>{/each}
        </select>
        <button class="button small" disabled={busy || !other} on:click={() => answer('no_other', 'Saved the correct person.', Number(other))}>Save</button>
      </div>
    </section>
  {:else if !loading && !error}
    <section class="panel"><p>{proposals ? 'No face name suggestions to review.' : 'No unchecked automatic matches remain. Thank you.'}</p></section>
  {/if}
</div>

<style>
  .face-check-summary { font-size: 1rem; }
  .face-check .muted { color: var(--panel-copy); }
  .face-check-summary .muted { margin-top: .25rem; }
  .session-controls { display: flex; align-items: center; flex-wrap: wrap; column-gap: .6rem; }
  .session-controls label { display: inline-flex; gap: .3rem; align-items: center; min-height: 44px; cursor: pointer; }
  .session-controls .text-button { margin-left: auto; min-height: 44px; }
  .face-check-images { display: flex; gap: 1rem; align-items: flex-start; flex-wrap: wrap; }
  .face-check-crop { width: 160px; height: 160px; object-fit: cover; border-radius: 8px; }
  .face-check-photo { max-width: min(100%, 256px); height: auto; border-radius: 8px; }
  .face-check-item h2, .face-check-answers, .face-check-picker { margin-top: .5rem; }
  @media (max-width: 760px) {
    .face-check { gap: .5rem; }
    .face-check-summary p { line-height: 1.45; }
    .face-check-item { padding: .75rem; }
    .face-check-images {
      display: grid; grid-template-columns: minmax(0, 2fr) minmax(0, 3fr); gap: .5rem;
      max-width: 420px;
    }
    .face-check-images img { width: 100%; height: min(32vw, 160px); object-fit: contain; }
    .face-check-answers { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: .375rem; align-items: stretch; }
    .face-check-answers button { min-height: 44px; white-space: normal; overflow-wrap: anywhere; }
    .face-check-picker { flex-wrap: nowrap; }
    .face-check-picker select { flex: 1; min-width: 0; }
  }
</style>
