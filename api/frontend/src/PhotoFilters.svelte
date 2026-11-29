<script>
  import { groupPlaces, regionKey, regionName, cityName } from './places.js';
  export let filter;
  export let albums;
  export let request;
  export let onapply;

  let picker;
  let draft = {};
  let state = '';
  let city = '';
  let places = [];
  let categories = [];
  let loading = false;
  let error = '';

  $: regions = groupPlaces(places, null).map(regionKey);
  $: selected = state ? JSON.parse(state) : null;
  $: concrete = selected && 'country' in selected && 'region' in selected;
  $: cities = selected ? groupPlaces(places, selected).filter(item => concrete || item.city).map(item => JSON.stringify(item.city)) : [];

  function stateName(key) {
    const { country, region } = JSON.parse(key);
    return [region === undefined ? 'All states or regions' : regionName(region),
      country === undefined ? 'All countries' : country || 'Unknown country'].join(', ');
  }
  const enabled = value => /^(true|1|yes|on|t|y)$/i.test(String(value));

  async function open() {
    draft = {
      album_id: String(filter.album_id ?? ''),
      label_id: String(filter.label_id ?? ''),
      visibility: filter.visibility || 'active',
      original_state: filter.original_state || '',
    };
    const exactCity = enabled(filter.exact_place);
    const exactState = exactCity || enabled(filter.exact_region);
    const omitted = exactState ? null : undefined;
    state = exactState || filter.country || filter.region || filter.city
      ? regionKey({ country: filter.country || omitted, region: filter.region || omitted }) : '';
    city = exactCity || filter.city ? JSON.stringify(filter.city || null) : '';
    error = '';
    loading = true;
    picker.showModal();
    try {
      const [locations, labels] = await Promise.all([request('/places?include_junk=true'), request('/categories')]);
      places = locations.items;
      categories = labels.items;
    } catch (e) { error = e.message; }
    finally { loading = false; }
  }

  function apply() {
    const next = Object.fromEntries(Object.entries(draft).filter(([key, value]) => value && !(key === 'visibility' && value === 'active')));
    if (selected) {
      Object.assign(next, selected);
      if (city) {
        next.city = JSON.parse(city);
        if (concrete) next.exact_place = true;
      } else if (selected.country === null || selected.region === null) {
        next.exact_region = true;
      }
    }
    picker.close();
    onapply(next);
  }
</script>

<button type="button" class="button subtle filter-trigger" aria-haspopup="dialog" disabled={loading} on:click={open}>Filters</button>
<dialog bind:this={picker} aria-labelledby="photo-filters-title">
  <form on:submit|preventDefault={apply}>
    <h2 id="photo-filters-title">Photo filters</h2>
    <p>These filters combine with the date range and any search terms or @mentions.</p>
    {#if error}<p class="danger" role="alert">{error}</p>{/if}
    <div class="filter-fields">
      <label>State or region
        <select bind:value={state} on:change={() => city = ''} disabled={loading || !!error}>
          <option value="">All places</option>
          {#each state && !regions.includes(state) ? [state, ...regions] : regions as key}<option value={key}>{stateName(key)}</option>{/each}
        </select>
      </label>
      {#if selected}
        <label>City
          <select bind:value={city} disabled={loading || !!error}>
            <option value="">All cities</option>
            {#each city && !cities.includes(city) ? [city, ...cities] : cities as key}<option value={key}>{cityName(JSON.parse(key))}</option>{/each}
          </select>
        </label>
      {/if}
      <label>Category
        <select bind:value={draft.label_id} disabled={loading || !!error}>
          <option value="">All categories</option>
          {#if draft.label_id && !categories.some(item => String(item.id) === draft.label_id)}<option value={draft.label_id}>Category {draft.label_id}</option>{/if}
          {#each categories as category}<option value={String(category.id)}>{category.name}</option>{/each}
        </select>
      </label>
      <label>Album
        <select bind:value={draft.album_id}>
          <option value="">All albums</option>
          {#if draft.album_id && !albums.some(item => String(item.id) === draft.album_id)}<option value={draft.album_id}>Album {draft.album_id}</option>{/if}
          {#each albums as album}<option value={String(album.id)}>{album.name}</option>{/each}
        </select>
      </label>
      <label>Visibility
        <select bind:value={draft.visibility}>
          <option value="active">Active photos</option>
          <option value="junk">Junk photos</option>
          <option value="all">Active and junk</option>
        </select>
      </label>
      <label>Original
        <select bind:value={draft.original_state}>
          <option value="">Any original state</option>
          <option value="present">Present</option>
          <option value="purged">Purged</option>
          <option value="unrecoverable">Unrecoverable</option>
        </select>
      </label>
    </div>
    <div class="button-row">
      <button type="button" class="button subtle" on:click={() => picker.close()}>Cancel</button>
      <button type="submit" class="button primary" disabled={loading || !!error}>Apply</button>
    </div>
  </form>
</dialog>

<style>
  .filter-trigger { min-height: 36px; padding: 6px 10px; }
  dialog { width: min(440px, calc(100% - 24px)); padding: 20px; border: 1px solid var(--border); border-radius: 12px; background: #fcfdf9; color: #536446; }
  dialog::backdrop { background: #18201270; }
  p { margin: 8px 0; font-size: 13px; }
  .filter-fields { display: grid; gap: 8px; margin: 16px 0; }
  label { display: grid; gap: 4px; font-size: 12px; min-width: 0; }
  select { width: 100%; min-height: 44px; font-size: 16px; }
  @media (max-width: 760px) {
    .filter-trigger { min-height: 44px; }
  }
</style>
