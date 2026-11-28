<script>
  import { onMount, onDestroy, tick } from 'svelte';
  import { mediaImage } from './mediaImage.js';
  export let request;
  export let navigate;
  let items = [], people = [], remaining = 0, batchSize = 0;
  let loading = true, busy = false, enabled = true, finished = false, disposed = false;
  let choice = '', error = '', warning = '', failedCrop = false, cropReady = false, heading;
  const dayFormat = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeZone: 'UTC' });
  $: current = items[0];
  onDestroy(() => { disposed = true; });

  function resetChoice() {
    choice = ''; cropReady = false; failedCrop = false;
  }
  async function load() {
    loading = true; finished = false; error = ''; warning = ''; resetChoice();
    try {
      const batch = await request('/blind-faces/queue', { method: 'POST' });
      if (disposed) return;
      items = batch.items; people = batch.people; enabled = batch.enabled;
      batchSize = items.length; remaining = batch.eligible - batchSize;
    } catch (e) { items = []; error = e.message; }
    finally { loading = false; }
  }
  onMount(() => { load(); });

  async function exposed(item) {
    if (item !== current || cropReady) return;
    cropReady = true;
    try { await request(`/blind-faces/${item.item_key}/exposed`, { method: 'POST' }); }
    catch (e) { if (!disposed) warning = `The exposure could not be recorded: ${e.message}`; }
  }
  async function answer(response) {
    if (busy || !current) return;
    const item = current;
    busy = true; error = '';
    try {
      await request(`/blind-faces/${item.item_key}/answer`, { method: 'POST', body: {
        response, ...(response === 'named' ? { person_id: Number(choice), save_to_library: true } : {}),
      } });
      if (disposed) return;
      resetChoice(); items = items.slice(1); finished = !items.length;
      await tick(); heading?.focus({ preventScroll: true });
    } catch (e) { if (!disposed) error = e.message; }
    finally { busy = false; }
  }
</script>

<div class="settings-content blind-faces">
  {#if error}
    <div class="error-banner" role="alert">{error}
      <button class="button small" on:click={load} disabled={loading || busy}>Reload review</button>
    </div>
  {/if}
  {#if warning}<p role="status">{warning}</p>{/if}
  {#if loading}<p role="status">Loading faces…</p>
  {:else if !enabled}<section class="panel">Blind face review is paused.</section>
  {:else if finished}
    <section class="panel"><h2 bind:this={heading} tabindex="-1">Batch complete</h2>
      <p>Your answers were saved for comparison. Any names you chose were also saved to those faces.</p>
      <button class="button primary" on:click={() => navigate('contribute')}>Choose another task</button>
      {#if remaining > 0}<button class="button" on:click={load}>Review another batch</button>{/if}
    </section>
  {:else if current}
    <section class="panel">
      <p class="muted">{batchSize - items.length + 1} of {batchSize} · Save name labels this face in your library. Other answers only count for comparison.</p>
      {#key current.item_key}
        <div class="photos">
          <img use:mediaImage={current.crop_url} alt="Face to identify" on:load={() => exposed(current)} on:mediaerror={() => failedCrop = true}/>
          <img use:mediaImage={current.thumbnail_url} alt="Context for the face"/>
        </div>
      {/key}
      <p class="muted capture-day">{#if current.capture_day}Taken <time datetime={current.capture_day}>{dayFormat.format(new Date(`${current.capture_day}T00:00:00Z`))}</time>{:else}Date unknown{/if}</p>
      {#if failedCrop}
        <p role="alert">The face preview could not load.
          <button class="button small" on:click={load} disabled={loading || busy}>Reload review</button>
        </p>
      {/if}
      <h2 tabindex="-1" bind:this={heading}>Who is this?</h2>
      <div class="choices">
        <select aria-label="Person in the face crop" bind:value={choice} disabled={busy || !cropReady}>
          <option value="">Choose a name…</option>
          {#each people as person (person.id)}<option value={String(person.id)}>{person.name}</option>{/each}
        </select>
        <button class="button primary" disabled={busy || !cropReady || !choice} on:click={() => answer('named')}>Save name</button>
        <button class="button" disabled={busy || !cropReady} on:click={() => answer('none')}>Nobody on the list</button>
        <button class="button" disabled={busy || !cropReady} on:click={() => answer('not_face')}>Not a face</button>
        <button class="button" disabled={busy} on:click={() => answer('unsure')}>Can't tell</button>
        <button class="button subtle" disabled={busy} on:click={() => answer('skipped')}>Skip</button>
      </div>
    </section>
  {:else if !error}<section class="panel">No blind face reviews are waiting.</section>{/if}
</div>

<style>
  .photos { display: grid; grid-template-columns: 2fr 3fr; gap: .5rem; max-width: 440px; }
  .photos img { width: 100%; height: min(32vw,160px); object-fit: contain; }
  .choices { display: grid; grid-template-columns: repeat(2,minmax(0,1fr)); gap: .4rem; max-width: 440px; }
  .choices select, .choices button { min-width: 0; min-height: 44px; }
  .blind-faces .panel { padding: .8rem; }
  .capture-day { margin: .4rem 0 0; }
  .blind-faces h2 { margin: .5rem 0; }
  @media (max-width: 760px) {
    .error-banner { margin: 0; padding: 4px 10px; align-items: center; justify-content: space-between; }
  }
</style>
