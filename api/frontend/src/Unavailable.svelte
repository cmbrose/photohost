<script>
  import { onDestroy, onMount, tick } from 'svelte';
  import Icon from './Icon.svelte';
  import { backAround, loadNotice, probeReady } from './outage.js';

  export let onrecovered;
  // Stays false until the first check fails, so a request that failed once does not flash this screen.
  export let visible = false;

  let notice = null;
  let checking = false;
  let checkedAt = null;
  let heading;
  let previous = null;
  let delay = 3000;
  let timer = 0;
  let alive = true;
  $: back = backAround(notice, checkedAt ?? new Date());

  async function check() {
    if (checking) return;
    checking = true;
    clearTimeout(timer);
    const result = await probeReady();
    if (!alive) return;
    checking = false;
    checkedAt = new Date();
    if (result.ok) {
      const restore = visible ? previous : null;
      onrecovered(result.build);
      await tick();
      if (restore?.isConnected) restore.focus({ preventScroll: true });
      return;
    }
    if (!visible) {
      previous = document.activeElement;
      visible = true;
      await tick();
      heading?.focus({ preventScroll: true });
    }
    notice = await loadNotice();
    if (!alive) return;
    delay = Math.min(Math.round(delay * 1.5), 15000);
    timer = setTimeout(check, delay);
  }
  function checkNow() {
    delay = 3000;
    check();
  }
  const onVisible = () => { if (!document.hidden) check(); };

  onMount(() => {
    document.addEventListener('visibilitychange', onVisible);
    window.addEventListener('online', check);
    check();
  });
  onDestroy(() => {
    alive = false;
    clearTimeout(timer);
    document.removeEventListener('visibilitychange', onVisible);
    window.removeEventListener('online', check);
  });
</script>

{#if visible}
  <div class="outage" role="alertdialog" aria-modal="true" aria-labelledby="outage-title" aria-describedby="outage-detail">
    <div class="outage-card">
      <div class="outage-brand"><span class="outage-mark"><Icon name="sun" size={23}/></span><span class="outage-name">photohost<span>.</span></span></div>
      <h1 id="outage-title" tabindex="-1" bind:this={heading}>{notice ? 'Down for maintenance' : "PhotoHost can't be reached"}</h1>
      <div id="outage-detail">
        {#if notice?.message}<p>{notice.message}</p>{/if}
        {#if back}<p class="outage-back">{back}</p>{/if}
        <p class="outage-status">Checking again automatically.{#if checkedAt}{' '}Last checked {checkedAt.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })}.{/if}</p>
      </div>
      <button class="button primary" disabled={checking} on:click={checkNow}>Check now</button>
    </div>
  </div>
{/if}

<style>
  .outage {
    position: fixed;
    inset: 0;
    z-index: 60;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: max(24px, env(safe-area-inset-top)) max(24px, env(safe-area-inset-right)) max(24px, env(safe-area-inset-bottom)) max(24px, env(safe-area-inset-left));
    overflow-y: auto;
    background: #f7f8f5;
  }
  .outage-card { width: 100%; max-width: 440px; }
  .outage-brand { display: flex; align-items: center; gap: 10px; margin-bottom: 28px; }
  .outage-mark { display: inline-flex; align-items: center; justify-content: center; width: 34px; height: 34px; border-radius: 11px; background: #dfe7d7; color: #5a754b; }
  .outage-name { font-family: Manrope, system-ui, sans-serif; font-size: 25px; font-weight: 800; letter-spacing: -1.6px; color: #343e2e; }
  .outage-name span { color: #7b906a; }
  h1 { margin: 0 0 12px; font-size: 32px; font-weight: 600; letter-spacing: -1.3px; line-height: 1.15; outline: none; }
  p { margin: 0 0 8px; font-size: 15px; line-height: 1.45; color: #4b5247; overflow-wrap: anywhere; }
  .outage-back { font-weight: 600; color: #343e2e; }
  .outage-status { margin: 20px 0 14px; font-size: 13px; color: #6b7266; }
  .button { min-height: 44px; }
</style>
