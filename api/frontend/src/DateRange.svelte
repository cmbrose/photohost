<script>
  import Icon from './Icon.svelte';
  import { dateRangeLabel } from './dateRange.js';

  export let start = '';
  export let end = '';
  export let month = '';
  export let onapply;

  let picker;
  let draftStart = '';
  let draftEnd = '';
  let reversed = false;
  $: rangeLabel = dateRangeLabel(start, end, month);

  function open() {
    draftStart = start;
    draftEnd = end;
    if (month && !start && !end) {
      draftStart = `${month}-01`;
      const last = new Date(`${draftStart}T00:00:00Z`);
      last.setUTCMonth(last.getUTCMonth() + 1, 0);
      draftEnd = last.toISOString().slice(0, 10);
    }
    reversed = false;
    picker.showModal();
  }

  function apply(event) {
    event.preventDefault();
    if (!draftStart && !draftEnd) return clear();
    reversed = !!(draftStart && draftEnd && draftStart > draftEnd);
    if (reversed) return;
    picker.close();
    onapply({ ...(draftStart && { start_date: draftStart }), ...(draftEnd && { end_date: draftEnd }) });
  }

  function clear() {
    picker.close();
    if (start || end || month) onapply({});
  }
</script>

<button type="button" class="button subtle date-trigger" aria-label={rangeLabel ? `Dates: ${rangeLabel}` : 'All dates'} aria-haspopup="dialog" on:click={open}>
  <Icon name="calendar" size={16}/>
  <span class="range-label">{rangeLabel || 'All dates'}</span><span class="compact-label">Dates</span>
</button>

<dialog bind:this={picker} aria-labelledby="date-range-title">
  <form on:submit={apply}>
    <h2 id="date-range-title">Date range</h2>
    <p>Leave either date blank for an open-ended range.</p>
    <div class="date-fields">
      <label>Start date <input type="date" min="0001-01-01" max="9999-12-31" bind:value={draftStart} on:input={() => reversed = false}/></label>
      <label>End date <input type="date" min="0001-01-01" max="9999-12-31" bind:value={draftEnd} on:input={() => reversed = false}
        aria-invalid={reversed || undefined} aria-describedby={reversed ? 'date-range-error' : undefined}/></label>
    </div>
    {#if reversed}<p id="date-range-error" role="alert">End date must be on or after start date.</p>{/if}
    <div class="date-actions">
      <button type="button" class="text-button" on:click={clear}>All dates</button>
      <button type="button" class="button subtle" on:click={() => picker.close()}>Cancel</button>
      <button type="submit" class="button primary">Apply</button>
    </div>
  </form>
</dialog>

<style>
  .date-trigger { margin-left: auto; min-height: 36px; padding: 6px 10px; white-space: normal; }
  .compact-label { display: none; }
  dialog {
    width: min(390px, calc(100% - 24px));
    padding: 20px;
    border: 1px solid var(--border);
    border-radius: 12px;
    background: #fcfdf9;
    color: #536446;
    box-shadow: 0 16px 48px #15200e30;
  }
  dialog::backdrop { background: #18201270; }
  .date-fields { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; margin: 16px 0; }
  label { display: grid; gap: 5px; font-size: 12px; }
  input { width: 100%; min-width: 0; min-height: 44px; font-size: 16px; }
  p { font-size: 13px; margin: 8px 0; }
  [role="alert"] { color: #9b6053; }
  .date-actions { display: flex; align-items: center; gap: 8px; }
  .date-actions button { min-height: 44px; }
  .date-actions .text-button { margin-right: auto; padding-inline: 8px; }
  @media (max-width: 380px) {
    .date-fields { grid-template-columns: 1fr; }
  }
  @media (max-width: 760px) {
    .date-trigger { min-height: 44px; }
    :global(.timeline-toolbar) .date-trigger { margin-left: 0; gap: 5px; padding-inline: 8px; }
    :global(.timeline-toolbar) .range-label { display: none; }
    :global(.timeline-toolbar) .compact-label { display: inline; }
  }
  @media (max-width: 350px) {
    :global(.timeline-toolbar) .date-trigger :global(svg) { display: none; }
  }
</style>
