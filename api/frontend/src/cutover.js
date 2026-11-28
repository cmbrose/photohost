// API replacement takes about 3-5s. Retry at 1, 3 and 7s after the first failure.
export const cutoverDelays = [1000, 2000, 4000];
export const cutoverWindowMs = cutoverDelays.reduce((sum, delay) => sum + delay, 0);
export const isGatewayFailure = status => [502, 503, 504].includes(status);

function proxyUnavailable(response) {
  if (response.headers.has('X-PhotoHost-Build') || response.headers.has('Retry-After')) return false;
  // The API also returns 503 for missing models, query budgets and admission limits.
  return response.status === 502 ||
    (response.status === 503 && !response.headers.get('Content-Type')?.toLowerCase().includes('application/json'));
}

export async function fetchPageData(url, options, canRetry) {
  let response = await fetch(url, options);
  if ((options.method ?? 'GET').toUpperCase() !== 'GET') return response;
  for (const delay of cutoverDelays) {
    if (!proxyUnavailable(response) || !canRetry()) break;
    await new Promise(resolve => setTimeout(resolve, delay));
    options.signal?.throwIfAborted();
    if (!canRetry()) break;
    await response.body?.cancel();
    response = await fetch(url, { ...options, cache: 'no-store' });
  }
  return response;
}
