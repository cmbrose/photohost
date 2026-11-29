<script>
  import { onDestroy, onMount } from 'svelte';
  import Icon from './Icon.svelte';
  import { mediaImage } from './mediaImage.js';
  import { MODES, localDate, memoryQuery } from './memories.js';

  export let request;
  export let choose;
  export let active = true;
  export let memories = new Map();
  let sections = [];
  let loading = true;
  let error = '';
  let rotating = !(typeof matchMedia === 'function' && matchMedia('(prefers-reduced-motion: reduce)').matches);
  let frame = 0;
  let timer;
  let version = 0;

  $: schedule(active, rotating);

  function schedule() {
    clearInterval(timer);
    if (active && rotating) timer = setInterval(() => { if (!document.hidden) frame += 1; }, 6000);
  }

  function savedCard(card, savedMemories) {
    const params = card.params;
    const key = memoryQuery({ mode: params.mode, personId: params.person_id, familyIds: params.person_ids ?? [],
      match: params.match ?? 'any', windowDays: params.window_days ?? 3, year: params.year, today: localDate() });
    const saved = savedMemories.get(key);
    return saved ? { ...card, total_matches: saved.result.total_matches,
      previews: saved.result.groups.flatMap(group => group.items).slice(0, 4) } : card;
  }

  async function load() {
    const mine = ++version;
    loading = true;
    error = '';
    try {
      const loaded = await request(`/memories/suggestions?date=${localDate()}`);
      if (mine === version) sections = loaded.sections;
    } catch (e) {
      if (mine === version) error = e.message;
    } finally {
      if (mine === version) loading = false;
    }
  }

  onMount(load);
  onDestroy(() => { version += 1; clearInterval(timer); });
</script>

<div class="landing" hidden={!active}>
  <div class="intro">
    <button type="button" class="button small motion" on:click={() => rotating = !rotating}>
      <Icon name={rotating ? 'pause' : 'play'} size={16}/>{rotating ? 'Pause previews' : 'Play previews'}
    </button>
  </div>
  {#if loading}<p role="status">Finding memories…</p>{/if}
  {#if error}
    <p class="error-banner" role="alert">{error}</p>
    <div><button type="button" class="button small" on:click={load}>Retry previews</button></div>
  {/if}
  {#each MODES as mode (mode.id)}
    {@const cards = (sections.find(section => section.mode === mode.id)?.cards ?? []).map(card => savedCard(card, memories))}
    <section class="memory-row" aria-labelledby={`suggested-${mode.id}`}>
      <h3 id={`suggested-${mode.id}`}>{mode.label}</h3>
      {#if mode.id === 'family'}<p class="hint">Pairs of your most-photographed people, not inferred family.</p>{/if}
      {#if !loading && !error && !cards.length}
        <p class="hint">{mode.id === 'person_years' || mode.id === 'family'
          ? 'Not enough named people with dated photos for suggestions yet.'
          : 'No dated photos for suggestions of this kind yet.'}</p>
      {/if}
      {#if loading}
        <div class="loading-cover" aria-hidden="true"></div>
      {:else}
      <div class="card-strip" aria-label={`${mode.label} suggestions`}>
        {#each cards as card, index}
          <button type="button" class="memory-card" on:click={() => choose(card.params)}>
            <span class="cover">
              {#if card.previews.length}
                <img use:mediaImage={card.previews[(frame + index) % card.previews.length].thumbnail_url} alt="" loading="lazy" width="256" height="256"/>
              {/if}
              <span class="cover-icon"><Icon name="play" size={22}/></span>
            </span>
            <span class="card-title">{card.title}</span>
            <span class="card-note">{card.total_matches ? `${card.total_matches} ${card.total_matches === 1 ? 'photo' : 'photos'}` : 'No photos left - open to reset'}</span>
          </button>
        {/each}
        <button type="button" class="memory-card create-card" aria-label={`Create your own: ${mode.label}`} on:click={() => choose({ mode: mode.id })}>
          <span class="cover blurred">
            {#if cards[0]?.previews.length}
              <img use:mediaImage={cards[0].previews[0].thumbnail_url} alt="" loading="lazy" width="256" height="256"/>
            {/if}
            <span class="create-icon"><Icon name="plus" size={32}/></span>
          </span>
          <span class="card-title">Create your own</span>
          <span class="card-note">Choose your people or dates</span>
        </button>
      </div>
      {/if}
    </section>
  {/each}
</div>

<style>
  .landing { display: flex; flex-direction: column; gap: 28px; min-width: 0; }
  .landing[hidden] { display: none; }
  .intro { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
  h3 { font-size: 18px; margin: 0; }
  p { margin: 0; }
  .motion { min-height: 44px; }
  .hint, .card-note { color: #646a60; font-size: 13px; }
  .memory-row { display: flex; flex-direction: column; gap: 10px; min-width: 0; }
  .loading-cover { width: 232px; height: 255px; border-radius: 12px; background: #e9ede4; }
  .card-strip { display: flex; gap: 14px; overflow-x: auto; scroll-snap-type: x proximity; scroll-padding-inline: 4px; padding: 4px 4px 14px; }
  .memory-card { flex: 0 0 232px; display: flex; flex-direction: column; align-items: stretch; gap: 7px; padding: 0 0 10px; border: 0; background: transparent; text-align: left; scroll-snap-align: start; border-radius: 12px; }
  .cover { position: relative; display: grid; place-items: center; aspect-ratio: 1.18; border-radius: 12px; overflow: hidden; background: linear-gradient(135deg, #c3ccb8, #647b62); }
  .cover img { display: block; width: 100%; height: 100%; object-fit: cover; position: absolute; inset: 0; }
  .cover-icon { position: absolute; bottom: 12px; right: 12px; display: grid; place-items: center; width: 38px; height: 38px; border-radius: 50%; color: #fff; background: #182414bf; }
  .card-title { font-size: 15px; font-weight: 650; overflow-wrap: anywhere; }
  .blurred img { filter: blur(9px); transform: scale(1.12); opacity: .65; }
  .create-icon { z-index: 1; display: grid; place-items: center; width: 64px; height: 64px; border-radius: 50%; background: #fff; color: #3a5433; }
  .create-card .cover { border: 1px solid #c6cfbe; }
</style>
