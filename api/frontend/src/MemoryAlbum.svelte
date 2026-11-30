<script>
  import { onMount } from 'svelte';

  export let request;
  export let ids;
  export let title;
  export let finish;
  let modal;
  let albums = [];
  let target = '';
  let name = title.slice(0, 160);
  let loading = true;
  let loadError = '';
  let error = '';
  let saving = false;
  let message = '';

  async function load() {
    loading = true;
    loadError = '';
    try {
      albums = (await request('/albums')).items;
      if (!albums.length) target = 'name';
    } catch (e) { loadError = e.message; }
    finally { loading = false; }
  }

  async function save() {
    if (saving || !target || (target === 'name' && !name.trim())) return;
    saving = true;
    error = '';
    try {
      const album = albums.find(item => item.id === target);
      const saved = await request('/albums/save-selection', { method: 'POST', body: {
        photo_ids: ids, name: target === 'name' ? name.trim() : album.name, create_if_missing: target === 'name',
      } });
      message = `${saved.name}: ${saved.added} added, ${saved.already_present} already in the album.`;
      modal.close();
    } catch (e) { error = `Save not confirmed. ${e.message} You can retry the same album without adding photos twice.`; }
    finally { saving = false; }
  }

  onMount(() => { modal.showModal(); load(); });
</script>

<dialog bind:this={modal} aria-labelledby="memory-album-title" on:cancel={event => { if (saving) event.preventDefault(); }} on:close={() => finish(message)}>
  <form on:submit|preventDefault={save}>
    <h3 id="memory-album-title">Save to album</h3>
    <p>{ids.length} {ids.length === 1 ? 'photo' : 'photos'} from this memory</p>
    {#if loading}<p role="status">Loading albums…</p>
    {:else if loadError}<p role="alert">{loadError}</p><button class="button" type="button" on:click={load}>Retry albums</button>
    {:else}
      <label>Destination by name
        <select bind:value={target} disabled={saving}>
          <option value="">Choose an album</option>
          {#each albums as album}<option value={album.id}>{album.name}</option>{/each}
          <option value="name">Use or create by name</option>
        </select>
      </label>
      {#if target === 'name'}<label>Album name<input required maxlength="160" bind:value={name} disabled={saving}/></label>{/if}
    {/if}
    {#if error}<p class="error-banner" role="alert">{error}</p>{/if}
    <div><button class="button" type="button" disabled={saving} on:click={() => modal.close()}>Cancel</button>
      <button class="button primary" disabled={saving || loading || loadError || !target || (target === 'name' && !name.trim())}>{saving ? 'Saving…' : 'Save photos'}</button></div>
  </form>
</dialog>

<style>
  dialog { width: min(400px, calc(100% - 32px)); max-height: 90dvh; padding: 18px; border: 1px solid var(--border); border-radius: 12px; }
  dialog::backdrop { background: #0008; }
  form, label { display: grid; gap: 8px; }
  form { gap: 14px; }
  h3, p { margin: 0; overflow-wrap: anywhere; }
  select, input, button { min-height: 44px; min-width: 0; font-size: 16px; }
</style>
