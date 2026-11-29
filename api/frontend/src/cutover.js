import { isNetworkFailure, isUnavailable } from './outage.js';

// API replacement takes about 3-5s. Retry at 1, 3 and 7s after the first failure.
export const cutoverDelays = [1000, 2000, 4000];
export const cutoverWindowMs = cutoverDelays.reduce((sum, delay) => sum + delay, 0);
export const isGatewayFailure = status => [502, 503, 504].includes(status);

function proxyUnavailable(response) {
  // The ingress marks its own "API is stopped" answer, whatever else it carries.
  if (isUnavailable(response)) return true;
  if (response.headers.has('X-PhotoHost-Build') || response.headers.has('Retry-After')) return false;
  // The API also returns 503 for missing models, query budgets and admission limits.
  return response.status === 502 ||
    (response.status === 503 && !response.headers.get('Content-Type')?.toLowerCase().includes('application/json'));
}

async function settle(url, options) {
  try {
    return { response: await fetch(url, options) };
  } catch (error) {
    if (!isNetworkFailure(error)) throw error;
    return { error };
  }
}

export async function fetchPageData(url, options, canRetry) {
  let outcome = await settle(url, options);
  if ((options.method ?? 'GET').toUpperCase() === 'GET') {
    for (const delay of cutoverDelays) {
      if (!(outcome.error || proxyUnavailable(outcome.response)) || !canRetry()) break;
      await new Promise(resolve => setTimeout(resolve, delay));
      options.signal?.throwIfAborted();
      if (!canRetry()) break;
      await outcome.response?.body?.cancel();
      outcome = await settle(url, { ...options, cache: 'no-store' });
    }
  }
  if (outcome.error) throw outcome.error;
  return outcome.response;
}
