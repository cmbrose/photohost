<script>
  import { onDestroy } from 'svelte';
  import { mediaImage } from './mediaImage.js';
  import { arrive, present, settle, transitionTime } from './imageLayers.js';

  export let src;
  let layers = [];
  const timers = new Set();

  $: show(src);

  function show(next) {
    layers = present(layers, next, layers.some(layer => layer.state === 'shown') ? 'fade' : 'appear');
  }

  function arrived(key, node) {
    const wait = transitionTime(node);
    const next = arrive(layers, key);
    if (next === layers) return;
    layers = next;
    const timer = setTimeout(() => { timers.delete(timer); layers = settle(layers, key); }, wait + 50);
    timers.add(timer);
  }

  onDestroy(() => timers.forEach(clearTimeout));
</script>

{#each layers as layer (layer.key)}
  <img data-state={layer.state} data-motion={layer.motion} use:mediaImage={layer.src} alt="" loading="lazy" width="256" height="256"
    on:load={event => arrived(layer.key, event.currentTarget)}/>
{/each}

<style>
  /* The new picture fades in over the old one, which stays opaque until it is removed. */
  img { position: absolute; inset: 0; display: block; width: 100%; height: 100%; object-fit: cover; }
  [data-state=pending] { opacity: 0; }
  [data-motion=fade] { transition: opacity 900ms ease-in-out; }
  [data-motion=appear] { transition: opacity 300ms ease-out; }
</style>
