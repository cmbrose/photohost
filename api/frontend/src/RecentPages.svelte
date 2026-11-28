<script>
  import Icon from './Icon.svelte';
  export let previous;
  export let title;
</script>

{#if previous.length}
  <nav aria-label="Recent pages">
    <ol class:multiple={previous.length > 1} style:--stops={previous.length}>
      {#each previous as label, i}
        <li>
          <button aria-label={`Return to ${label}`} title={label} on:click={() => history.go(i - previous.length)}>{label}</button>
          <Icon name="chevron" size={14}/>
        </li>
      {/each}
      <li aria-current="page"><h1>{title}</h1></li>
    </ol>
  </nav>
{:else}
  <h1>{title}</h1>
{/if}

<style>
  nav { min-width: 0; max-width: 100%; }
  ol { display: flex; align-items: center; gap: 4px; list-style: none; margin: 0; padding: 0; }
  li { display: flex; align-items: center; min-width: 0; gap: 4px; }
  li :global(svg) { flex-shrink: 0; color: var(--green); }
  button { display: block; min-width: 44px; min-height: 44px; width: auto; overflow: hidden;
    text-overflow: ellipsis; white-space: nowrap; padding: 0 3px; color: var(--green); text-decoration: underline; }
  h1 { overflow-wrap: anywhere; }
  @media (max-width: 760px) {
    ol.multiple { display: grid; grid-template-columns: repeat(var(--stops), minmax(0, max-content)); row-gap: 0; }
    .multiple li:last-child { grid-column: 1 / -1; }
  }
</style>
