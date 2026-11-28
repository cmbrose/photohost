<script>
  import { onMount } from 'svelte';
  import Icon from './Icon.svelte';

  export let photo;
  export let onbrowse = () => {};
  export let request;
  let categories = photo.labels;
  let available = [];
  let name = '';
  let busy = false;
  let error = '';

  onMount(async () => {
    try { available = (await request('/labels')).items; }
    catch (e) { error = e.message; }
  });

  async function review(categoryName, decision) {
    if (busy) return;
    busy = true;
    error = '';
    try {
      await request(`/photos/${photo.id}/categories`, {
        method: 'POST', body: { name: categoryName, decision },
      });
      categories = (await request(`/photos/${photo.id}`)).labels;
      available = (await request('/labels')).items;
      name = '';
    } catch (e) {
      error = e.message;
    } finally {
      busy = false;
    }
  }
</script>

<section aria-label="Photo categories">
  <h3>Categories</h3>
  <div class="category-pills">
    {#each categories.filter(category => category.included) as category (category.id)}
      <div class="category">
        <button class="category-name" title={category.name} on:click={() => onbrowse(category)}>{category.name}</button>
        {#if category.decision !== 'added'}
          <span class="model-indicator" role="img" aria-label="Model suggestion" title="Model suggestion"><Icon name="sparkles" size={12}/></span>
          <button class="category-action" disabled={busy} on:click={() => review(category.name, 'added')} aria-label={`Confirm ${category.name}`} title={`Confirm ${category.name}`}><Icon name="thumbsup" size={14}/></button>
        {/if}
        <button class="category-action" disabled={busy} on:click={() => review(category.name, 'removed')} aria-label={`Remove ${category.name}`} title={`Remove ${category.name}`}><Icon name={category.decision === 'added' ? 'close' : 'thumbsdown'} size={14}/></button>
      </div>
    {/each}
  </div>
  {#if !categories.some(category => category.included)}<p class="hint">No categories yet.</p>{/if}
  <form on:submit|preventDefault={() => review(name.trim(), 'added')}>
    <label for={`category-name-${photo.id}`}>Add or create a category</label>
    <div class="add-category">
      <input id={`category-name-${photo.id}`} list={`category-options-${photo.id}`} bind:value={name} maxlength="160" required placeholder="Category name"/>
      <datalist id={`category-options-${photo.id}`}>
        {#each available as category}<option value={category.name}></option>{/each}
      </datalist>
      <button class="button small" disabled={busy || !name.trim()} type="submit">Add</button>
    </div>
  </form>
  {#if categories.some(category => category.decision === 'removed')}
    <details><summary>Removed categories</summary>
      <div class="category-pills removed-categories">
        {#each categories.filter(category => category.decision === 'removed') as category (category.id)}
          <div class="category"><span class="removed-name" title={category.name}>{category.name}</span><button class="category-action" disabled={busy} on:click={() => review(category.name, 'added')} aria-label={`Restore ${category.name}`} title={`Restore ${category.name}`}><Icon name="refresh" size={14}/></button></div>
        {/each}
      </div>
    </details>
  {/if}
  {#if error}<p class="danger" role="alert">{error}</p>{/if}
</section>

<style>
  .hint { color: #9aa28e; font-size: 12px; }
  .category-pills { display: flex; flex-wrap: wrap; gap: 6px; }
  .category { display: inline-flex; align-items: center; max-width: 100%; min-width: 0; padding-right: 3px; border-radius: 6px; background: #eaf0df; color: #657e4e; font-size: 11px; }
  .category-name, .removed-name { min-width: 0; padding: 5px 8px; font: inherit; color: inherit; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .category-name { min-height: 28px; background: none; text-align: left; }
  .model-indicator { display: inline-flex; flex-shrink: 0; margin-right: 3px; color: #8d9d7d; }
  .category-action { display: inline-flex; align-items: center; justify-content: center; flex-shrink: 0; width: 24px; height: 28px; padding: 0; border-radius: 4px; color: inherit; background: none; }
  .category-action:hover:not(:disabled), .category-name:hover { background: #dce7d3; }
  .removed-categories { margin-top: 8px; }
  form { margin: 12px 0; }
  label { display: block; font-size: 10px; color: #a1aa96; margin-bottom: 6px; }
  .add-category { display: flex; gap: 8px; }
  input { min-width: 0; flex: 1; }
  summary { cursor: pointer; font-size: 12px; }
  @media (pointer:coarse) {
    .category { font-size: 12px; }
    .category-name { min-height: 44px; }
    .category-action { width: 44px; height: 44px; }
  }
</style>
