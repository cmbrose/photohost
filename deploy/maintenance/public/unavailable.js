(() => {
  'use strict';
  const BASE = '/photos/_unavailable/';
  const READY = '/photos/api/ready';
  const GUARD = 'photohost-unavailable-reload';
  const HOUR = 3600e3;
  const $ = (id) => document.getElementById(id);
  const title = $('title');
  const message = $('message');
  const until = $('until');
  const status = $('status');
  const retry = $('retry');
  const preview = new URLSearchParams(location.search).has('preview');
  let delay = 3000;
  let timer = 0;
  let checking = false;

  const clock = (date) => {
    const sameDay = date.toDateString() === new Date().toDateString();
    return date.toLocaleString([], sameDay
      ? { hour: 'numeric', minute: '2-digit' }
      : { weekday: 'short', hour: 'numeric', minute: '2-digit' });
  };

  // The notice is written by operator scripts, but it is still data: text only,
  // and one that nobody cleared is ignored once it is clearly out of date.
  const usable = (notice) => {
    if (!notice || notice.kind !== 'maintenance' || typeof notice.message !== 'string') return false;
    const since = Date.parse(notice.since);
    const end = notice.until ? Date.parse(notice.until) : NaN;
    if (!Number.isNaN(end)) return Date.now() < end + HOUR;
    return !Number.isNaN(since) && Date.now() < since + 24 * HOUR;
  };

  const showNotice = (notice) => {
    title.textContent = 'Down for maintenance';
    message.textContent = notice.message;
    message.hidden = !notice.message;
    const end = notice.until ? Date.parse(notice.until) : NaN;
    if (Number.isNaN(end)) {
      until.hidden = true;
    } else {
      until.textContent = Date.now() < end ? `Back around ${clock(new Date(end))}.` : 'Taking longer than expected.';
      until.hidden = false;
    }
  };

  // A listener that accepts connections but never answers must not leave the notice pending or "Check now"
  // disabled: every request here has a deadline that covers reading the body too.
  const within = async (ms, work) => {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), ms);
    try {
      return await work(controller.signal);
    } finally {
      clearTimeout(timer);
    }
  };

  const loadNotice = async () => {
    try {
      const notice = await within(5000, async (signal) => {
        const response = await fetch(`${BASE}notice.json`, { cache: 'no-store', signal });
        return response.ok ? response.json() : null;
      });
      if (usable(notice)) showNotice(notice);
    } catch {
      // No notice is the neutral page.
    }
  };

  const healthy = async () => {
    try {
      return await within(8000, async (signal) => {
        const response = await fetch(READY, { cache: 'no-store', signal });
        return response.ok && !response.headers.has('X-PhotoHost-Unavailable');
      });
    } catch {
      return false;
    }
  };

  const recover = () => {
    if (preview) return false;
    // One automatic reload per window: a page that keeps failing after a
    // reload must not become a reload loop.
    try {
      const last = Number(sessionStorage.getItem(GUARD) || 0);
      if (Date.now() - last < 15000) return false;
      sessionStorage.setItem(GUARD, String(Date.now()));
    } catch {
      // Storage can be blocked; the poll interval still bounds the reloads.
    }
    if (location.pathname.startsWith(BASE)) location.replace('/photos/');
    else location.reload();
    return true;
  };

  const check = async () => {
    if (checking) return;
    checking = true;
    clearTimeout(timer);
    retry.disabled = true;
    const ok = await healthy();
    checking = false;
    retry.disabled = false;
    if (ok && recover()) {
      status.textContent = 'Back online. Reloading.';
    } else {
      status.textContent = `Checking again automatically. Last checked ${clock(new Date())}.`;
      if (!ok) loadNotice();
    }
    delay = Math.min(Math.round(delay * 1.5), 15000);
    timer = setTimeout(check, delay);
  };

  retry.addEventListener('click', () => { delay = 3000; check(); });
  document.addEventListener('visibilitychange', () => { if (!document.hidden) check(); });
  addEventListener('online', check);
  loadNotice();
  timer = setTimeout(check, 1500);
})();
