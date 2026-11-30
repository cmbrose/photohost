<script>
  import { onDestroy, onMount, tick } from 'svelte';
  import Icon from './Icon.svelte';
  import MemorySuggestions from './MemorySuggestions.svelte';
  import MemoryAlbum from './MemoryAlbum.svelte';
  import { arrive, present, settle, transitionTime } from './imageLayers.js';
  import { mediaImage } from './mediaImage.js';
  import { MAX_FAMILY, MODES, SPEEDS, caption, emptyHelp, layout, localDate, memoryQuery, step } from './memories.js';

  export let request;
  export let navigate = null;
  export let openPhoto = null;

  const reducedMotion = typeof matchMedia === 'function' && matchMedia('(prefers-reduced-motion: reduce)').matches;
  let people = [];
  let years = [];
  let setupError = '';
  let setting = true;
  let ready = false;
  let mode = 'person_years';
  let personId = null;
  let familyIds = [];
  let match = 'any';
  let windowDays = 3;
  let year = null;
  let result = null;
  let busy = false;
  let error = '';
  let sequence = 0;
  let player;
  let view = 'gallery';
  let index = 0;
  let playing = false;
  let seconds = 5;
  let timer;
  let failedId = null;
  let layers = [];
  let motion = 'next';
  const settleTimers = new Set();
  let screen = 'home';
  let memoryTop;
  let selected = [];
  let selecting = false;
  let excluded = [];
  let replacing = false;
  let replacementError = '';
  let notice = '';
  let activeQuery = '';
  let maxExcluded = 2000;
  let pendingParams = null;
  let memories = new Map();
  let opening = false;
  let detailsError = '';
  let destroyed = false;
  let defaultLimit = 60;
  let limit = 60;
  let maxLimit = 200;
  let countInput = 60;
  let varied = true;
  let varietyInput = true;
  let countError = '';
  let albumIds = null;
  let albumNotice = '';

  $: shown = result ? layout(result.groups) : { groups: [], slides: [] };
  $: slides = shown.slides;
  $: current = view === 'slideshow' ? slides[index] ?? null : null;
  $: if (ready && screen === 'memory') show(mode, personId, familyIds, match, windowDays, year);
  $: schedule(playing, seconds, index, view, slides.length);
  $: showSlide(current);
  $: if (current) [1, -1].forEach(delta => preload(slides[step(index, delta, slides.length)]));

  async function setup() {
    setting = true;
    setupError = '';
    try {
      const [options, list] = await Promise.all([
        request(`/memories/options?date=${localDate()}`),
        request('/people?named_only=true'),
      ]);
      years = options.years;
      year = options.default_year;
      maxExcluded = options.max_excluded ?? 2000;
      maxLimit = options.max_limit;
      defaultLimit = options.default_limit;
      people = list.items.filter(person => person.name && person.photo_count > 0);
      personId = [...people].sort((a, b) => b.photo_count - a.photo_count)[0]?.person_id ?? null;
      if (personId == null) mode = 'on_this_day';
      ready = true;
      if (pendingParams) {
        const params = pendingParams;
        pendingParams = null;
        openMemory(params);
      }
    } catch (e) {
      setupError = e.message;
    } finally {
      setting = false;
    }
  }

  async function show() {
    const query = memoryQuery({ mode, personId, familyIds, match, windowDays, year, today: localDate() });
    const mine = ++sequence;
    result = null;
    error = '';
    replacementError = '';
    notice = '';
    selected = [];
    selecting = false;
    excluded = [];
    replacing = false;
    activeQuery = query;
    limit = countInput = defaultLimit;
    varied = varietyInput = true;
    countError = albumNotice = '';
    busy = Boolean(query);
    closeShow();
    if (!query) return;
    const cached = memories.get(query);
    if (cached) {
      result = cached.result;
      excluded = cached.excluded;
      notice = cached.notice;
      limit = countInput = cached.limit;
      varied = varietyInput = cached.varied;
      busy = false;
      return;
    }
    try {
      const loaded = await request(`/memories?${query}`);
      if (mine === sequence) {
        result = loaded;
        remember(query);
      }
    } catch (e) {
      if (mine === sequence) error = e.message;
    } finally {
      if (mine === sequence) busy = false;
    }
  }

  async function openMemory(params) {
    if (!ready) pendingParams = params;
    mode = params.mode;
    if (params.person_id != null) personId = params.person_id;
    familyIds = params.person_ids ?? [];
    match = params.match ?? 'any';
    windowDays = params.window_days ?? 3;
    year = params.year ?? year;
    screen = 'memory';
    await tick();
    memoryTop?.focus();
  }

  function home() {
    sequence += 1;
    pendingParams = null;
    closeShow();
    screen = 'home';
  }

  function toggleSelected(id) {
    selected = selected.includes(id) ? selected.filter(value => value !== id) : [...selected, id];
  }

  function cancelSelection() {
    selected = [];
    selecting = false;
  }

  async function replaceSelected() {
    if (replacing || !selected.length) return;
    const nextExcluded = [...new Set([...excluded, ...selected])];
    if (nextExcluded.length > maxExcluded) {
      replacementError = `This memory has reached its ${maxExcluded}-photo exclusion limit. Reset the selection to start again.`;
      return;
    }
    const keep = slides.filter(photo => !selected.includes(photo.id)).map(photo => photo.id);
    const before = slides.length;
    const removed = selected.length;
    const mine = ++sequence;
    replacing = true;
    replacementError = '';
    albumNotice = '';
    notice = '';
    try {
      const loaded = await refill(keep, nextExcluded);
      if (mine !== sequence) return;
      result = loaded;
      excluded = nextExcluded;
      selected = [];
      selecting = false;
      notice = replacementNotice(removed, loaded.shown - keep.length, loaded.shown < before);
      remember(activeQuery);
    } catch (e) {
      if (mine === sequence) replacementError = `Nothing was changed. ${e.message}`;
    } finally {
      if (mine === sequence) replacing = false;
    }
  }

  function refill(keep, banned, size = limit, diversity = varied) {
    return request(`/memories/replace?${activeQuery}&limit=${size}&varied=${diversity}`, { method: 'POST', body: { keep_ids: keep, exclude_ids: banned } });
  }

  async function resize() {
    if (!result || replacing || !Number.isInteger(countInput) || countInput < 1 || countInput > maxLimit) return;
    const mine = ++sequence;
    const size = countInput, diversity = varietyInput;
    const keep = size >= limit && diversity === varied ? slides.map(photo => photo.id) : [];
    replacing = true;
    countError = '';
    try {
      const loaded = await refill(keep, excluded, size, diversity);
      if (mine !== sequence) return;
      result = loaded;
      limit = size;
      varied = diversity;
      notice = albumNotice = replacementError = '';
      cancelSelection();
      remember(activeQuery);
    } catch (e) { if (mine === sequence) countError = `Selection unchanged. ${e.message}`; }
    finally { if (mine === sequence) replacing = false; }
  }

  function replacementNotice(removed, added, short) {
    return `Removed ${removed} from this memory; added ${added} replacement${added === 1 ? '' : 's'}.`
      + (short ? ' No more matching photos are available to fill the gaps.' : '');
  }

  async function openDetails() {
    const photo = current;
    if (!openPhoto || !photo || opening) return;
    opening = true;
    playing = false;
    detailsError = '';
    try { detailsError = await openPhoto(photo, slides, { before: closeShow, onclose: afterDetails }); }
    finally { opening = false; }
  }

  // Junked photos no longer belong to the memory, and a relabeled one may not either. Relabeled photos stay if the server still accepts them.
  async function afterDetails({ id, junked, changed }) {
    // Wait past the current key event so an Escape that closed the viewer cannot also cancel the slideshow reopened below.
    await new Promise(resolve => setTimeout(resolve, 0));
    if (destroyed || screen !== 'memory') return;
    const ids = slides.map(photo => photo.id);
    const at = Math.max(0, ids.indexOf(id));
    const dropped = ids.filter(value => junked.includes(value));
    const questioned = ids.filter(value => changed.includes(value) && !dropped.includes(value));
    if (dropped.length || questioned.length) {
      const stay = ids.filter(value => !dropped.includes(value));
      const mine = ++sequence;
      replacing = true;
      replacementError = '';
      notice = '';
      try {
        let loaded;
        try { loaded = await refill(stay, excluded); }
        catch (e) {
          if (!questioned.length) throw e;
          loaded = await refill(stay.filter(value => !questioned.includes(value)), excluded);
        }
        if (mine !== sequence) return;
        const next = layout(loaded.groups).slides.map(photo => photo.id);
        const removed = ids.filter(value => !next.includes(value)).length;
        const added = next.filter(value => !ids.includes(value)).length;
        result = loaded;
        selected = selected.filter(value => next.includes(value));
        if (removed) notice = replacementNotice(removed, added, loaded.shown < ids.length);
        remember(activeQuery);
      } catch (e) {
        if (mine === sequence) replacementError = `This memory could not be updated after your change. ${e.message}`;
        return;
      } finally {
        if (mine === sequence) replacing = false;
      }
    }
    await tick();
    if (!slides.length) memoryTop?.focus();
    else {
      const kept = slides.findIndex(photo => photo.id === id);
      openShow(kept >= 0 ? kept : Math.min(at, slides.length - 1), false);
    }
  }

  function resetSelection() {
    memories = new Map(memories);
    memories.delete(activeQuery);
    show();
  }

  function remember(query) {
    memories = new Map(memories).set(query, { result, excluded, notice, limit, varied });
  }

  async function openShow(start, play) {
    index = start;
    playing = play && !reducedMotion;
    failedId = null;
    motion = 'appear';
    view = 'slideshow';
    await tick();
    if (player && !player.open) player.showModal();
  }

  function closeShow() {
    playing = false;
    view = 'gallery';
    if (player?.open) player.close();
  }

  // Manual steps slide in from the side they come from; autoplay crossfades.
  function go(delta, kind = delta > 0 ? 'next' : 'prev') {
    motion = kind;
    index = step(index, delta, slides.length);
  }

  function schedule() {
    clearTimeout(timer);
    if (playing && view === 'slideshow' && slides.length > 1) {
      timer = setTimeout(() => { if (!document.hidden) go(1, 'fade'); else schedule(); }, seconds * 1000);
    }
  }

  function clearSlides() {
    settleTimers.forEach(clearTimeout);
    settleTimers.clear();
    layers = [];
  }

  // The previous photo stays until the next one has loaded, then both animate.
  function showSlide(photo) {
    if (!photo || photo.id === failedId) clearSlides();
    else layers = present(layers, photo.preview_url, layers.some(layer => layer.state === 'shown') ? motion : 'appear', photo);
  }

  function slideLoaded(key, node) {
    const wait = transitionTime(node);
    const next = arrive(layers, key);
    if (next === layers) return;
    failedId = null;
    layers = next;
    const settleTimer = setTimeout(() => { settleTimers.delete(settleTimer); layers = settle(layers, key); }, wait + 50);
    settleTimers.add(settleTimer);
  }

  function slideFailed(photo) {
    if (photo.id !== current?.id) return;
    failedId = photo.id;
    clearSlides();
  }

  function preload(photo) {
    if (photo) new Image().src = photo.preview_url;
  }

  function keydown(event) {
    if (view !== 'slideshow' || event.altKey || event.ctrlKey || event.metaKey) return;
    if (event.target instanceof HTMLSelectElement) return;
    if (event.key === 'ArrowRight') go(1);
    else if (event.key === 'ArrowLeft') go(-1);
    else if (event.key === ' ' && !(event.target instanceof HTMLButtonElement)) playing = !playing;
    else return;
    event.preventDefault();
  }

  function swipe(node) {
    let from = null;
    const down = event => { from = { x: event.clientX, y: event.clientY }; };
    const up = event => {
      if (!from) return;
      const dx = event.clientX - from.x;
      const dy = event.clientY - from.y;
      from = null;
      if (Math.abs(dx) > 50 && Math.abs(dx) > Math.abs(dy) * 1.5) go(dx < 0 ? 1 : -1);
    };
    const cancel = () => { from = null; };
    node.addEventListener('pointerdown', down);
    node.addEventListener('pointerup', up);
    node.addEventListener('pointercancel', cancel);
    return { destroy() {
      node.removeEventListener('pointerdown', down);
      node.removeEventListener('pointerup', up);
      node.removeEventListener('pointercancel', cancel);
    } };
  }

  function toggleFamily(id) {
    familyIds = familyIds.includes(id) ? familyIds.filter(value => value !== id) : [...familyIds, id];
  }

  onMount(setup);
  onDestroy(() => { destroyed = true; sequence += 1; clearTimeout(timer); settleTimers.forEach(clearTimeout); });
</script>

<svelte:window on:keydown={keydown}/>

<div class="settings-content memories">
  <MemorySuggestions {request} {memories} choose={openMemory} active={screen === 'home'}/>
  {#if screen === 'memory'}
  <div><button type="button" class="button small back-home" bind:this={memoryTop} on:click={home}><Icon name="back" size={16}/>All memories</button></div>
  {#if setupError}
    <p class="error-banner" role="alert">{setupError}</p>
    <div><button class="button small" on:click={setup}>Retry</button></div>
  {:else if setting}
    <p role="status">Loading…</p>
  {:else}
    <section class="panel controls" aria-label="Choose memories">
      <div class="modes" role="group" aria-label="Kind of memory">
        {#each MODES as item (item.id)}
          <button type="button" class="mode" aria-pressed={mode === item.id} on:click={() => mode = item.id}>{item.label}</button>
        {/each}
      </div>

      {#if mode === 'person_years' || mode === 'family'}
        {#if !people.length}
          <p class="hint">This needs named people. Name someone on the People page and they will appear here.</p>
          {#if navigate}<div><button type="button" class="button small" on:click={() => navigate('people')}>Go to People</button></div>{/if}
        {/if}
      {/if}

      {#if mode === 'person_years' && people.length}
        <label class="field">Person
          <select bind:value={personId}>
            {#each people as person (person.person_id)}<option value={person.person_id}>{person.name} ({person.photo_count})</option>{/each}
          </select>
        </label>
      {:else if mode === 'on_this_day'}
        <label class="field">Include photos from
          <select bind:value={windowDays}>
            <option value={0}>This exact day</option>
            <option value={3}>3 days either side</option>
            <option value={7}>7 days either side</option>
          </select>
        </label>
      {:else if mode === 'year_recap'}
        {#if years.length}
          <label class="field">Year
            <select bind:value={year}>
              {#each years as item (item.year)}<option value={item.year}>{item.year} ({item.count})</option>{/each}
            </select>
          </label>
        {:else}<p class="hint">No dated photos yet, so there is no year to show.</p>{/if}
      {:else if mode === 'family' && people.length}
        <fieldset class="field">
          <legend>Who should be in the photos? Choose up to {MAX_FAMILY}.</legend>
          <div class="family">
            {#each people as person (person.person_id)}
              <label class="check">
                <input type="checkbox" checked={familyIds.includes(person.person_id)}
                  disabled={!familyIds.includes(person.person_id) && familyIds.length >= MAX_FAMILY}
                  on:change={() => toggleFamily(person.person_id)}/>
                <span>{person.name}</span>
              </label>
            {/each}
          </div>
        </fieldset>
        <label class="field">Photos to show
          <select bind:value={match}>
            <option value="any">Anyone selected</option>
            <option value="all">Everyone selected together</option>
          </select>
        </label>
      {/if}
      {#if result}
        <form class="size-controls" on:submit|preventDefault={resize}>
          <label class="field">Photo limit<input type="number" min="1" max={maxLimit} required step="1" bind:value={countInput} disabled={replacing}/></label>
          <label class="field">Similar photos<select bind:value={varietyInput} disabled={replacing}>
            <option value={true}>Prefer variety</option><option value={false}>Include similar shots</option>
          </select></label>
          <button class="button" disabled={replacing || (countInput === limit && varietyInput === varied)}>Apply</button>
        </form>
        {#if countError}<p class="error-banner" role="alert">{countError}</p>{/if}
      {/if}
      <p class="hint">Photos are spread through time. Prefer variety skips similar shots from the same day. Undated photos are left out.</p>
    </section>

    {#if error}
      <p class="error-banner" role="alert">{error}</p>
      <div><button type="button" class="button small" on:click={show}>Retry</button></div>
    {:else if busy}
      <p role="status" class="status">Choosing photos…</p>
    {:else if result}
      <section class="result" aria-labelledby="memories-title">
        <div class="result-head">
          <div>
            <h2 id="memories-title">{result.title}</h2>
            <p class="hint">{result.note}</p>
            <p class="count" role="status">
              {#if slides.length}Showing {slides.length} of {result.total_matches} {result.total_matches === 1 ? 'photo' : 'photos'}{excluded.length ? ', with your changes' : result.truncated ? ', picked evenly' : ''}.
              {:else}No photos found.{/if}
            </p>
          </div>
          {#if slides.length}
            <button type="button" class="button primary play" disabled={replacing} on:click={() => openShow(0, true)}><Icon name="play" size={16}/>Slideshow</button>
          {/if}
        </div>
        <div class="selection-tools" aria-label="Edit this memory">
          {#if selecting}
            <span role="status">{selected.length} selected</span>
            <button type="button" class="button primary" disabled={!selected.length || replacing} on:click={replaceSelected}>
              {replacing ? 'Replacing…' : 'Remove & replace'}
            </button>
            <button type="button" class="button" disabled={replacing} on:click={cancelSelection}>Cancel</button>
          {:else if slides.length}
            <button type="button" class="button" disabled={replacing} on:click={() => selecting = true}>Select photos</button>
            <button type="button" class="button" disabled={replacing} on:click={() => { albumNotice = ''; albumIds = slides.map(photo => photo.id); }}>Save to album</button>
          {/if}
          {#if excluded.length || replacementError || countError || limit !== defaultLimit || !varied}
            <button type="button" class="button" disabled={replacing} on:click={resetSelection}>Reset selection</button>
          {/if}
          <p class="hint">Selection changes affect only this memory while Memories stays open. Saved albums stay in your library.</p>
        </div>
        {#if replacementError}<p class="error-banner" role="alert">{replacementError} Select Remove &amp; replace to retry, or reset the selection.</p>{/if}
        {#if notice}<p class="replacement-notice" role="status">{notice}</p>{/if}
        {#if albumNotice}<p role="status">{albumNotice}</p>{/if}
        {#each shown.groups as group (group.key)}
          <section class="group" aria-label={group.label}>
            <div class="group-heading"><h3>{group.label}</h3><span>{group.shown === group.total ? group.total : `${group.shown} of ${group.total}`}</span></div>
            <div class="tiles">
              {#each group.items as photo, offset (photo.id)}
                <button type="button" class="tile" class:selected={selected.includes(photo.id)} disabled={replacing}
                  aria-pressed={selecting ? selected.includes(photo.id) : undefined}
                  aria-label={selecting ? `Select ${caption(photo) || 'photo'} for replacement` : `Open ${caption(photo) || 'photo'} in the slideshow`}
                  on:click={() => selecting ? toggleSelected(photo.id) : openShow(group.start + offset, false)}>
                  <img use:mediaImage={photo.thumbnail_url} alt="" loading="lazy" width="256" height="256"/>
                  {#if selecting}<span class="selection-check"><Icon name={selected.includes(photo.id) ? 'check' : 'plus'} size={20}/></span>{/if}
                </button>
              {/each}
            </div>
          </section>
        {:else}
          <section class="panel empty" role="status"><h3>No photos for this selection</h3><p>{excluded.length ? 'All matching photos were removed from this memory. Reset the selection to bring them back.' : emptyHelp(result)}</p></section>
        {/each}
      </section>
    {:else if mode === 'family' && people.length}
      <p class="hint status">Choose at least one person to see photos.</p>
    {/if}
    {/if}
  {/if}
</div>

{#if albumIds}
  <MemoryAlbum {request} ids={albumIds} title={result.title} finish={message => { albumIds = null; albumNotice = message; }}/>
{/if}

<dialog bind:this={player} class="show" aria-label={result ? `Slideshow: ${result.title}` : 'Slideshow'} on:close={() => { if (!player.open) closeShow(); }}>
  {#if current}
    <header>
      <div class="show-title"><strong>{result.title}</strong><span>{index + 1} of {slides.length}</span></div>
      <div class="show-actions">
        {#if openPhoto}
          <button type="button" class="control" aria-label="Photo details" disabled={opening} on:click={openDetails}><Icon name="info" size={20}/><span>Details</span></button>
        {/if}
        <button type="button" class="control" aria-label="Close slideshow" on:click={closeShow}><Icon name="close" size={22}/></button>
      </div>
    </header>
    <div class="stage" use:swipe>
      {#if failedId === current.id}
        <p class="stage-error" role="alert">This photo could not be loaded.</p>
      {/if}
      {#each layers as layer (layer.key)}
        <img class="slide" data-state={layer.state} data-motion={layer.motion} use:mediaImage={layer.src} alt={layer.state === 'shown' ? caption(layer.data) || 'Photo' : ''}
          draggable="false" on:load={event => slideLoaded(layer.key, event.currentTarget)} on:mediaerror={() => slideFailed(layer.data)}/>
      {/each}
    </div>
    {#if detailsError}<p class="stage-error details-error" role="alert">{detailsError}</p>{/if}
    <p class="show-caption" aria-live={playing ? 'off' : 'polite'}>
      <span>{current.group}</span>
      <span>{caption(current)}</span>
    </p>
    <footer>
      <button type="button" class="control" aria-label="Previous photo" on:click={() => go(-1)}><Icon name="back" size={22}/></button>
      <button type="button" class="control wide" aria-label={playing ? 'Pause slideshow' : 'Play slideshow'} on:click={() => playing = !playing}>
        <Icon name={playing ? 'pause' : 'play'} size={20}/><span>{playing ? 'Pause' : 'Play'}</span>
      </button>
      <button type="button" class="control" aria-label="Next photo" on:click={() => go(1)}><Icon name="chevron" size={22}/></button>
      <label class="speed">Seconds each
        <select bind:value={seconds}>{#each SPEEDS as value}<option {value}>{value}</option>{/each}</select>
      </label>
    </footer>
  {/if}
</dialog>

<style>
  .memories { gap: 16px; }
  .back-home { min-height: 44px; }
  .selection-tools { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; position: sticky; top: 0; z-index: 2; background: var(--bg, #f6f7f3); padding: 10px; border: 1px solid var(--border); border-radius: 8px; }
  .selection-tools .button { min-height: 44px; }
  .selection-tools .hint { flex-basis: 100%; }
  .replacement-notice { margin: 0; font-size: 14px; }
  .tile.selected { outline: 3px solid #4b6543; outline-offset: -3px; }
  .selection-check { position: absolute; right: 6px; top: 6px; display: grid; place-items: center; border-radius: 50%; width: 32px; height: 32px; background: #fff; color: #3a5433; }
  .tile.selected .selection-check { background: #3a5433; color: #fff; }
  .controls { display: flex; flex-direction: column; gap: 14px; }
  .size-controls { display: flex; align-items: end; gap: 8px; flex-wrap: wrap; }
  .size-controls input { width: 85px; min-height: 44px; font-size: 16px; }
  .size-controls button { min-height: 44px; }
  .modes { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 8px; }
  .mode { min-height: 44px; padding: 8px 10px; border: 1px solid var(--border); border-radius: 8px; background: #fff; font-size: 13px; font-weight: 550; }
  .mode[aria-pressed="true"] { background: #4b6543; border-color: #4b6543; color: #fff; }
  .field { display: grid; gap: 6px; margin: 0; padding: 0; border: 0; min-width: 0; font-size: 13px; }
  .field legend { padding: 0; margin-bottom: 6px; }
  select { min-height: 44px; font-size: 16px; padding: 0 10px; width: 100%; max-width: 420px; }
  .family { display: grid; grid-template-columns: repeat(auto-fill, minmax(130px, 1fr)); gap: 0 12px; max-height: 288px; overflow-y: auto; padding: 0 10px; border: 1px solid var(--border); border-radius: 8px; }
  .check { display: flex; align-items: center; gap: 10px; min-height: 44px; font-size: 14px; }
  .check input { width: 20px; height: 20px; flex-shrink: 0; }
  .hint { margin: 0; color: #646a60; font-size: 12px; overflow-wrap: anywhere; }
  .status { margin: 0; }
  .result { display: flex; flex-direction: column; gap: 18px; }
  .result-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; flex-wrap: wrap; }
  .result-head > div { min-width: 0; flex: 1 1 220px; display: flex; flex-direction: column; gap: 4px; }
  h2 { margin: 0; font-size: 20px; overflow-wrap: anywhere; }
  .count { margin: 0; font-size: 13px; }
  .play { min-height: 44px; font-size: 13px; }
  .group-heading { display: flex; justify-content: space-between; align-items: baseline; gap: 12px; margin-bottom: 8px; }
  h3 { margin: 0; font-size: 15px; }
  .group-heading span { color: #646a60; font-size: 12px; }
  .tiles { display: grid; grid-template-columns: repeat(auto-fill, minmax(104px, 1fr)); gap: 6px; }
  .tile { position: relative; aspect-ratio: 1; padding: 0; border: 0; border-radius: 5px; overflow: hidden; background: #e9ede4; }
  .tile img { width: 100%; height: 100%; object-fit: cover; display: block; }
  .empty h3 { margin-bottom: 6px; }
  .empty p { margin: 0; }
  .error-banner { margin: 0; }

  dialog.show { width: 100%; height: 100%; max-width: none; max-height: none; margin: 0; padding: 0; border: 0; background: #161c15; color: #eee; overflow: hidden; }
  dialog.show[open] { display: flex; flex-direction: column; height: 100dvh; }
  dialog.show::backdrop { background: #161c15; }
  header, footer { display: flex; align-items: center; gap: 8px; padding: 8px 12px; flex-shrink: 0; }
  header { justify-content: space-between; }
  footer { justify-content: center; flex-wrap: wrap; padding-bottom: max(12px, env(safe-area-inset-bottom)); }
  .show-title { display: flex; flex-direction: column; min-width: 0; font-size: 13px; }
  .show-title strong { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .show-title span { color: #b9c2b3; }
  .control { display: inline-flex; align-items: center; justify-content: center; gap: 8px; min-width: 44px; min-height: 44px; padding: 0 12px; border: 1px solid #ffffff30; border-radius: 8px; background: #ffffff14; color: #fff; font-size: 14px; }
  .control:hover { background: #ffffff26; }
  .control:disabled { opacity: .6; }
  .show-actions { display: flex; gap: 8px; flex-shrink: 0; }
  .details-error { padding: 8px 14px 0; text-align: center; font-size: 13px; flex-shrink: 0; }
  .control.wide { min-width: 96px; }
  /* Definite tracks let the photo's percentage max sizes resolve against the stage instead of growing an auto row. */
  .stage { flex: 1; min-height: 0; display: grid; grid-template: minmax(0, 1fr) / minmax(0, 1fr); place-items: center; padding: 0 8px; overflow: hidden; touch-action: pan-y pinch-zoom; }
  .stage > * { grid-area: 1 / 1; }
  .slide { max-width: 100%; max-height: 100%; object-fit: contain; user-select: none; -webkit-user-drag: none; }
  /* Data attributes rather than classes: the app's global .next/.previous rules position lightbox buttons. */
  .slide:not([data-state=shown]) { pointer-events: none; }
  .slide[data-motion=next], .slide[data-motion=prev] { transition: transform 450ms cubic-bezier(.22, .61, .36, 1); }
  .slide[data-motion=fade] { transition: opacity 900ms ease-in-out; }
  .slide[data-motion=appear] { transition: opacity 250ms ease-out; }
  .slide[data-state=pending]:is([data-motion=fade], [data-motion=appear]), .slide[data-state=leaving][data-motion=fade] { opacity: 0; }
  .slide[data-state=pending][data-motion=next], .slide[data-state=leaving][data-motion=prev] { transform: translateX(100vw); }
  .slide[data-state=pending][data-motion=prev], .slide[data-state=leaving][data-motion=next] { transform: translateX(-100vw); }
  .stage-error { margin: 0; color: #f0d9ce; }
  .show-caption { display: flex; flex-direction: column; gap: 2px; margin: 0; padding: 8px 14px; flex-shrink: 0; text-align: center; font-size: 13px; color: #d6dcd1; overflow-wrap: anywhere; }
  .show-caption span:first-child { font-weight: 600; color: #fff; }
  .speed { display: flex; align-items: center; gap: 6px; font-size: 12px; color: #d6dcd1; }
  .speed select { width: auto; min-height: 44px; background: #fff; color: #292e28; }

  @media (max-width: 520px) {
    .modes { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  }
</style>
