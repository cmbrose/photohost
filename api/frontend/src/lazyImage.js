import { mediaImage } from './mediaImage.js';

const pending = new Set();
const jobs = new Map();
const limit = 4;
let active = 0;
let observer;
let scheduled = false;

function pump() {
  while (active < limit && pending.size) {
    const job = pending.values().next().value;
    pending.delete(job);
    job.active = true;
    active++;
    job.node.src = job.src;
  }
}

function requestPump() {
  if (scheduled) return;
  scheduled = true;
  queueMicrotask(() => {
    scheduled = false;
    pump();
  });
}

export function lazyImage(node, src) {
  return mediaImage(node, src, observedImage);
}

function observedImage(node, src) {
  observer ||= new IntersectionObserver(entries => {
    for (const entry of entries) {
      const job = jobs.get(entry.target);
      if (!job || job.active) continue;
      if (entry.isIntersecting) pending.add(job);
      else pending.delete(job);
    }
    requestPump();
  }, { rootMargin: '200px' });

  let remove;
  function observe(src) {
    const job = { node, src, active: false };
    const finish = () => {
      pending.delete(job);
      observer.unobserve(node);
      jobs.delete(node);
      if (job.active) {
        active--;
        job.active = false;
      }
    };
    jobs.set(node, job);
    node.addEventListener('load', loaded);
    node.addEventListener('error', loaded);
    observer.observe(node);
    function loaded() {
      node.removeEventListener('load', loaded);
      node.removeEventListener('error', loaded);
      finish();
      requestPump();
    }
    remove = () => {
      node.removeEventListener('load', loaded);
      node.removeEventListener('error', loaded);
      finish();
      node.removeAttribute('src');
      requestPump();
    };
  }
  observe(src);
  return {
    update(src) { remove(); observe(src); },
    destroy() { remove(); },
  };
}
