<script>
  import { onMount } from 'svelte';
  export let request;
  let days = [];
  let error = '';
  let loading = true;
  const format = new Intl.DateTimeFormat('en-US', { timeZone: 'UTC', year: 'numeric', month: 'short', day: 'numeric' });
  function group(entries) {
    const groups = [];
    for (const { date, text } of entries) {
      if (groups.at(-1)?.date === date) groups.at(-1).texts.push(text);
      else groups.push({ date, label: format.format(new Date(`${date}T00:00:00Z`)), texts: [text] });
    }
    return groups;
  }
  async function load() {
    loading = true;
    error = '';
    try { days = group((await request('/changelog')).entries); }
    catch (e) { error = e.message; days = []; }
    finally { loading = false; }
  }
  onMount(load);
</script>

<div class="settings-content changelog">
  {#if error}
    <p class="error-banner" role="alert">{error}</p>
    <div><button class="button small" on:click={load}>Retry</button></div>
  {:else if loading}<p role="status">Loading…</p>
  {:else}
    {#each days as day (day.date)}
      <section class="panel" aria-labelledby={`changelog-${day.date}`}>
        <h2 id={`changelog-${day.date}`}><time datetime={day.date}>{day.label}</time></h2>
        <ul>{#each day.texts as text}<li>{text}</li>{/each}</ul>
      </section>
    {:else}<section class="panel"><p>No changes yet.</p></section>{/each}
  {/if}
</div>

<style>
  h2 { margin: 0 0 10px; font-size: 14px; }
  ul { margin: 0; padding-left: 18px; display: flex; flex-direction: column; gap: 8px; }
  li { overflow-wrap: anywhere; }
  .error-banner { margin: 0; }
</style>
