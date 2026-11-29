// Stacked image layers for animated photo changes. The shown photo stays until its replacement
// has loaded; CSS then animates both by their data-state (pending, shown, leaving) and data-motion.
let sequence = 0;

const newest = (layers, state) => layers.filter(layer => layer.state === state).pop();

export function present(layers, src, motion, data = null) {
  if (newest(layers, 'pending')?.src === src) return layers;
  const kept = layers.filter(layer => layer.state !== 'pending');
  if (newest(kept, 'shown')?.src === src) return kept;
  return [...kept, { key: ++sequence, src, motion, data, state: 'pending' }];
}

// The loaded layer is shown and the previous one leaves with the same motion. Only the newest
// earlier leaver is kept, so rapid steps never stack more than three photos.
export function arrive(layers, key) {
  const incoming = layers.find(layer => layer.key === key);
  if (incoming?.state !== 'pending') return layers;
  const leaver = newest(layers, 'leaving');
  return layers.filter(layer => layer.state !== 'leaving' || layer === leaver).map(layer =>
    layer === incoming ? { ...layer, state: 'shown' }
      : layer.state === 'shown' ? { ...layer, state: 'leaving', motion: incoming.motion } : layer);
}

// Layers that started leaving when `key` arrived have finished.
export function settle(layers, key) {
  return layers.filter(layer => layer.state !== 'leaving' || layer.key >= key);
}

// Reading the computed style also commits the pending start state, so the state change animates.
export function transitionTime(node) {
  return Math.max(0, ...getComputedStyle(node).transitionDuration.split(',').map(parseFloat)) * 1000;
}
