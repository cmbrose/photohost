<script>
  import { onDestroy } from 'svelte';
  import { mediaImage } from './mediaImage.js';
  import { loadedFacePreview } from './facePreview.js';
  export let person;
  export let onchanged = () => {};
  export let disabled = false;
  export let request;
  export let additionalOnly = false;
  export let onclose = () => {};
  let open = false;
  let loading = false;
  let error = '';
  let suggestions = [];
  let additional = [];
  let showAdditional = false;
  $: visible = showAdditional ? additional : suggestions;
  $: additionalCount = additional.filter(item => !item.retired).length;
  let busy = null;
  let closeAfterSave = false;
  let destroyed = false;
  onDestroy(() => { destroyed = true; });

  function keepSlots(batch, incoming) {
    const current = new Map(incoming.map(item => [item.cluster_id, item]));
    const sameFace = item => !item.retired && current.get(item.cluster_id)?.face_id === item.face_id;
    if (!batch.some(sameFace)) return incoming;
    // Keep surviving cards under the same targets; show a fresh batch once these slots are exhausted.
    return batch.map(item => sameFace(item) ? current.get(item.cluster_id) : { ...item, retired: true });
  }
  async function loadSuggestions(preserveSlots = false) {
    const data = await request(`/people/${person.person_id}/suggestions`);
    suggestions = preserveSlots && !showAdditional ? keepSlots(suggestions, data.items) : data.items;
    const extra = data.additional_items ?? [];
    additional = preserveSlots && showAdditional ? keepSlots(additional, extra) : extra;
  }

  async function show() {
    if (!open) showAdditional = additionalOnly;
    open = true;
    if (loading) return;
    loading = true;
    error = '';
    try {
      await loadSuggestions();
    } catch (e) {
      error = e.message;
    } finally {
      loading = false;
    }
  }

  function close() {
    if (busy !== null) { closeAfterSave = true; return; }
    open = false; showAdditional = false; onclose();
  }
  function focusPanel(node) { node.focus(); }

  async function review(item, decision, button) {
    if (busy !== null || item.retired) return;
    busy = item.cluster_id;
    error = '';
    try {
      const sawPreview = (decision === 'yes' || item.replay_token) && loadedFacePreview(button.closest('article')?.querySelector('img'), item.face_id);
      if (item.replay_token && decision === 'yes' && !sawPreview)
        throw new Error('The face preview has not loaded. Reopen the dialog to try again.');
      await request(`/people/${person.person_id}/suggestions/${item.cluster_id}`, {
        method: 'POST', body: { decision, ...(item.replay_token ? { replay_token: item.replay_token, replay_list: showAdditional ? 'additional' : 'usual' } : {}),
          ...(sawPreview ? { preview_face_id: item.face_id } : {}) },
      });
      if (destroyed) return;
      const retire = candidate => candidate.cluster_id === item.cluster_id ? { ...candidate, retired: true } : candidate;
      suggestions = suggestions.map(retire);
      additional = additional.map(retire);
      if (decision === 'yes') onchanged(item.cluster_id);
      const exhausted = !(showAdditional ? additional : suggestions).some(candidate => !candidate.retired);
      const recheck = decision === 'yes' && (additional.some(candidate => !candidate.retired)
        || suggestions.some(candidate => !candidate.retired && candidate.replay_token));
      if (!closeAfterSave && (exhausted || recheck)) {
        await loadSuggestions(true);
      }
    } catch (e) {
      closeAfterSave = false;
      error = e.message;
    } finally {
      busy = null;
      if (closeAfterSave && !destroyed) { closeAfterSave = false; close(); }
    }
  }

</script>


<button class={additionalOnly ? 'button' : 'text-button'} disabled={disabled} on:click={show}>{additionalOnly ? `Review groups for ${person.name}` : `Is this ${person.name}?`}</button>
{#if open}
  <div class="modal-backdrop" role="presentation" on:click|self={close}>
    <div class="modal is-this" role="dialog" aria-modal="true" aria-label={`Is this ${person.name}?`} tabindex="-1"
         use:focusPanel on:keydown={event => event.key === 'Escape' && close()}>
      <header>
        <h2>Is this {person.name}?</h2>
        <button class="text-button" on:click={close}>Done</button>
      </header>
      <div class="suggestion-body">
        {#if loading}<p>Finding possible matches…</p>
        {:else if error}<p class="suggestion-error" role="alert">{error}</p>
          <button class="text-button" on:click={show}>Refresh suggestions</button>
        {:else}
          {#if !additionalOnly && (showAdditional || additionalCount)}
            <button class="text-button matches-switch" disabled={busy !== null} on:click={() => showAdditional = !showAdditional}>
              {showAdditional ? 'Back to usual matches' : `Additional groups from reviewed examples (${additionalCount})`}
            </button>
          {:else if !additionalOnly}
            <p class="matches-switch">No additional groups from reviewed examples for this person right now.</p>
          {/if}
          {#if !visible.some(item => !item.retired)}
            <p>{busy !== null ? 'Finding possible matches…' : showAdditional ? 'No additional groups to review.' : `No unknown faces look like ${person.name}.`}</p>
          {:else}
            <p class="review-hint">Yes assigns the whole group, not just the face shown.</p>
            <div class="suggestion-list">
              {#each visible as item (item.cluster_id)}
                <div class="suggestion-slot">
                  <svelte:element this={item.retired ? 'div' : 'article'} class="suggestion-card" class:retired={item.retired} inert={item.retired}>
                    <img use:mediaImage={`/photos/media/face/${item.face_id}?require_ready=true`} alt={`Possible match for ${person.name}`} loading="lazy"/>
                    <small>{item.taken_at_local ? item.taken_at_local.slice(0, 10) : 'No date'}</small>
                    <span class="match-source">{item.source === 'reviewed_examples' ? 'From reviewed examples' : 'Visual match'}</span>
                    <div>
                      <button class="button small primary" disabled={busy !== null} on:click={e => review(item, 'yes', e.currentTarget)}>{busy === item.cluster_id ? '…' : 'Yes'}</button>
                      <button class="button small subtle" disabled={busy !== null} on:click={e => review(item, 'no', e.currentTarget)}>No</button>
                    </div>
                  </svelte:element>
                  {#if item.retired}<span class="slot-notice">No longer waiting</span>{/if}
                </div>
              {/each}
            </div>
          {/if}
        {/if}
      </div>
    </div>
  </div>
{/if}

<style>
  .is-this { width: min(760px, 100%); height: min(640px, 100%); overflow: hidden; display: flex; flex-direction: column; padding: 20px; text-align: left; }
  .is-this header { display: flex; flex: none; align-items: flex-start; justify-content: space-between; gap: 12px; margin-bottom: 14px; }
  .is-this h2 { margin: 0; min-width: 0; max-height: 3.6em; overflow-y: auto; overflow-wrap: anywhere; }
  .suggestion-body { flex: 1; min-height: 0; overflow-y: auto; overflow-anchor: none; scrollbar-gutter: stable; }
  .suggestion-body > p { margin: 0; }
  .suggestion-body > .review-hint { margin-bottom: 10px; }
  .suggestion-body > .matches-switch { display:flex; align-items:center; min-height: 44px; margin:0 0 6px; }
  .suggestion-error { color: #a96051; }
  .suggestion-list { display: grid; grid-template-columns: repeat(auto-fill, minmax(120px, 1fr)); gap: 12px; }
  .suggestion-slot { position:relative; min-width:0; }
  .retired { visibility:hidden; pointer-events:none; }
  .slot-notice { position:absolute; inset:0; display:grid; place-items:center; color:var(--muted); font-size:12px; }
  .suggestion-list img { display: block; width: 100%; aspect-ratio: 1; object-fit: cover; border-radius: 8px; background: #edf1e8; }
  .suggestion-list small { display: block; padding: 4px 1px 6px; color: #9aa28e; font-size: 10px; white-space: nowrap; }
  .match-source { display: block; min-height:2.5em; margin-bottom: 5px; font-size: 12px; color: #485240; }
  .suggestion-card > div { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; }
  .suggestion-list .button { min-width: 0; padding: 6px 0; min-height: 30px; justify-content: center; white-space: nowrap; }
  @media (max-width:760px) {
    .is-this { height:100%; }
    .suggestion-list { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .suggestion-list small { font-size: 12px; white-space: normal; }
    .suggestion-list .button { min-height: 44px; font-size: 14px; }
    .is-this header > button { flex-shrink: 0; }
  }
</style>