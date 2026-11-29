// The ingress answers 503 with this header when the API is stopped (see deploy/nginx.conf). Plain
// 502/503 from anywhere else is not an outage: the API itself uses 503 for models, budgets and limits.
export const unavailableHeader = 'X-PhotoHost-Unavailable';
export const outageMessage = 'PhotoHost is unavailable.';
export const noticeUrl = '/photos/_unavailable/notice.json';
export const readyUrl = '/photos/api/ready';

const hour = 3600e3;

export const isUnavailable = response => response.headers.has(unavailableHeader);
// fetch() rejects with a TypeError when the connection is refused or lost; aborts are a DOMException.
export const isNetworkFailure = error => error instanceof TypeError;

export function outageError(method = 'GET') {
  const failure = new Error(String(method).toUpperCase() === 'GET' ? outageMessage : `${outageMessage} Check that your change was saved.`);
  failure.outage = true;
  return failure;
}

// Same rules as deploy/maintenance/public/unavailable.js: a notice nobody cleared stops being shown.
export function usableNotice(notice, now = Date.now()) {
  if (!notice || notice.kind !== 'maintenance' || typeof notice.message !== 'string') return null;
  const end = notice.until ? Date.parse(notice.until) : NaN;
  const since = Date.parse(notice.since);
  if (!Number.isNaN(end)) return now < end + hour ? notice : null;
  return !Number.isNaN(since) && now < since + 24 * hour ? notice : null;
}

export function backAround(notice, now = new Date()) {
  const end = notice?.until ? new Date(notice.until) : null;
  if (!end || Number.isNaN(end.getTime())) return '';
  if (now >= end) return 'Taking longer than expected.';
  const sameDay = end.toDateString() === now.toDateString();
  return `Back around ${end.toLocaleString([], sameDay ? { hour: 'numeric', minute: '2-digit' } : { weekday: 'short', hour: 'numeric', minute: '2-digit' })}.`;
}

export async function probeReady(timeoutMs = 8000) {
  try {
    const response = await fetch(readyUrl, { cache: 'no-store', signal: AbortSignal.timeout(timeoutMs) });
    return { ok: response.ok && !isUnavailable(response), build: response.headers.get('X-PhotoHost-Build') };
  } catch {
    return { ok: false, build: null };
  }
}

export async function loadNotice() {
  try {
    const response = await fetch(noticeUrl, { cache: 'no-store', signal: AbortSignal.timeout(5000) });
    return response.ok ? usableNotice(await response.json()) : null;
  } catch {
    return null;
  }
}
