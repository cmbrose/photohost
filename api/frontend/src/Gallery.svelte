<script>
  import { onMount } from 'svelte';
  import Icon from './Icon.svelte';
  import { mediaImage } from './mediaImage.js';
  export let photos = [];
  export let selected = new Set();
  export let onopen = () => {};
  export let onselect = () => {};
  export let onmore = () => {};
  export let loading = false;
  export let hasMore = false;
  export let grouped = true;
  let viewport;
  let width = 900;
  let top = 0;
  let viewHeight = 700;
  $: columns = Math.max(2, Math.floor(width / 205));
  $: tile = (width - (columns - 1) * 10) / columns;
  $: blocks = layout(photos, columns, tile, grouped);
  $: height = blocks.length ? blocks[blocks.length - 1].bottom : 0;
  $: visible = blocks.filter(b => b.bottom > top - 400 && b.y < top + viewHeight + 400);
  function layout(items, cols, size, groups) {
    const result = [];
    let y = 0;
    let index = 0;
    let lastMonth = null;
    while (index < items.length) {
      const month = (items[index].sort_at || '').slice(0, 7);
      if (groups && month !== lastMonth) {
        result.push({ type: 'heading', key: `h-${month}`, month, y, bottom: y + 65 });
        y += 65;
        lastMonth = month;
      }
      const row = [];
      while (index < items.length && row.length < cols && (!groups || (items[index].sort_at || '').slice(0, 7) === month)) {
        row.push(items[index++]);
      }
      result.push({ type: 'row', key: `r-${row[0].id}`, items: row, y, bottom: y + size + 10 });
      y += size + 10;
    }
    return result;
  }
  function monthLabel(value) {
    if (!/^\d{4}-\d{2}$/.test(value)) return 'Undated';
    return new Date(`${value}-15T12:00:00`).toLocaleDateString(undefined, { month: 'long', year: 'numeric' });
  }
  function scroll() {
    top = viewport.scrollTop;
    if (top + viewHeight > height - 650 && hasMore && !loading) onmore();
  }
  onMount(() => {
    const observer = new ResizeObserver(([entry]) => {
      width = entry.contentRect.width;
      viewHeight = entry.contentRect.height;
    });
    observer.observe(viewport);
    return () => observer.disconnect();
  });
</script>

<div class="gallery-viewport" bind:this={viewport} on:scroll={scroll}>
  <div class="gallery-space" style:height={`${height}px`}>
    {#each visible as block (block.key)}
      <div class="gallery-block" style:top={`${block.y}px`}>
        {#if block.type === 'heading'}
          <div class="month-heading"><h2>{monthLabel(block.month)}</h2><span>{photos.filter(p => (p.sort_at || '').slice(0, 7) === block.month).length} photos</span></div>
        {:else}
          <div class="photo-row" style:grid-template-columns={`repeat(${columns}, minmax(0, 1fr))`}>
            {#each block.items as photo (photo.id)}
              <div class:selected={selected.has(photo.id)} class="photo-tile" style:height={`${tile}px`}>
                <button class="photo-open" aria-label={`Open photo from ${photo.sort_at || 'unknown date'}`} on:click={() => selected.size ? onselect(photo.id) : onopen(photo)}>
                  <img use:mediaImage={photo.thumbnail_url} alt={`Photo ${photo.id}`} loading="lazy" />
                  {#if photo.original_state !== 'present'}<span class="tile-state">{photo.original_state}</span>{/if}
                </button>
                <button class="select-photo" class:checked={selected.has(photo.id)} aria-label={`${selected.has(photo.id) ? 'Deselect' : 'Select'} photo ${photo.id}`} aria-pressed={selected.has(photo.id)} on:click={() => onselect(photo.id)}>
                  {#if selected.has(photo.id)}<Icon name="check" size={15}/>{/if}
                </button>
              </div>
            {/each}
          </div>
        {/if}
      </div>
    {/each}
  </div>
  {#if hasMore}<div class="load-more"><button class="button subtle" disabled={loading} on:click={onmore}>{loading ? 'Loading photographs…' : 'Load more photographs'}</button></div>{/if}
</div>
