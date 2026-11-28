<script>
  import { onMount, onDestroy } from 'svelte';
  import IsThis from './IsThis.svelte';
  import { nextAdditionalGroups } from './additionalGroups.js';
  export let request;
  let people = [], next = null, loading = true, enabled = true, error = '';
  let lookup;
  onDestroy(() => lookup?.abort());

  async function load(after = null) {
    lookup?.abort();
    const check = lookup = new AbortController();
    loading = true; error = '';
    try {
      const data = await nextAdditionalGroups(request, after, check.signal);
      if (check.signal.aborted) return;
      enabled = data.enabled;
      people = after === null || !enabled ? data.items : [...people, ...data.items];
      next = data.next_cursor;
    } catch (e) { if (!check.signal.aborted) error = e.message; }
    finally { if (!check.signal.aborted) loading = false; }
  }
  onMount(() => { load(); });
</script>

<div class="settings-content">
  <section class="panel">
    <h2>Groups from reviewed examples</h2>
    <p>These are extra matches for people you’ve already named, beyond their usual “Is this person?” suggestions. Nothing is named unless you choose Yes.</p>
    {#if loading}<p role="status">Looking for additional groups…</p>
    {:else if error}<p role="alert">{error}</p>
    {:else if !enabled}<p>Suggestions from reviewed examples are paused.</p>
    {:else if !people.length}
      <p>No additional groups are waiting right now.</p>
    {/if}
    {#each people as person (person.person_id)}
      <div class="person">
        <IsThis {request} {person} additionalOnly disabled={loading || !!error} onclose={() => load()}/>
        <span>{person.count} {person.count === 1 ? 'group' : 'groups'} to review</span>
      </div>
    {/each}
    {#if enabled && next !== null && !error}
      <button class="button" disabled={loading} on:click={() => load(next)}>Check more people</button>
    {/if}
    <button class="button subtle" disabled={loading} on:click={() => load()}>{error ? 'Try again' : 'Refresh groups'}</button>
  </section>
</div>

<style>
  .person { display:flex; flex-wrap:wrap; align-items:center; gap:.75rem; margin:.75rem 0; }
</style>
