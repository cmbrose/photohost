// Only an explicitly acted-on, decoded crop qualifies; the ordinary media URL can serve a placeholder.
export function loadedFacePreview(image, faceId) {
  if (!faceId || !image?.complete || !image.naturalWidth || !image.currentSrc) return false;
  const url = new URL(image.currentSrc);
  return url.origin === location.origin && url.pathname === `/photos/media/face/${faceId}`
    && url.searchParams.get('require_ready') === 'true';
}
