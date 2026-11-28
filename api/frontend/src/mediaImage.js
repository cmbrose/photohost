import { cutoverDelays } from './cutover.js';

function nativeImage(node, src) {
  function update(url) {
    if (url) node.src = url;
    else node.removeAttribute('src');
  }
  update(src);
  return { update };
}

// A prefetched original may start from a blob but must retry its network URL.
export function mediaImage(node, source, load = nativeImage) {
  let src = source?.src ?? source;
  let original = source?.original ?? src;
  let attempt = 0;
  let timer;
  const image = load(node, src);
  function failed() {
    if (!original) return;
    if (attempt === cutoverDelays.length) {
      node.dispatchEvent(new Event('mediaerror'));
      return;
    }
    timer = setTimeout(() => {
      const url = new URL(original, document.baseURI);
      url.searchParams.set('_retry', String(Date.now()));
      image.update(url.href);
    }, cutoverDelays[attempt++]);
  }
  node.addEventListener('error', failed);
  return {
    update(next) {
      const nextSrc = next?.src ?? next;
      const nextOriginal = next?.original ?? nextSrc;
      if (nextSrc === src && nextOriginal === original) return;
      clearTimeout(timer);
      attempt = 0;
      src = nextSrc;
      original = nextOriginal;
      image.update(src);
    },
    destroy() {
      clearTimeout(timer);
      node.removeEventListener('error', failed);
      image.destroy?.();
    },
  };
}
