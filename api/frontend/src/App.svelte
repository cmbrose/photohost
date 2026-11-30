<script>
  import { onMount, tick } from 'svelte';
  import DateRange from './DateRange.svelte';
  import { dateRangeLabel } from './dateRange.js';
  import Gallery from './Gallery.svelte';
  import Icon from './Icon.svelte';
  import IsThis from './IsThis.svelte';
  import AdditionalGroups from './AdditionalGroups.svelte';
  import { nextAdditionalGroups } from './additionalGroups.js';
  import PhotoCategories from './PhotoCategories.svelte';
  import PhotoFilters from './PhotoFilters.svelte';
  import { groupPlaces, regionName, cityName } from './places.js';
  import FaceLabels from './FaceLabels.svelte';
  import DuplicatePreview from './DuplicatePreview.svelte';
  import FaceCheck from './FaceCheck.svelte';
  import BlindFaces from './BlindFaces.svelte';
  import Contributions from './Contributions.svelte';
  import Changelog from './Changelog.svelte';
  import Memories from './Memories.svelte';
  import Suggestions from './Suggestions.svelte';
  import TriageRotation from './TriageRotation.svelte';
  import RecentPages from './RecentPages.svelte';
  import { lazyImage } from './lazyImage.js';
  import { loadedFacePreview } from './facePreview.js';
  import { mediaImage } from './mediaImage.js';
  import { fetchPageData } from './cutover.js';
  import Unavailable from './Unavailable.svelte';
  import { isNetworkFailure, isUnavailable, outageError, outageMessage } from './outage.js';
  const base = '/photos/api';
  const pages = [
    ['library', 'Timeline'], ['people', 'People'], ['places', 'Places'],
    ['categories', 'Categories'], ['albums', 'Albums'], ['memories', 'Memories'], ['triage', 'Triage'],
    ['contribute', 'Help improve'], ['suggestions', 'Suggestion box'], ['changelog', 'Changelog'], ['sources', 'Sources'], ['status', 'Status'], ['settings', 'Settings'],
  ];
  const suggestionPages = new Set([...pages.map(([id]) => id).filter(id => id !== 'suggestions'), 'face-backlog', 'face-check', 'face-proposals', 'blind-faces', 'duplicate-preview', 'additional-groups']);
  let suggestionContext = null;
  const filterKeys = ['month', 'start_date', 'end_date', 'person_id', 'person_ids', 'cluster_id',
    'country', 'region', 'city', 'exact_place', 'exact_region', 'label_id', 'album_id', 'visibility', 'original_state', 'sort'];
  let page = 'library';
  let title = 'Timeline';
  let filter = {};
  let photos = [];
  let cards = [];
  let placeRegion = null;
  let albums = [];
  let albumsLoadedAt = 0;
  let total = 0;
  // Ordering offered by the last photo response; the toolbar renders this instead of
  // guessing from the route, so every entry to the same results gets the same controls.
  const sortNames = { date: 'Date taken: newest', date_asc: 'Date taken: oldest', added: 'Date added: newest',
    added_asc: 'Date added: oldest', updated: 'Last updated', recently_labeled: 'Recently labeled',
    album: 'Album order', relevance: 'Best match' };
  let ordering = { sort: null, sorts: [], limited: false };
  let loading = false;
  let refreshingView = false;
  let error = '';
  let toast = '';
  let toastTimer;
  let query = '';
  let submittedQuery = '';
  let searchInput;
  let searchPeople = [];
  let mention = null;
  let suggestionIndex = 0;
  let peopleRequest = 0;
  let peoplePromise = null;
  let searchFocused = false;
  $: suggestions = mention ? searchPeople.filter(person => person.name.toLocaleLowerCase().includes(mention.text.toLocaleLowerCase())) : [];
  let selected = new Set();
  let selectionAlbum = '';
  let detail = null;
  let lightboxGroupId = null;
  let lightboxList = null;
  let lightboxReturn = null;
  let viewerNode;
  let viewerVersion = 0;
  let savingDetail = false;
  const junkNotice = 'Moved to junk. Local originals are retained for the grace period.';
  let showMetadata = true;
  let lightboxError = '';
  let settings = {};
  let clientIDOverride = false;
  let clientIDLocked = false;
  let clientIdConfigured = null;
  let labels = [];
  let newLabel = { name: '', promptsText: '', enabled: true, junk_reason: '' };
  let status = null;
  let folders = [];
  let folderListLoaded = false;
  let folderStack = [{ id: 'root', name: 'OneDrive' }];
  const oneDriveRoot = folderStack[0];
  const sharedRoot = { id: 'shared', name: 'Shared with me', path: '/Shared with me', shared: true, virtual: true };
  let sharedLink = '';
  let code = null;
  let groups = {};
  let groupSaving = false;
  const retiredSingles = new Set();
  let triageSelectionOpen = false;
  $: if (!selected.size || page !== 'triage') triageSelectionOpen = false;
  let triageTurn = 'none';
  let mobileNav = false;
  let navToggle;
  let sidebar;
  let pageVersion = 0;
  let activeRoute = '';
  let recentPages = [];
  let refreshTimer;
  let dialog = null;
  let dialogValue = '';
  let albumTarget = '';
  let splitFaces = new Set();
  let mergeTargets = {};
  let selectedClusters = new Set();
  let selectedPreviews = new Map();
  let bulkPerson = '';
  let bulkBusy = false;
  let faceMode = 'select';
  let assigning = new Set();
  const peopleWrites = new Set();
  let namedRequest = 0;
  let unknownCards = [];
  let unknownTotal = 0;
  let unknownCursor = null;
  let unknownLoading = false;
  let removedClusters = new Set();
  let unknownExpanded = true;
  let faceCheckBanner = false;
  let faceCheckAvailable = false;
  let faceCheckWarning = '';
  let additionalLookup, additionalPage = null, additionalWarning = '';
  $: additionalCount = additionalPage?.enabled ? additionalPage.items.reduce((sum, p) => sum + p.count, 0) : 0;
  $: peopleCollection = page === 'people' || page === 'face-backlog';
  $: faceControlsBusy = bulkBusy || unknownLoading || assigning.size > 0;
  $: peopleSections = [
    { items: page === 'face-backlog' || unknownExpanded ? unknownCards : [], unknown: true },
    ...(page === 'people' ? [{ items: cards, unknown: false }] : []),
  ];
  $: activeAlbum = page === 'albums' && filter.album_id ? albums.find(a => String(a.id) === String(filter.album_id)) : null;
  $: grid = page === 'library' || page === 'search' || !!Object.keys(filter).length && ['people', 'face-backlog', 'places', 'categories', 'albums', 'status'].includes(page);
  $: displayTitle = filter._title || (page === 'places' && placeRegion ? [regionName(placeRegion.region), placeRegion.country || 'Unknown country'].join(', ') : title);
  $: visitName = page === 'suggestions' && filter.id ? `Suggestion #${filter.id}` :
    page === 'search' && submittedQuery ? `Search: ${submittedQuery}` : displayTitle;
  $: visitDates = dateRangeLabel(filter.start_date, filter.end_date, filter.month, true);
  $: visitLabel = visitDates ? `${visitName} · ${visitDates}` : visitName;
  $: visibleCards = page === 'places' ? groupPlaces(cards, placeRegion) : cards;
  $: triageReasons = [...new Set(photos.filter(p => p.group_id == null).map(p => p.junk_reason || 'Needs review'))];

  function personKey(person) { return person.person_id ? `person-${person.person_id}` : `cluster-${person.cluster_id}`; }
  async function updateMention() {
    query = searchInput.value;
    const request = ++peopleRequest;
    const cursor = searchInput.selectionStart;
    const match = /(^|\s)@([^@]*)$/.exec(query.slice(0, cursor));
    const text = match?.[2] || '';
    mention = match && !/^"(?:\\.|[^"\\])*"/.test(text)
      ? { start: cursor - text.length - 1, end: cursor, text: text.replace(/^"/, '') } : null;
    if (mention) {
      const quoted = /^"(?:\\.|[^"\\])*"/.exec(query.slice(mention.start + 1));
      if (quoted) mention.end = mention.start + 1 + quoted[0].length;
    }
    suggestionIndex = 0;
    if (!mention) return;
    try {
      const result = await (peoplePromise ||= api('/people'));
      if (request === peopleRequest) searchPeople = result.items.filter(person => person.person_id && person.name?.trim());
    } catch (e) { peoplePromise = null; if (request === peopleRequest) error = e.message; }
  }
  async function choosePerson(person) {
    const end = mention.end;
    const replacement = `@${JSON.stringify(person.name)}${/^\s/.test(query.slice(end)) ? '' : ' '}`;
    const cursor = mention.start + replacement.length;
    query = query.slice(0, mention.start) + replacement + query.slice(end);
    mention = null;
    peopleRequest++;
    await tick();
    searchInput.focus();
    searchInput.setSelectionRange(cursor, cursor);
    scheduleLiveSearch();
  }
  function searchKeydown(event) {
    if (!mention || !searchFocused) return;
    if (event.key === 'Escape') { event.preventDefault(); mention = null; peopleRequest++; }
    else if (suggestions.length && ['ArrowDown', 'ArrowUp'].includes(event.key)) {
      event.preventDefault();
      suggestionIndex = (suggestionIndex + (event.key === 'ArrowDown' ? 1 : -1) + suggestions.length) % suggestions.length;
    } else if (suggestions.length && event.key === 'Enter') {
      event.preventDefault();
      choosePerson(suggestions[suggestionIndex]);
    }
  }
  // A person filter alone is a search too: it is how People opens a person whose name is shared.
  function hasSearch(text, values) { return !!(text.trim() || values.person_id || [].concat(values.person_ids || []).length); }
  // A mention applies once its name is quoted and closed, as choosing from the list inserts it.
  // Half-typed names such as `@Al` would only produce an unknown-person error.
  function mentionsSettled(text) {
    for (let rest = text, found; (found = /(^|\s)@/.exec(rest));) {
      const tail = rest.slice(found.index + found[0].length);
      const quoted = /^"(?:\\.|[^"\\])*"(?=\s|$)/.exec(tail);
      if (!quoted) return false;
      rest = tail.slice(quoted[0].length);
    }
    return true;
  }
  const liveSearchDelay = 400;
  let liveSearchTimer = null;
  // True while the current history entry was made by live typing, so further typing replaces it.
  let liveSearchEntry = false;
  function cancelLiveSearch() { clearTimeout(liveSearchTimer); liveSearchTimer = null; }
  function scheduleLiveSearch() {
    cancelLiveSearch();
    if (query.trim() !== submittedQuery.trim() && mentionsSettled(query)) liveSearchTimer = setTimeout(applyLiveSearch, liveSearchDelay);
  }
  function applyLiveSearch() {
    cancelLiveSearch();
    if (query.trim() !== submittedQuery.trim() && mentionsSettled(query)) applySearch(true);
  }
  function applySearch(live, replace = liveSearchEntry) {
    mention = null;
    peopleRequest++;
    let carried = grid ? filter : {};
    if (carried.sort === 'relevance') {
      const { sort, ...otherFilters } = carried;
      carried = otherFilters;
    }
    // One typing session is one history entry: Back leaves the search instead of replaying each pause.
    navigate(hasSearch(query, carried) ? 'search' : 'library', carried, null, replace ? 'replace' : 'push', query, live);
  }
  function submitSearch() { applySearch(false); }
  function clearSearch() {
    const applied = submittedQuery.trim() !== '';
    cancelLiveSearch();
    query = '';
    mention = null;
    peopleRequest++;
    if (applied) applySearch(false, false);
    searchInput.focus();
  }
  let loadedBuild = null;
  let updateAvailable = false;
  let unavailable = false;
  let outageVisible = false;
  function noteBuild(build) {
    if (!build) return;
    loadedBuild ??= build;
    if (build !== loadedBuild) updateAvailable = true;
  }
  function recovered(build) {
    unavailable = false;
    outageVisible = false;
    noteBuild(build);
    if (error !== outageMessage) return;
    // A page that failed to load while PhotoHost was away loads again without a manual refresh.
    error = '';
    if (!detail && !dialog) navigate(page, filter, placeRegion, 'replace');
  }
  async function api(path, options = {}, retryCutover = true) {
    const version = pageVersion;
    const method = options.method ?? 'GET';
    // Nothing is sent while the outage screen is up; it brings the app back when PhotoHost answers.
    if (unavailable) throw outageError(method);
    let response;
    try {
      response = await fetchPageData(base + path, {
        ...options,
        headers: { 'Content-Type': 'application/json', ...options.headers },
        body: options.body === undefined ? undefined : JSON.stringify(options.body),
      }, () => retryCutover && version === pageVersion);
    } catch (e) {
      if (!isNetworkFailure(e)) throw e;
      unavailable = true;
      throw outageError(method);
    }
    if (isUnavailable(response)) {
      unavailable = true;
      const failure = outageError(method);
      failure.status = response.status;
      throw failure;
    }
    noteBuild(response.headers.get('X-PhotoHost-Build'));
    if (!response.ok) {
      let payload;
      try { payload = await response.json(); } catch { payload = { detail: response.statusText }; }
      const detail = payload.detail;
      const failure = new Error(typeof detail === 'string' ? detail : Array.isArray(detail) ? detail.map(d => d.msg).join('; ') : JSON.stringify(detail));
      failure.status = response.status;
      throw failure;
    }
    return response.status === 204 ? null : response.json();
  }
  async function checkAdditionalGroups(restart = false) {
    if (document.hidden || !(page === 'contribute' || (page === 'people' && !Object.keys(filter).length))) return;
    if (additionalLookup && !restart) return;
    additionalLookup?.abort();
    if (restart) { additionalPage = null; additionalWarning = ''; }
    const check = additionalLookup = new AbortController();
    try {
      const data = await nextAdditionalGroups(api, null, check.signal);
      if (!check.signal.aborted) {
        additionalPage = data;
        additionalWarning = '';
      }
    } catch (e) {
      if (!check.signal.aborted) {
        additionalPage = null;
        additionalWarning = `Could not check for additional face groups: ${e.message}`;
      }
    } finally { if (additionalLookup === check) additionalLookup = null; }
  }
  // Client-perceived page timing for the proxy log (deploy/nginx.conf validates and logs
  // only these enums and whole milliseconds). Hidden tabs throttle rendering, so skip them.
  const timedPages = new Set(['library', 'search', 'people', 'face-backlog', 'places', 'categories', 'albums', 'sources', 'triage', 'status', 'settings']);
  let coldLoadPending = true;
  let hiddenAt = document.hidden ? 0 : -1;
  // After a long background the phone's Tailscale tunnel may need a new handshake before
  // any request gets through. One tiny request on return starts that before the next tap,
  // and its round trip is reported as `resume`.
  const resumeAfterMs = 60000;
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) { hiddenAt = performance.now(); return; }
    if (hiddenAt < 0 || performance.now() - hiddenAt < resumeAfterMs) return;
    const startedAt = performance.now();
    const returnPage = page;
    fetch(`${base}/health`, { cache: 'no-store' }).then(async response => {
      if (!response.ok || document.hidden || hiddenAt >= startedAt) return;
      sendTiming('resume', performance.now() - startedAt, returnPage, false);
      await response.arrayBuffer();
      if (document.hidden || hiddenAt >= startedAt) return;
      const timing = performance.getEntriesByName(response.url, 'resource')
        .find(entry => entry.initiatorType === 'fetch' && entry.startTime >= startedAt);
      if (!timing || ![timing.startTime, timing.requestStart, timing.responseStart].every(Number.isFinite)
        || timing.requestStart <= 0 || timing.requestStart < timing.startTime || timing.responseStart < timing.requestStart) return;
      sendTiming('resume-connect', timing.requestStart - timing.startTime, returnPage, false);
      sendTiming('resume-headers', timing.responseStart - timing.requestStart, returnPage, false);
    }).catch(() => {});
  });
  const timingPages = new Set([...timedPages, 'face-check', 'duplicate-preview', 'duplicate-conflicts', 'contribute', 'suggestions', 'changelog']);
  function sendTiming(metric, ms, view, filtered) {
    const timing = new URLSearchParams({ m: metric, v: String(Math.round(ms)), page: timingPages.has(view) ? view : 'other', f: filtered ? '1' : '0' });
    fetch(`${base}/client-timing?${timing}`, { keepalive: true, cache: 'no-store' }).catch(() => {});
  }
  function reportPaint(metric, view, filtered, startedAt, isCurrent = () => true) {
    requestAnimationFrame(() => setTimeout(() => {
      if (document.hidden || hiddenAt >= startedAt || !isCurrent()) return;
      sendTiming(metric, performance.now() - startedAt, view, filtered);
    }));
  }
  async function perform(action, message = '') {
    const route = JSON.stringify([page, filter, placeRegion, query]);
    const scrollPositions = ['.cards-grid', '.gallery-viewport', '.settings-content', '.triage-content']
      .flatMap(selector => {
        const node = document.querySelector(`main ${selector}`);
        return node ? [{ selector, top: node.scrollTop, left: node.scrollLeft }] : [];
      });
    error = '';
    try { await action(); if (message) notify(message); }
    catch (e) { error = e.message; }
    finally {
      await tick();
      if (route === JSON.stringify([page, filter, placeRegion, query])) {
        for (const { selector, top, left } of scrollPositions) {
          document.querySelector(`main ${selector}`)?.scrollTo(left, top);
        }
      }
    }
  }
  function notify(message) {
    clearTimeout(toastTimer);
    toast = message;
    toastTimer = setTimeout(() => { toast = ''; }, 4000);
  }
  function params(values) {
    return new URLSearchParams(Object.entries(values)
      .filter(([k, v]) => !k.startsWith('_') && v !== null && v !== undefined && v !== '')
      .flatMap(([k, v]) => (Array.isArray(v) ? v : [v]).map(value => [k, value]))).toString();
  }
  function routeHash({ page, filter, query }) {
    const fragment = page === 'suggestions' ? params({ id: filter.id }) : page === 'blind-faces' && filter.view != null ? new URLSearchParams({ view: filter.view }).toString() : page === 'duplicate-preview' ? params({ view: filter.view }) : ['library', 'search', 'people', 'face-backlog'].includes(page) ? params({
      ...Object.fromEntries(filterKeys.map(key => [key, filter[key]])), q: query,
    }) : '';
    return `#${page}${fragment ? '?' + fragment : ''}`;
  }
  function filterDates(range) {
    const { month, start_date, end_date, ...otherFilters } = filter;
    return navigate(page, { ...otherFilters, ...range }, placeRegion);
  }
  function applyPhotoFilters(nextFilters) {
    const { month, start_date, end_date, person_ids, person_id, cluster_id, sort } = filter;
    const preserved = { month, start_date, end_date, person_ids, person_id, cluster_id,
      sort: sort === 'album' && !nextFilters.album_id ? null : sort };
    return navigate(page, { ...Object.fromEntries(Object.entries(preserved).filter(([, value]) => value)), ...nextFilters });
  }
  function select(id) {
    if (!selected.has(id) && selected.size >= 500) { notify('Select up to 500 photographs per action.'); return; }
    selected = new Set(selected);
    selected.has(id) ? selected.delete(id) : selected.add(id);
  }
  function cardPreview(card) {
    const image = document.querySelector(`img[data-preview-group="${card.cluster_id}"]`);
    return loadedFacePreview(image, card.cover_face_id) ? card.cover_face_id : null;
  }
  function previewField(pairs) {
    const entries = pairs.filter(([, face]) => face);
    return entries.length ? { preview_faces: Object.fromEntries(entries) } : {};
  }
  function selectCluster(card) {
    const id = card.cluster_id;
    if (!selectedClusters.has(id) && selectedClusters.size >= 100) { notify('Select up to 100 face groups per action.'); return; }
    if (selectedClusters.has(id)) selectedPreviews.delete(id);
    else selectedPreviews.set(id, cardPreview(card));
    selectedClusters = new Set(selectedClusters);
    selectedClusters.has(id) ? selectedClusters.delete(id) : selectedClusters.add(id);
  }
  async function assignClusters() {
    if (faceControlsBusy || !bulkPerson || !selectedClusters.size) return;
    const ids = [...selectedClusters];
    await changePeople(`/people/${bulkPerson}/merge`, { method: 'POST', body: { cluster_ids: ids, ...previewField(ids.map(id => [id, selectedPreviews.get(id)])) } }, ids, 'Faces assigned');
  }
  async function assignClickedCluster(card) {
    const id = card.cluster_id;
    if (!bulkPerson || bulkBusy || unknownLoading || assigning.has(id)) return;
    await changePeople(`/people/${bulkPerson}/merge`, { method: 'POST', body: { cluster_ids: [id], ...previewField([[id, cardPreview(card)]]) } }, [id], 'Face group assigned', id);
  }
  async function changePeople(path, options, removed, message, clicked = null) {
    const version = pageVersion;
    if (clicked === null) bulkBusy = true;
    else assigning = new Set([...assigning, clicked]);
    error = '';
    const write = api(path, options);
    peopleWrites.add(write);
    try {
      await write;
      if (version !== pageVersion) return;
      if (clicked === null) { dialog = null; mergeTargets = {}; }
      await refreshPeople(removed, clicked !== null);
      if (version === pageVersion) notify(message);
    } catch (e) {
      if (version === pageVersion) error = e.message;
    } finally {
      peopleWrites.delete(write);
      if (version === pageVersion) {
        if (clicked === null) bulkBusy = false;
        else assigning = new Set([...assigning].filter(id => id !== clicked));
      }
    }
  }
  function getUnknownPage(next, after) {
    return api('/people/unknown?' + params({ limit: next === 'face-backlog' ? 100 : 24, after }));
  }
  async function loadUnknown(all = false) {
    if (faceControlsBusy || unknownCursor === null) return;
    const version = pageVersion;
    unknownLoading = true;
    error = '';
    try {
      do {
        const batch = await getUnknownPage(page, unknownCursor);
        if (version !== pageVersion) return;
        const alreadyLoaded = new Set(unknownCards.map(card => card.cluster_id));
        unknownCards = [...unknownCards, ...batch.items.filter(card => !removedClusters.has(card.cluster_id) && !alreadyLoaded.has(card.cluster_id))];
        unknownCursor = batch.next_cursor;
        if (unknownCursor === null) unknownTotal = unknownCards.length;
      } while (all && unknownCursor !== null);
    } catch (e) {
      if (version === pageVersion) error = e.message;
    } finally {
      if (version === pageVersion) unknownLoading = false;
    }
  }
  // historyMode 'top' is the menu: it adds a history entry like 'push' but starts a fresh breadcrumb trail.
  async function navigate(next, nextFilter = {}, nextPlaceRegion = next === page && nextFilter === filter ? placeRegion : null, historyMode = 'push', searchQuery = next === page ? submittedQuery : query, live = false) {
    cancelLiveSearch();
    liveSearchEntry = live;
    const pushing = historyMode === 'push' || historyMode === 'top';
    if (next === 'people' && nextFilter.person_id) {
      // A named person's photos are a person search, so People and @name share one page.
      // Names shared by two people cannot be typed as a mention, so those search by id.
      const version = pageVersion;
      const { person_id, _title, ...rest } = nextFilter;
      let named = page === 'people' && cards.length ? cards : null;
      try { named ||= (await api('/people?named_only=true')).items; } catch { named = []; }
      if (version !== pageVersion) return;
      const name = named.find(person => String(person.person_id) === String(person_id))?.name?.trim();
      const key = value => value?.trim().toLocaleLowerCase();
      const unique = name && named.filter(person => key(person.name) === key(name)).length === 1;
      query = unique ? `@${JSON.stringify(name)}` : '';
      return navigate('search', unique ? rest : { ...rest, person_id }, null, pushing ? historyMode : 'replace', query);
    }
    if (next === 'suggestions') {
      if (page !== 'suggestions') suggestionContext = pushing && suggestionPages.has(page) ? page : null;
      const id = String(nextFilter.id || '');
      nextFilter = /^[1-9]\d*$/.test(id) && Number.isSafeInteger(Number(id)) ? { id } : {};
    }
    const route = { page: next, filter: nextFilter, placeRegion: next === 'places' ? nextPlaceRegion : null, query: next === 'search' ? searchQuery : '' };
    const routeKey = JSON.stringify(route);
    const refreshing = activeRoute === routeKey;
    activeRoute = routeKey;
    const keepViewer = refreshing && historyMode === 'refresh-detail';
    const atLoadedEnd = keepViewer && photos.length < total && photos.at(-1)?.id === detail?.id;
    const photoLimit = refreshing ? Math.max(150, photos.length + (atLoadedEnd ? 1 : 0)) : 150;
    const state = { ...history.state, photoHostRoute: route };
    const url = `${location.pathname}${location.search}${routeHash(route)}`;
    if (!pushing) {
      recentPages = history.state?.photoHostTrail || [];
      history.replaceState(state, '', historyMode === 'none' && next !== 'suggestions' ? location.href : url);
    } else if (JSON.stringify(history.state?.photoHostRoute) !== routeKey) {
      // Only count entries pushed by this router. A crumb's offset then restores
      // the original entry, even when two filtered views have the same hash.
      recentPages = historyMode === 'push' && history.state?.photoHostRoute ? [...recentPages, visitLabel].slice(-3) : [];
      history.pushState({ ...state, photoHostTrail: recentPages }, '', url);
    } else if (historyMode === 'top') {
      recentPages = [];
      history.replaceState({ ...state, photoHostTrail: recentPages }, '', url);
    }
    if (next !== 'triage') { triageTurn = 'none'; retiredSingles.clear(); }
    page = next;
    submittedQuery = route.query;
    mention = null;
    peopleRequest++;
    filter = nextFilter;
    placeRegion = next === 'places' ? nextPlaceRegion : null;
    if (!keepViewer) closeLightbox();
    dialog = null;
    closeMobileNav();
    selected = new Set();
    mergeTargets = {};
    selectedClusters = new Set();
    selectedPreviews.clear();
    bulkPerson = '';
    faceMode = 'select';
    bulkBusy = false;
    assigning = new Set();
    unknownLoading = false;
    unknownCards = [];
    unknownTotal = 0;
    unknownCursor = null;
    removedClusters = new Set();
    faceCheckBanner = false;
    faceCheckAvailable = false;
    if (!refreshing) { photos = []; cards = []; total = 0; ordering = { sort: null, sorts: [], limited: false }; }
    error = '';
    if (next === 'sources') clientIdConfigured = null;
    title = pages.find(([id]) => id === next)?.[1] || (next === 'additional-groups' ? 'Additional face groups' : next === 'blind-faces' ? 'Blind face review' : next === 'duplicate-preview' ? 'Review duplicates' : next === 'face-check' ? 'Check face matches' : next === 'face-proposals' ? 'Identify unnamed faces' : next === 'search' ? 'Search' : next === 'face-backlog' ? 'Unknown face backlog' : 'Timeline');
    const version = ++pageVersion;
    additionalLookup?.abort(); additionalLookup = null;
    additionalPage = null; additionalWarning = '';
    checkAdditionalGroups();
    const coldLoad = coldLoadPending;
    coldLoadPending = false;
    const startedAt = coldLoad ? 0 : performance.now();
    refreshingView = refreshing;
    loading = true;
    try {
      if (next === 'search' ? hasSearch(submittedQuery, nextFilter) : next === 'library' || Object.keys(nextFilter).length && ['people', 'face-backlog', 'places', 'categories', 'albums', 'status'].includes(next)) {
        const searching = next === 'search';
        const endpoint = searching ? '/search?' : '/photos?';
        const searchParams = searching ? { ...nextFilter, q: submittedQuery } : nextFilter;
        const batchLimit = searching ? 300 : 500;
        const result = await api(endpoint + params({ ...searchParams, limit: Math.min(batchLimit, photoLimit) }));
        if (version !== pageVersion) return;
        while (result.items.length < Math.min(photoLimit, result.total)) {
          const batch = await api(endpoint + params({ ...searchParams, offset: result.items.length, limit: Math.min(batchLimit, photoLimit - result.items.length) }));
          if (version !== pageVersion) return;
          if (!batch.items.length) break;
          result.items.push(...batch.items);
          result.total = batch.total;
        }
        photos = result.items; total = result.total;
        ordering = { sort: result.sort ?? null, sorts: result.sorts ?? [], limited: !!result.match_pool_limited };
        if (searching && !result.text && result.people?.length === 1) title = result.people[0].name;
      } else if (next === 'people' || next === 'face-backlog') {
        await Promise.allSettled([...peopleWrites]);
        if (version !== pageVersion) return;
        const [named, unknown] = await Promise.all([api('/people?named_only=true'), getUnknownPage(next)]);
        if (version !== pageVersion) return;
        cards = named.items;
        unknownCards = unknown.items;
        unknownTotal = unknown.total;
        unknownCursor = unknown.next_cursor;
        if (next === 'people' && !Object.keys(nextFilter).length) showFaceCheckBanner(version);
      } else if (['places', 'categories', 'albums', 'sources'].includes(next)) {
        const result = await api('/' + next);
        if (version !== pageVersion) return;
        cards = result.items;
        if (next === 'sources') {
          const config = await api('/settings');
          if (version !== pageVersion) return;
          clientIdConfigured = config.client_id_env_override || !!config.values['onedrive.client_id']?.trim();
        }
      } else if (next === 'triage') {
        const result = await api('/triage');
        if (version !== pageVersion) return;
        // Forget a local retirement once the latest queue response confirms the exit.
        const stale = result.items.filter(p => p.group_id == null && retiredSingles.has(p.id));
        retiredSingles.clear();
        for (const p of stale) retiredSingles.add(p.id);
        photos = result.items.filter(p => !retiredSingles.has(p.id));
        groups = result.groups; total = result.total - stale.length;
      } else if (next === 'status') {
        const result = await api('/status');
        if (version !== pageVersion) return;
        status = result;
      }
      else if (next === 'settings') {
        const result = await api('/settings');
        if (version !== pageVersion) return;
        settings = result.values; clientIDOverride = result.client_id_env_override; clientIDLocked = result.client_id_locked;
        const labelResult = await api('/labels');
        if (version !== pageVersion) return;
        labels = labelResult.items.map(label => ({ ...label, promptsText: label.prompts.join('\n') }));
      }
      if (!refreshing && timedPages.has(next) && (next !== 'search' || hasSearch(submittedQuery, nextFilter))) {
        reportPaint(coldLoad ? 'load' : 'view', next, Object.keys(nextFilter).length > 0, startedAt);
      }
      // Album pickers need only names; refetching them after every navigation made
      // /albums the most repeated request. Reuse a recent list unless it changed here.
      if (next === 'albums' && !Object.keys(nextFilter).length) { albums = cards; albumsLoadedAt = Date.now(); }
      else if (Date.now() - albumsLoadedAt > 60000) {
        const albumResult = await api('/albums');
        if (version !== pageVersion) return;
        albums = albumResult.items;
        albumsLoadedAt = Date.now();
      }
    } catch (e) { if (version === pageVersion) error = e.message; }
    finally { if (version === pageVersion) { loading = false; refreshingView = false; } }
  }
  async function showFaceCheckBanner(version) {
    try {
      const study = await api('/face-check');
      if (version !== pageVersion) return;
      faceCheckAvailable = study.enabled && study.eligible > 0;
      if (!study.show_banner) return;
      faceCheckBanner = true;
      await tick();
      if (version === pageVersion && faceCheckBanner) await api('/face-check/events', { method: 'POST', body: { event: 'exposed', surface: 'banner' } });
    } catch (e) {
      faceCheckWarning = `Face check invitation could not be loaded or recorded: ${e.message}`;
    }
  }
  async function faceCheckBannerAction(event) {
    faceCheckBanner = false;
    try { await api('/face-check/events', { method: 'POST', body: { event, surface: 'banner' } }); }
    catch (e) { faceCheckWarning = `Face check invitation ${event === 'dismissed' ? 'dismissal' : 'start'} was not recorded: ${e.message}`; }
    if (event === 'started') navigate('face-check');
  }
  async function loadMore() {
    if (loading || photos.length >= total) return;
    loading = true;
    const version = pageVersion;
    try {
      const result = await api((page === 'search' ? '/search?' : '/photos?') + params({ ...filter, ...(page === 'search' ? { q: submittedQuery } : {}), offset: photos.length, limit: 150 }));
      if (version === pageVersion) {
        photos = [...photos, ...result.items];
        total = result.total;
      }
    } catch (e) { if (version === pageVersion) error = e.message; }
    finally { if (version === pageVersion) loading = false; }
  }
  async function showPhoto(id, groupId, version) {
    const next = await api(`/photos/${id}`);
    if (version !== viewerVersion) return;
    // A previous/next request can outlive a grid decision while another photo stays open.
    if (page === 'triage' && groupId === null && !photos.some(p => p.id === id && p.group_id == null)) return;
    detail = next;
    lightboxGroupId = groupId;
    lightboxError = ''; splitFaces = new Set();
  }
  function open(photo, groupId = null) {
    const version = ++viewerVersion;
    return perform(() => showPhoto(photo.id, groupId, version));
  }
  // Memories supplies its own photo list. `back.before` runs once the photo has loaded, and `back.onclose` learns what changed.
  // Returns an error message, or '' once the photo is open.
  async function openFromMemories(photo, list, back) {
    const version = ++viewerVersion;
    await perform(async () => {
      const loaded = await api(`/photos/${photo.id}`);
      if (version !== viewerVersion) return;
      back.before();
      detail = loaded;
      lightboxGroupId = null;
      lightboxList = list;
      lightboxError = ''; splitFaces = new Set();
      showMetadata = true;
      lightboxReturn = { ...back, junked: new Set(), changed: new Set() };
    });
    if (detail?.id === photo.id) return '';
    const message = error || 'Photo details could not be opened.';
    error = '';
    return message;
  }
  function closeLightbox() {
    viewerVersion++;
    const back = lightboxReturn;
    const id = detail?.id;
    lightboxReturn = null;
    detail = null; lightboxGroupId = null; lightboxList = null; lightboxError = '';
    if (!back || id == null) return;
    const report = () => back.onclose({ id, junked: [...back.junked], changed: [...back.changed] });
    // A junk save still in flight finishes recording its photo first.
    if (back.saving) back.saving.then(report); else report();
  }
  function viewerPhotos() {
    if (lightboxList) return lightboxList;
    if (lightboxGroupId !== null) return (groups[lightboxGroupId] || []).filter(p => !p.decision);
    return page === 'triage' ? photos.filter(p => p.group_id == null) : photos;
  }
  function peopleChanged(photoId) {
    return ({ faces, tagged, photoFaceToken }) => {
      lightboxReturn?.changed.add(photoId);
      if (detail?.id === photoId) detail = { ...detail, faces, people: tagged, photo_face_token: photoFaceToken };
    };
  }
  async function step(direction) {
    if (savingDetail) return;
    const items = viewerPhotos();
    const at = items.findIndex(p => p.id === detail.id);
    if (at >= 0 && items[at + direction]) await open(items[at + direction], lightboxGroupId);
  }
  async function decideDetail(decision) {
    if (savingDetail || !detail) return;
    savingDetail = true;
    const id = detail.id, route = pageVersion, viewer = ++viewerVersion;
    const back = lightboxReturn;
    let saved;
    try {
      if (decision !== 'junk' || (page === 'triage' && lightboxGroupId === null)) {
        await decide([id], decision, decision === 'junk');
        return;
      }
      const before = viewerPhotos(), at = before.findIndex(p => p.id === id);
      if (back) back.saving = new Promise(resolve => { saved = resolve; });
      await perform(async () => {
        try {
          await api('/decisions', { method: 'POST', body: { photo_ids: [id], decision } });
          // A memory forgets a junked photo at once, so stepping back cannot reach it.
          if (back) {
            back.junked.add(id);
            if (lightboxReturn === back) lightboxList = lightboxList.filter(p => p.id !== id);
          }
        } finally { saved?.(); }
        try {
          if (route !== pageVersion) return;
          await navigate(page, filter, placeRegion, 'refresh-detail');
          if (viewer !== viewerVersion) return;
          if (error || at < 0) { closeLightbox(); return; }
          const remaining = new Map(viewerPhotos().filter(p => p.id !== id).map(p => [p.id, p]));
          // Prefer the original successor, then a newly loaded result at the page boundary.
          const seen = new Set(before.map(p => p.id));
          const next = before.slice(at + 1).find(p => remaining.has(p.id))
            ?? [...remaining.values()].find(p => !seen.has(p.id))
            ?? before.slice(0, at).reverse().find(p => remaining.has(p.id) && remaining.get(p.id).decision !== 'junk');
          if (next) await showPhoto(next.id, lightboxGroupId, viewer);
          else closeLightbox();
        } catch (e) {
          if (viewer === viewerVersion) { closeLightbox(); throw e; }
        } finally {
          notify('Moved to junk');
        }
      });
    } finally {
      savingDetail = false;
      if (detail && document.activeElement === document.body) viewerNode?.focus({ preventScroll: true });
    }
  }
  async function refreshAfterSingleDecision(answered, advanceFrom) {
    if (page !== 'triage') return;
    for (const p of answered) retiredSingles.add(p.id);
    const at = photos.findIndex(p => p.id === advanceFrom);
    const successor = photos.slice(at + 1).find(p => p.group_id == null && !retiredSingles.has(p.id));
    const remaining = photos.filter(p => !retiredSingles.has(p.id));
    total -= photos.length - remaining.length;
    photos = remaining;
    const keepViewer = detail && !retiredSingles.has(detail.id);
    const refresh = navigate(page, filter, placeRegion, keepViewer ? 'refresh-detail' : 'replace');
    if (advanceFrom == null) return;
    // Keep reviewing loaded photos without waiting for the queue to refill.
    const next = successor ?? remaining.filter(p => p.group_id == null).at(-1);
    if (next) await open(next);
    else if (photos.length < total) {
      const version = viewerVersion;
      void refresh.then(() => {
        const first = photos.find(p => p.group_id == null);
        if (version === viewerVersion && first) return open(first);
      });
    }
  }
  async function decide(ids, decision, advance = false) {
    const answered = page === 'triage' && decision !== 'cleared'
      ? photos.filter(p => p.group_id == null && ids.includes(p.id)) : [];
    const viewer = viewerVersion;
    await perform(async () => {
      await api('/decisions', { method: 'POST', body: { photo_ids: ids, decision } });
      if (answered.length) {
        return refreshAfterSingleDecision(answered, advance && viewer === viewerVersion ? ids[0] : null);
      }
      closeLightbox();
      await navigate(page, filter);
    }, decision === 'keep' ? 'Marked as kept' : decision === 'junk' ? (advance ? 'Moved to junk' : junkNotice) : 'Decision cleared');
  }
  async function restore(photo) {
    await perform(async () => {
      await api(`/photos/${photo.id}/restore`, { method: 'POST' });
      closeLightbox(); await navigate(page, filter);
    }, 'Restore requested. OneDrive sync will recover the original.');
  }
  async function groupDecision(id, action, keep_ids = []) {
    if (groupSaving || !groups[id]) return;
    groupSaving = true;
    const version = pageVersion;
    try {
      await perform(async () => {
        await api(`/triage/groups/${id}`, { method: 'POST', body: { action, keep_ids } });
        if (version !== pageVersion) return;
        // Retire the saved group even if fetching the next suggestions is slow or fails.
        const { [id]: reviewed, ...remaining } = groups;
        groups = remaining;
        photos = photos.filter(p => String(p.group_id) !== id);
        await navigate('triage');
      }, 'Group reviewed');
    } finally { groupSaving = false; }
  }
  async function addToAlbum(ids, album = selectionAlbum) {
    if (!album) return;
    await perform(async () => {
      await api(`/albums/${album}/photos`, { method: 'POST', body: { photo_ids: ids } });
      selected = new Set();
      if (detail) detail = await api(`/photos/${detail.id}`);
    }, 'Added to album');
  }
  function showDialog(type, value = '', item = null) {
    dialog = { type, item, preview: type === 'name-person' && item?.cluster_id ? cardPreview(item) : null };
    dialogValue = value;
  }
  async function submitDialog() {
    if (!dialog || (!dialogValue.trim() && dialog.type !== 'delete-album')) return;
    const { type, item } = dialog;
    if (type === 'name-person' || type === 'name-people') {
      if (faceControlsBusy) return;
      if (type === 'name-person') {
        return changePeople(item.person_id ? `/people/${item.person_id}` : `/people/clusters/${item.cluster_id}`, {
          method: item.person_id ? 'PATCH' : 'POST', body: { name: dialogValue, ...previewField([[item.cluster_id, dialog.preview]]) },
        }, item.person_id ? [] : [item.cluster_id], 'Saved');
      }
      const [first, ...rest] = [...selectedClusters];
      if (first === undefined) return;
      return changePeople(`/people/clusters/${first}`, {
        method: 'POST', body: { name: dialogValue.trim(), cluster_ids: rest,
          ...previewField([...selectedClusters].map(id => [id, selectedPreviews.get(id)])) },
      }, [first, ...rest], 'Saved');
    }
    await perform(async () => {
      if (type === 'new-album') await api('/albums', { method: 'POST', body: { name: dialogValue } });
      if (type === 'rename-album') await api(`/albums/${item.id}`, { method: 'PATCH', body: { name: dialogValue } });
      if (type === 'delete-album') await api(`/albums/${item.id}`, { method: 'DELETE' });
      if (type === 'split') {
        await api('/people/split', { method: 'POST', body: { face_ids: [...splitFaces], name: dialogValue,
          ...(detail.photo_face_token ? { photo_face_token: detail.photo_face_token } : {}) } });
        lightboxReturn?.changed.add(detail.id);
        detail = await api(`/photos/${detail.id}`); splitFaces = new Set();
      }
      if (type.endsWith('-album')) albumsLoadedAt = 0;
      dialog = null;
      await navigate(page, filter);
    }, 'Saved');
  }
  async function refreshPeople(removed, removeImmediately = false) {
    if (page === 'people' && additionalCount) {
      additionalPage = null;
      checkAdditionalGroups(true);
    }
    const version = pageVersion;
    const request = ++namedRequest;
    const discard = () => {
      const newlyRemoved = removed.filter(id => !removedClusters.has(id));
      for (const id of newlyRemoved) removedClusters.add(id);
      for (const id of removed) selectedPreviews.delete(id);
      unknownCards = unknownCards.filter(card => !removed.includes(card.cluster_id));
      unknownTotal = unknownCursor === null ? unknownCards.length : Math.max(unknownCards.length, unknownTotal - newlyRemoved.length);
      selectedClusters = new Set([...selectedClusters].filter(id => !removed.includes(id)));
    };
    if (removeImmediately) discard();
    peoplePromise = null;
    // Click-to-name doesn't change the list of available targets. The next People visit fetches fresh counts.
    if (removeImmediately && page === 'face-backlog') return;
    try {
      const named = await api('/people?named_only=true');
      if (version === pageVersion && request === namedRequest) {
        cards = named.items;
        if (!cards.some(card => card.person_id === bulkPerson)) bulkPerson = '';
      }
    } catch (e) {
      if (version === pageVersion && request === namedRequest) error = `Saved, but couldn't refresh named people: ${e.message}`;
    } finally {
      if (!removeImmediately && version === pageVersion) discard();
    }
  }
  async function markUnknown(item) {
    if (faceControlsBusy) return;
    await changePeople(item.person_id ? `/people/${item.person_id}` : `/people/clusters/${item.cluster_id}/unknown`, {
      method: item.person_id ? 'PATCH' : 'POST',
      ...(item.person_id ? { body: { hidden: true } } : {}),
    }, item.person_id ? [] : [item.cluster_id], 'Marked as unknown');
  }
  async function merge(item) {
    const target = mergeTargets[personKey(item)];
    if (!target || faceControlsBusy) return;
    const ids = item.person_id ? [] : [item.cluster_id];
    await changePeople(`/people/${target}/merge`, { method: 'POST', body: {
      person_ids: item.person_id ? [item.person_id] : [], cluster_ids: ids, ...previewField(ids.map(id => [id, cardPreview(item)])),
    } }, ids, 'People merged');
  }
  async function browseFolder(folder = null) {
    await perform(async () => {
      const target = folder || folderStack[folderStack.length - 1];
      const result = target.virtual
        ? await api('/folders?shared=true')
        : await api('/folders?' + params({ parent: target.id, drive_id: target.drive_id, parent_path: target.shared ? target.path : null }));
      folders = target.shared ? result.folders.map(f => ({ ...f, shared: true, shared_from: f.shared_from || target.shared_from })) : result.folders;
      folderListLoaded = true;
      if (folder) folderStack = [...folderStack, folder];
    });
  }
  async function browseRoot(root) {
    if (folderStack[0].id !== root.id) folderStack = [root];
    await browseFolder();
  }
  async function backFolder(index) {
    folderStack = folderStack.slice(0, index + 1);
    await browseFolder();
  }
  async function addSharedLink() {
    await perform(async () => {
      const { folder } = await api('/shared-folder?' + params({ url: sharedLink.trim() }));
      await api('/sources', { method: 'POST', body: { drive_id: folder.drive_id, folder_item_id: folder.id, path: folder.path || folder.name } });
      cards = (await api('/sources')).items;
      sharedLink = '';
    }, 'Shared folder added. Sync will import its photos.');
  }
  async function addSource(folder) {
    await perform(async () => {
      await api('/sources', { method: 'POST', body: { drive_id: folder.drive_id, folder_item_id: folder.id, path: folder.path || folder.name } });
      cards = (await api('/sources')).items;
    }, 'Folder added. Sync will import its photos.');
  }
  async function startSignin() {
    await perform(async () => { code = await api('/auth/device-code', { method: 'POST' }); });
  }
  async function syncNow() {
    await perform(async () => { await api('/sync', { method: 'POST' }); }, 'Sync started');
  }
  async function toggleSource(source) {
    await perform(async () => {
      await api(`/sources/${source.id}`, { method: 'PATCH', body: { enabled: !source.enabled } });
      cards = (await api('/sources')).items;
    });
  }
  async function saveSettings() {
    await perform(async () => {
      settings = (await api('/settings', { method: 'PUT', body: { values: settings } })).values;
    }, 'Settings saved');
  }
  async function saveLabel(label, creating = false) {
    await perform(async () => {
      await api(creating ? '/labels' : `/labels/${label.id}`, {
        method: creating ? 'POST' : 'PATCH',
        body: { name: label.name, prompts: label.promptsText.split('\n').map(s => s.trim()).filter(Boolean), enabled: label.enabled, junk_reason: label.junk_reason || null },
      });
      labels = (await api('/labels')).items.map(item => ({ ...item, promptsText: item.prompts.join('\n') }));
      if (creating) newLabel = { name: '', promptsText: '', enabled: true, junk_reason: '' };
    }, 'Label saved. Classification will update automatically.');
  }
  async function removeSelected() {
    await perform(async () => {
      await api(`/albums/${filter.album_id}/photos`, { method: 'DELETE', body: { photo_ids: [...selected] } });
      await navigate(page, filter);
    }, 'Removed from album');
  }
  async function moveSelected(direction) {
    await perform(async () => {
      await api(`/albums/${filter.album_id}/move`, { method: 'POST', body: {
        photo_ids: [...selected], direction: direction < 0 ? 'earlier' : 'later',
      } });
      const keep = selected;
      await navigate(page, filter); selected = keep;
    }, 'Album order updated');
  }
  function closeMobileNav() {
    if (!mobileNav) return;
    mobileNav = false;
    navToggle.focus({ preventScroll: true });
  }

  async function toggleMobileNav() {
    if (mobileNav) { closeMobileNav(); return; }
    mobileNav = true;
    await tick();
    sidebar.querySelector('nav button').focus({ preventScroll: true });
  }

  function keydown(event) {
    if (outageVisible) return;
    if (event.target.closest('dialog[open]')) return;
    if (event.key === 'Escape' && dialog) { dialog = null; return; }
    if (mobileNav && event.key === 'Escape') { closeMobileNav(); return; }
    if (['INPUT', 'TEXTAREA', 'SELECT'].includes(event.target.tagName) || dialog) return;
    if (event.key === 'Escape') { closeLightbox(); selected = new Set(); }
    if (detail) {
      if (event.key === 'ArrowRight') step(1);
      if (event.key === 'ArrowLeft') step(-1);
      if (event.key.toLowerCase() === 'k') decideDetail('keep');
      if (event.key.toLowerCase() === 'j' && !event.repeat) decideDetail('junk');
    } else if (page === 'triage' && selected.size) {
      if (event.key.toLowerCase() === 'k') decide([...selected], 'keep');
      if (event.key.toLowerCase() === 'j') decide([...selected], 'junk');
    }
  }
  function date(value) { return value ? new Date(value).toLocaleString() : 'Not available'; }
  function formatBytes(value) { return value ? `${(value / 1024 / 1024).toFixed(1)} MB` : '—'; }
  function focusModal(node, initialFocus = null) {
    const previous = document.activeElement;
    const focusable = () => [...node.querySelectorAll('button:not(:disabled),input,select,a[href],[tabindex="0"]')];
    ((initialFocus && node.querySelector(initialFocus)) || focusable()[0] || node).focus({ preventScroll: true });
    const trap = event => {
      if (event.key !== 'Tab') return;
      const targets = focusable();
      const first = targets[0];
      const last = targets[targets.length - 1];
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
      if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
    };
    node.addEventListener('keydown', trap);
    return { destroy() { node.removeEventListener('keydown', trap); previous?.focus({ preventScroll: true }); } };
  }
  onMount(() => {
    const restoreRoute = (historyMode = 'none') => {
      const [initial, fragment] = location.hash.slice(1).split('?', 2);
      const next = pages.some(([id]) => id === initial) || ['search', 'face-backlog', 'face-check', 'face-proposals', 'blind-faces', 'duplicate-preview', 'additional-groups'].includes(initial) ? initial : 'library';
      const saved = history.state?.photoHostRoute;
      const route = saved?.page === next && (!['suggestions', 'blind-faces'].includes(next) || routeHash(saved) === location.hash) ? saved : null;
      const urlParams = fragment && ['library', 'search', 'people', 'face-backlog', 'duplicate-preview', 'blind-faces', 'suggestions'].includes(next) && (!route || routeHash(route) !== location.hash)
        ? new URLSearchParams(fragment) : null;
      const urlFilters = urlParams && Object.fromEntries((next === 'suggestions' ? ['id'] : ['duplicate-preview', 'blind-faces'].includes(next) ? ['view'] : filterKeys).filter(key => urlParams.has(key))
        .map(key => [key, key === 'person_ids' ? urlParams.getAll(key) : urlParams.get(key)]));
      query = next === 'suggestions' ? '' : urlParams ? urlParams.get('q') || '' : route?.query || '';
      navigate(next, urlFilters || route?.filter || {}, route?.placeRegion || null, historyMode, query);
    };
    const onPopState = () => restoreRoute();
    restoreRoute('replace');
    // Time to the HTML's first byte includes the redirect, connection setup and any tunnel
    // stall; rendering throttling doesn't affect it, so it is reported even if hidden.
    const navigation = performance.getEntriesByType('navigation')[0];
    if (navigation?.responseStart > 0) sendTiming('ttfb', navigation.responseStart, location.hash.slice(1).split('?', 1)[0] || 'library', false);
    window.addEventListener('popstate', onPopState);
    let refreshingStatus = false;
    const refreshStatus = async () => {
      if (document.hidden || refreshingStatus) return;
      refreshingStatus = true;
      try {
        if (!detail && !dialog && page === 'status') {
          try { status = await api('/status', {}, false); } catch { /* The refresh button retries visibly. */ }
        }
        if (code && page === 'sources') {
          try {
            const current = await api('/status', {}, false);
            if (current.auth.state === 'signed_in') { code = null; notify('Connected to OneDrive'); }
          } catch { /* A transient sync failure must not discard the device code. */ }
        }
      } finally { refreshingStatus = false; }
    };
    const onVisibilityChange = () => {
      if (document.hidden) { additionalLookup?.abort(); additionalLookup = null; additionalPage = null; }
      else { refreshStatus(); checkAdditionalGroups(); }
    };
    refreshTimer = setInterval(refreshStatus, 10000);
    const additionalTimer = setInterval(checkAdditionalGroups, 5 * 60000);
    document.addEventListener('visibilitychange', onVisibilityChange);
    return () => {
      clearInterval(refreshTimer);
      clearInterval(additionalTimer);
      clearTimeout(toastTimer);
      additionalLookup?.abort();
      document.removeEventListener('visibilitychange', onVisibilityChange);
      window.removeEventListener('popstate', onPopState);
    };
  });
</script>

<svelte:window on:keydown={keydown}/>
<div class="app-shell" inert={outageVisible}>
  <aside id="site-navigation" bind:this={sidebar} class:mobile-open={mobileNav}>
    <a class="brand" href="#library" on:click|preventDefault={() => navigate('library', {}, null, 'top')}><span class="brand-mark"><Icon name="sun" size={23}/></span>photohost<span class="brand-dot">.</span></a>
    <nav aria-label="Main navigation">
      {#each pages.slice(0, 7) as [id, label]}
        <button class:active={page === id || (id === 'people' && ['face-backlog', 'face-check', 'face-proposals', 'additional-groups'].includes(page))} on:click={() => navigate(id, {}, null, 'top')}><Icon name={id}/><span>{label}</span></button>
      {/each}
    </nav>
    <div class="sidebar-rule"></div>
    <nav aria-label="Library management">
      {#each pages.slice(7) as [id, label]}<button class:active={page === id || (id === 'contribute' && page === 'blind-faces')} on:click={() => navigate(id, {}, null, 'top')}><Icon name={id}/><span>{label}</span></button>{/each}
    </nav>
  </aside>
  <main on:focusin={event => { if (mobileNav && event.target !== navToggle) mobileNav = false; }}>
    <header class="topbar">
      <button class="icon-button mobile-menu" bind:this={navToggle} aria-label="Toggle navigation" aria-controls="site-navigation" aria-expanded={mobileNav} on:click={toggleMobileNav}><Icon name="menu"/></button>
      <form class="search-box" on:submit|preventDefault={submitSearch}>
        <Icon name="search" size={18}/>
        <input aria-label="Search photos" bind:this={searchInput} bind:value={query} placeholder="Search photos or @name" autocomplete="off" enterkeyhint="search" aria-autocomplete="list" aria-controls={mention && searchFocused ? 'person-suggestions' : undefined} aria-activedescendant={mention && searchFocused && suggestions.length ? `person-suggestion-${suggestionIndex}` : undefined} on:input={() => { updateMention(); scheduleLiveSearch(); }} on:click={updateMention} on:keyup={event => { if (['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) updateMention(); }} on:focus={() => { searchFocused = true; peoplePromise = null; }} on:blur={() => { searchFocused = false; if (liveSearchTimer) applyLiveSearch(); }} on:keydown={searchKeydown}/>
        {#if query}<button class="search-clear" type="button" aria-label="Clear search" on:mousedown|preventDefault on:click={clearSearch}><Icon name="close" size={16}/></button>{/if}
        {#if mention && searchFocused}
          <div class="person-suggestions" id="person-suggestions" role="listbox" aria-label="Person suggestions">
            {#each suggestions as person, index}
              <button type="button" role="option" id={`person-suggestion-${index}`} aria-selected={index === suggestionIndex} class:highlighted={index === suggestionIndex} on:mousedown|preventDefault on:click={() => choosePerson(person)}>{person.name}</button>
            {:else}<p>No matching names.</p>{/each}
          </div>
        {/if}
      </form>
    </header>
    <section class="page-heading" class:people-home={page === 'people' && !grid}>
      <RecentPages previous={recentPages} title={displayTitle}/>
      <div class="heading-actions">
        {#if additionalCount && ((page === 'people' && !grid) || page === 'contribute')}
          <a class="button primary" href="#additional-groups" on:click|preventDefault={() => navigate('additional-groups')}>{additionalPage.next_cursor === null ? `Review ${additionalCount} additional face ${additionalCount === 1 ? 'group' : 'groups'}` : 'Review additional face groups'}</a>
        {/if}
        {#if page === 'people' && !grid}<a class="button subtle" href="#face-backlog" on:click|preventDefault={() => navigate('face-backlog')}>Open full face backlog</a>{/if}
        {#if page === 'people' && !grid && faceCheckAvailable}<a class="button subtle" href="#face-check" on:click|preventDefault={() => navigate('face-check')}>Check face matches</a>{/if}
        {#if page === 'library'}<a class="button subtle" href="#contribute" on:click|preventDefault={() => navigate('contribute')}>Help improve</a>{/if}
        {#if page === 'triage'}
          {#if photos.length}<TriageRotation bind:turn={triageTurn}/>{/if}
          <a class="button subtle" href="#duplicate-preview" on:click|preventDefault={() => navigate('duplicate-preview')}>Review duplicates</a>
        {/if}
        {#if Object.keys(filter).length && !['places', 'duplicate-preview', 'blind-faces', 'suggestions'].includes(page)}<button class="button subtle" on:click={() => navigate(page)}>{page === 'face-backlog' || page === 'search' ? 'Clear filters' : `All ${page === 'library' ? 'photos' : page}`}</button>{/if}
        {#if page === 'albums'}<button class="button primary" on:click={() => showDialog('new-album')}><Icon name="plus" size={17}/>New album</button>{/if}
        {#if page === 'library'}<button class="button primary" on:click={() => navigate('sources')}><Icon name="plus" size={17}/>Add photographs</button>{/if}
        {#if ['status', 'sources'].includes(page)}<button class="button subtle" on:click={syncNow}>Sync now</button>{/if}
        {#if ['status', 'triage', 'sources'].includes(page)}<button class="button subtle" on:click={() => navigate(page, filter)}><Icon name="refresh" size={17}/>Refresh</button>{/if}
      </div>
    </section>
    {#if updateAvailable}<div class="error-banner" role="status"><Icon name="info" size={19}/><span>PhotoHost was updated. Reload to use the latest version before continuing reviews.</span><button class="button small" on:click={() => location.reload()}>Reload</button></div>{/if}
    {#if error}<div class="error-banner" role="alert"><Icon name="info" size={19}/><span>{error}</span><button aria-label="Dismiss error" on:click={() => error = ''}><Icon name="close" size={17}/></button></div>{/if}
    {#if faceCheckWarning}<div class="error-banner" role="status"><Icon name="info" size={19}/><span>{faceCheckWarning}</span><button aria-label="Dismiss face check warning" on:click={() => faceCheckWarning = ''}><Icon name="close" size={17}/></button></div>{/if}
    {#if additionalWarning}<div class="error-banner" role="status"><span>{additionalWarning}</span><button class="button small" on:click={() => checkAdditionalGroups(true)}>Retry lookup</button></div>{/if}
    {#if page === 'people' && !grid && faceCheckBanner}<div class="notice face-check-banner" role="region" aria-label="Face check invitation"><Icon name="info"/><span>Help improve face recognition: check 10 automatic names, including uncertain matches. About a minute, then you are done.</span><button class="button small primary" on:click={() => faceCheckBannerAction('started')}>Check faces</button><button class="icon-button" aria-label="Dismiss face check invitation" on:click={() => faceCheckBannerAction('dismissed')}><Icon name="close" size={17}/></button></div>{/if}
    {#if selected.size}
      <div id="photo-selection-actions" class="selection-bar" class:triage-selection-collapsed={page === 'triage' && !triageSelectionOpen}><button class="icon-button" aria-label="Clear selection" on:click={() => selected = new Set()}><Icon name="close" size={18}/></button><strong>{selected.size} selected</strong>
        <button class="button small" on:click={() => selected = new Set(photos.slice(0, 500).map(p => p.id))}>Select loaded · up to 500</button>
        <span class="selection-spacer"></span><select aria-label="Choose an album" bind:value={selectionAlbum}><option value="">Add to album…</option>{#each albums as album}<option value={album.id}>{album.name}</option>{/each}</select><button class="button small" disabled={!selectionAlbum} on:click={() => addToAlbum([...selected])}>Add</button>
        {#if activeAlbum}
          {#if ordering.sort === 'album'}<button class="icon-button" title="Move earlier" aria-label="Move earlier" on:click={() => moveSelected(-1)}><Icon name="arrowup"/></button><button class="icon-button" title="Move later" aria-label="Move later" on:click={() => moveSelected(1)}><Icon name="arrowdown"/></button>{/if}
          <button class="button small" on:click={removeSelected}>Remove</button>
        {/if}
        <button class="button small" on:click={() => decide([...selected], 'keep')}>Keep <kbd>K</kbd></button><button class="button small danger" on:click={() => decide([...selected], 'junk')}>Junk <kbd>J</kbd></button>
      </div>
    {/if}
    {#if grid}
      <div class="grid-toolbar" class:timeline-toolbar={page === 'library'}>
        <span class="grid-count">{ordering.limited ? 'Top ' : ''}<strong>{total.toLocaleString()}</strong> {page === 'search' ? 'matches' : 'photos'}{#if page === 'library' && visitDates}<span class="timeline-date-summary">{` · ${visitDates}`}</span>{/if}</span>
        <DateRange start={filter.start_date} end={filter.end_date} month={filter.month} onapply={filterDates}/>
        {#if ordering.sorts.length > 1}
          <label class="photo-sort"><span>Sort</span> <select aria-label="Sort photos" value={ordering.sort} on:change={event => navigate(page, { ...filter, sort: event.currentTarget.value }, placeRegion)}>
            {#each ordering.sorts as sort}<option value={sort}>{sortNames[sort]}</option>{/each}
          </select></label>
        {/if}
        {#if page === 'library' || page === 'search'}<PhotoFilters {filter} {albums} request={api} onapply={applyPhotoFilters}/>{/if}
        {#if activeAlbum}<button class="text-button" on:click={() => showDialog('rename-album', activeAlbum.name, activeAlbum)}>Rename</button><button class="text-button danger" on:click={() => showDialog('delete-album', '', activeAlbum)}>Delete album</button>{/if}
      </div>
      {#if photos.length}
        <Gallery {photos} {selected} onopen={open} onselect={select} onmore={loadMore} {loading} grouped={['date', 'date_asc'].includes(ordering.sort)} hasMore={photos.length < total}/>
      {:else if loading}<div class="loading-state"><div class="spinner"></div><p>Loading photos…</p></div>
      {:else}<div class="empty-state"><h2>{page === 'search' ? (hasSearch(query, filter) ? 'No matching photos' : 'Search photos') : filter.album_id ? 'No photos in this album' : 'No photos'}</h2><p>{page === 'search' ? (hasSearch(query, filter) ? 'Try another search.' : 'Enter a search term.') : filter.album_id ? 'Select photos from a grid to add them.' : Object.keys(filter).length ? 'No photos match these filters.' : 'Connect a OneDrive folder to import photos.'}</p>{#if page === 'library' && !Object.keys(filter).length}<button class="button primary" on:click={() => navigate('sources')}><Icon name="plus" size={17}/>Connect OneDrive</button>{/if}</div>{/if}
    {:else if loading && !refreshingView}<div class="loading-state"><div class="spinner"></div><p>Loading…</p></div>
    {:else if peopleCollection || ['places', 'categories', 'albums'].includes(page)}
      {#if peopleCollection && unknownCards.length && (page === 'face-backlog' || unknownExpanded)}
        <div class="selection-bar" aria-label="Assign unknown faces">
          <div class="face-toolbar-main">
            <label>Mode <select aria-label="Face assignment mode" bind:value={faceMode} disabled={faceControlsBusy} on:change={event => { unknownExpanded = true; if (event.currentTarget.value === 'click' && !cards.some(c => c.person_id === bulkPerson && c.name?.trim())) bulkPerson = ''; }}>
              <option value="select">Select groups</option>
              <option value="click">Click to name</option>
            </select></label>
            <label class="face-target">Person <select aria-label="Assign to person" bind:value={bulkPerson} disabled={faceControlsBusy}>
              <option value="">Choose a person...</option>
              {#each cards.filter(card => faceMode === 'select' || card.name?.trim()) as person}<option value={person.person_id}>{person.name || `Person ${person.person_id}`}</option>{/each}
            </select></label>
          </div>
          {#if faceMode === 'select'}
            <div class="face-selection-tools">
              <span role="status">{selectedClusters.size} selected</span>
              <details class="face-bulk-select">
                <summary>Bulk select</summary>
                <div class="face-selection-shortcuts">
                  <button class="button small" disabled={faceControlsBusy} on:click={() => { unknownExpanded = true; selectedPreviews.clear(); selectedClusters = new Set(unknownCards.slice(0, 100).map(card => card.cluster_id)); }}>Select first {Math.min(100, unknownCards.length)} groups</button>
                  <button class="button small" disabled={faceControlsBusy || !selectedClusters.size} on:click={() => { selectedPreviews.clear(); selectedClusters = new Set(); }}>Clear face selection</button>
                </div>
              </details>
            </div>
            {#if selectedClusters.size}
              <div class="face-selection-actions">
                <button class="button small primary" disabled={faceControlsBusy || !bulkPerson} on:click={assignClusters}>Assign selected</button>
                <button class="button small" disabled={faceControlsBusy} on:click={() => showDialog('name-people')}>Name selected</button>
              </div>
            {/if}
          {:else}
            <p class="face-mode-hint">Choose a person, then tap groups to assign them.</p>
          {/if}
        </div>
      {/if}
      {#if page === 'face-backlog' && (unknownCards.length || unknownCursor !== null)}
        <div class="grid-toolbar face-pagination">
          <span role="status">{unknownLoading ? 'Loading groups…' : `${unknownCards.length} of ${unknownTotal} groups loaded`}</span>
          {#if unknownCursor !== null}
            <button class="button small" disabled={faceControlsBusy} on:click={() => loadUnknown()}>Load more groups</button>
            <button class="button small" disabled={faceControlsBusy} on:click={() => loadUnknown(true)}>Load all groups</button>
          {/if}
        </div>
      {/if}
      <div class="cards-grid">
        {#each peopleCollection ? peopleSections : [{ items: visibleCards }] as section}
          {#if page === 'people'}
            {#if section.unknown && (unknownCards.length || unknownCursor !== null)}
              <h2 class="people-section"><button aria-expanded={unknownExpanded} on:click={() => unknownExpanded = !unknownExpanded}>Unknown faces ({unknownTotal}) <span>{unknownExpanded ? 'Collapse' : 'Expand'}</span></button></h2>
            {:else if !section.unknown && section.items.length}<h2 class="people-section">Named people ({section.items.length})</h2>{/if}
          {/if}
        {#each section.items as card (peopleCollection ? personKey(card) : card)}
          {@const clickToName = section.unknown && faceMode === 'click'}
          <article class="collection-card" class:person-card={peopleCollection} class:unknown-face-card={section.unknown} class:face-selected={section.unknown && !clickToName && selectedClusters.has(card.cluster_id)}>
            {#if section.unknown && !clickToName}<label class="face-select"><input type="checkbox" aria-label={`Select unknown face group ${card.cluster_id}`} checked={selectedClusters.has(card.cluster_id)} disabled={faceControlsBusy || selectedClusters.size >= 100 && !selectedClusters.has(card.cluster_id)} on:change={() => selectCluster(card)}/><span>Select group</span></label>{/if}
            <button class="collection-cover"
              disabled={clickToName && (!bulkPerson || bulkBusy || unknownLoading || assigning.has(card.cluster_id))}
              aria-busy={clickToName && assigning.has(card.cluster_id)}
              aria-label={clickToName ? `Assign unknown face group ${card.cluster_id}` : page === 'places' ? `Open ${placeRegion ? 'city' : 'state'} ${placeRegion ? cityName(card.city) : regionName(card.region)}, ${card.country || 'Unknown country'}` : undefined}
              on:click={() => {
              if (peopleCollection) {
                if (clickToName) return assignClickedCluster(card);
                navigate(page, { ...(card.person_id ? { person_id: card.person_id } : { cluster_id: card.cluster_id }), _title: card.name || 'Unnamed person' });
              }
              if (page === 'places' && !placeRegion) navigate(page, {}, { country: card.country, region: card.region });
              else if (page === 'places') navigate(page, { country: card.country, region: card.region, city: card.city, exact_place: true, _title: [cityName(card.city), regionName(card.region), card.country || 'Unknown country'].join(', ') }, placeRegion);
              if (page === 'categories') navigate(page, { label_id: card.id, _title: card.name });
              if (page === 'albums') navigate(page, { album_id: card.id, visibility: 'all', _title: card.name });
            }}>
              {#if peopleCollection && card.cover_face_id}<img data-preview-group={section.unknown ? card.cluster_id : undefined} use:lazyImage={`/photos/media/face/${card.cover_face_id}${section.unknown ? '?require_ready=true' : ''}`} alt={card.name || 'Unnamed person'} loading="lazy" on:mediaerror={() => error = 'A face preview could not load. Refresh this page to retry.'}/>{:else if card.resolved_cover_id || card.cover_photo_id}<img use:mediaImage={`/photos/media/${card.resolved_cover_id || card.cover_photo_id}/256`} alt={page === 'places' ? (placeRegion ? cityName(card.city) : regionName(card.region)) : card.name || 'Collection cover'} loading="lazy"/>{:else}<Icon name={peopleCollection ? 'people' : page} size={38}/>{/if}
            </button>
            <div class="collection-info"><h3>{page === 'places' ? (placeRegion ? cityName(card.city) : regionName(card.region)) : card.name || 'Unnamed person'}</h3><span>{card.photo_count} {card.photo_count === 1 ? 'photograph' : 'photographs'}</span>
              {#if page === 'places' && !placeRegion}<p>{card.country || 'Unknown country'}</p>{/if}
              {#if peopleCollection && !clickToName}<div class="person-actions"><button class="text-button" disabled={faceControlsBusy} on:click={() => showDialog('name-person', card.name || '', card)}>{card.name ? 'Rename' : 'Add a name'}</button>
                <button class="text-button" disabled={faceControlsBusy} on:click={() => markUnknown(card)}>Mark as unknown</button>
                {#if card.person_id && card.name}<IsThis request={api} person={card} disabled={faceControlsBusy} onchanged={id => refreshPeople([id], true)} onclose={() => checkAdditionalGroups(true)}/>{/if}</div>
                <div class="merge-control"><select aria-label="Merge into person" value={mergeTargets[personKey(card)] || ''} disabled={faceControlsBusy} on:change={event => mergeTargets = { ...mergeTargets, [personKey(card)]: event.currentTarget.value }}><option value="">Merge into…</option>{#each section.unknown ? cards : cards.filter(c => c.person_id !== card.person_id) as target}<option value={String(target.person_id)}>{target.name || `Person ${target.person_id}`}</option>{/each}</select><button class="text-button" disabled={faceControlsBusy || !mergeTargets[personKey(card)]} on:click={() => merge(card)}>Merge</button></div>
              {/if}
              {#if page === 'albums'}<button class="text-button" on:click={() => showDialog('rename-album', card.name, card)}>Rename</button><button class="text-button danger" on:click={() => showDialog('delete-album', '', card)}>Delete</button>{/if}
            </div>
          </article>
        {/each}
          {#if page === 'people' && section.unknown && unknownExpanded && unknownCursor !== null}
            <div class="people-section face-pagination">
              <span role="status">{unknownLoading ? 'Loading groups…' : `${unknownCards.length} of ${unknownTotal} groups loaded`}</span>
              <button class="button small" disabled={faceControlsBusy} on:click={() => loadUnknown()}>Load more groups</button>
            </div>
          {/if}
        {/each}
      </div>
      {#if peopleCollection ? !unknownCards.length && unknownCursor === null && (page === 'face-backlog' || !cards.length) : !visibleCards.length}<div class="empty-state"><h2>{page === 'albums' ? 'No albums' : page === 'people' ? 'No people' : page === 'face-backlog' ? 'No unknown face groups' : page === 'places' ? 'No places' : 'No categories'}</h2><p>{page === 'albums' ? 'Create an album to organize photos.' : 'Results appear after photos are processed.'}</p>{#if page === 'albums'}<button class="button primary" on:click={() => showDialog('new-album')}>Create album</button>{/if}</div>{/if}
    {:else if page === 'additional-groups'}
      <AdditionalGroups request={api}/>
    {:else if page === 'contribute'}
      <Contributions request={api} {navigate} additionalEmpty={additionalPage !== null && !additionalCount} onrefresh={() => checkAdditionalGroups(true)}/>
    {:else if page === 'changelog'}
      <Changelog request={api}/>
    {:else if page === 'memories'}
      <Memories request={api} {navigate} openPhoto={openFromMemories}/>
    {:else if page === 'suggestions'}
      {#key filter.id || 'list'}<Suggestions request={api} {navigate} id={filter.id || null} contextPage={suggestionContext} obscured={!!(mobileNav || (mention && searchFocused))}/>{/key}
    {:else if page === 'blind-faces'}
      {#if filter.view != null}
        <div class="settings-content">
          <section class="panel" role="status">
            <h2>{filter.view === 'redo' ? 'Blind answer corrections have been retired' : 'Unknown blind review mode'}</h2>
            <p>This link cannot start a review. Nothing was changed.</p>
            <button class="button primary" on:click={() => navigate('contribute')}>Choose another task</button>
          </section>
        </div>
      {:else}
        <BlindFaces request={api} {navigate}/>
      {/if}
    {:else if page === 'face-check' || page === 'face-proposals'}
      {#key page}<FaceCheck request={api} {navigate} proposals={page === 'face-proposals'} reportReady={(metric, startedAt, isCurrent) => reportPaint(metric, 'face-check', false, startedAt, isCurrent)}/>{/key}
    {:else if page === 'duplicate-preview'}
      {#key filter.view}<DuplicatePreview request={api} {navigate} initialView={filter.view || 'ready'} reportReady={(metric, view, startedAt, isCurrent) => reportPaint(metric, view, false, startedAt, isCurrent)}/>{/key}
    {:else if page === 'triage'}
      <div class="notice" class:triage-has-selection={selected.size > 0}><Icon name="info"/><span>OneDrive originals are never deleted. Local junk originals are retained for the grace period. <span class="keyboard-hint">Open a photo and press <kbd>K</kbd> to keep or <kbd>J</kbd> for junk.</span></span>
        {#if selected.size}<button class="button small triage-selection-toggle" aria-controls="photo-selection-actions" aria-expanded={triageSelectionOpen} on:click={() => triageSelectionOpen = !triageSelectionOpen}>{triageSelectionOpen ? 'Hide selection actions' : `Other actions for ${selected.size} selected`}</button>{/if}
      </div>
      <div class="triage-content">
        {#each Object.entries(groups) as [id, members] (id)}
          {@const pending = members.filter(p => !p.decision)}
          {@const previous = members.filter(p => p.decision)}
          {@const suggested = pending.filter(p => p.suggested_keeper)}
          {@const chosen = pending.filter(p => selected.has(p.id))}
          <section class="review-group duplicate-group"><div class="section-title"><div><h2>Possible duplicates</h2><p>{pending.length} to review{previous.length ? ` · ${previous.length} already decided` : ' · Similar appearance and capture times'}</p><p>{previous.length ? 'Saved choices stay unchanged.' : 'Suggested keeper: sharpest, then highest resolution.'}</p></div>
            <div class="button-row">
              <button class="button small" disabled={groupSaving} on:click={() => groupDecision(id, 'keep_all')}>{previous.length ? 'Keep remaining' : 'Keep all'}</button>
              <button class="button small" disabled={groupSaving || !suggested.length} on:click={() => groupDecision(id, 'keep_selected', suggested.map(p => p.id))}>Keep suggested, junk rest</button>
              <button class="button small" disabled={groupSaving || !chosen.length} on:click={() => groupDecision(id, 'keep_selected', chosen.map(p => p.id))}>Keep selected, junk rest</button>
              <button class="button small danger" disabled={groupSaving} on:click={() => groupDecision(id, 'junk_all')}>{previous.length ? 'Junk remaining' : 'Junk all'}</button>
            </div></div>
            <div class="review-grid">{#each pending as photo (photo.id)}<article class:review-selected={selected.has(photo.id)}><button class="review-image" data-turn={triageTurn} on:click={() => open(photo, id)}><img use:mediaImage={photo.preview_url} alt={`Similar photo ${photo.id}`} loading="lazy"/></button><label><input type="checkbox" aria-label={`Keep photo ${photo.id}`} checked={selected.has(photo.id)} on:change={() => select(photo.id)}/><span>{photo.suggested_keeper ? 'Suggested keeper' : 'Select to keep'}</span></label><small>{photo.width || '?'} × {photo.height || '?'} · {photo.taken_at_local || photo.sort_at || 'Capture time unknown'}</small></article>{/each}</div>
            {#if previous.length}
              <details><summary>Compare with already decided photos ({previous.length})</summary>
                <div class="review-grid">{#each previous as photo (photo.id)}<article><div class="review-image" data-turn={triageTurn}><img use:mediaImage={photo.preview_url} alt={`Previously ${photo.decision === 'keep' ? 'kept' : 'junked'} photo ${photo.id}`} loading="lazy"/></div><small>{photo.decision === 'keep' ? 'Previously kept' : 'Previously junked'}</small></article>{/each}</div>
              </details>
            {/if}
          </section>
        {/each}
        {#each triageReasons as reason}
          <section class="review-group"><div class="section-title"><h2>{reason}</h2></div><div class="review-grid">{#each photos.filter(p => p.group_id == null && (p.junk_reason || 'Needs review') === reason) as photo (photo.id)}<article class:review-selected={selected.has(photo.id)}><button class="review-image" data-turn={triageTurn} on:click={() => open(photo)}><img use:mediaImage={photo.thumbnail_url} alt={`Review photo ${photo.id}`} loading="lazy"/></button><label><input type="checkbox" checked={selected.has(photo.id)} on:change={() => select(photo.id)}/>Select · {Math.round((photo.junk_score || 0) * 100)}% confidence</label><div class="button-row"><button class="button small" on:click={() => decide([photo.id], 'keep')}>Keep</button><button class="button small danger" on:click={() => decide([photo.id], 'junk')}>Junk</button></div></article>{/each}</div></section>
        {/each}
        {#if total > photos.length}<p class="muted">Showing the first {photos.length} of {total} review suggestions. More appear as these are reviewed.</p>{/if}
        {#if !photos.length && !loading && !error}<div class="empty-state"><h2>No photos to review</h2><button class="button subtle" on:click={() => navigate('status', { visibility: 'junk', _title: 'Junk photos' })}>Review junk</button></div>{/if}
      </div>
    {:else if page === 'sources'}
      <div class="settings-content"><section class="panel source-intro"><div><h2>OneDrive</h2><p>Sign in, then choose folders to sync. PhotoHost does not modify or delete OneDrive files.</p>{#if clientIdConfigured === false}<p>Set the OneDrive client ID in <button class="text-button" on:click={() => navigate('settings')}>Settings</button> before signing in.</p>{/if}</div><button class="button primary" on:click={startSignin}>Sign in to OneDrive</button></section>
        {#if code}<section class="panel device-code"><h2>Sign in</h2><p>Open <a href={code.verification_uri} target="_blank" rel="noreferrer">{code.verification_uri}</a> and enter:</p><strong>{code.user_code}</strong><small>Waiting for sign-in. Code expires in {Math.ceil(code.expires_in / 60)} minutes.</small></section>{/if}
        <section class="panel"><div class="section-title"><div><h2>Connected folders</h2><p>Disabling a folder keeps imported photos.</p></div>        <button class="button subtle" on:click={() => browseRoot(sharedRoot)}>Shared with me</button><button class="button subtle" on:click={() => browseRoot(oneDriveRoot)}>Browse OneDrive</button></div>
          {#each cards as source}<div class="source-row"><span class="folder-icon"><Icon name="sources"/></span><div><h3>{source.path}</h3><p>{source.enabled ? source.phase || 'Waiting to start' : 'Disabled'} · {source.items_seen} items seen · {source.last_synced_at ? date(source.last_synced_at) : 'Not synced yet'}</p>{#if source.last_error}<p class="danger">{source.last_error}</p>{/if}</div><button class="button small" on:click={() => toggleSource(source)}>{source.enabled ? 'Disable' : 'Enable'}</button></div>{/each}
          {#if !cards.length}<p class="inline-empty">No connected folders.</p>{/if}
          <form class="setting-row" on:submit|preventDefault={addSharedLink}><span>Add a shared folder by link<small>Paste a OneDrive sharing link for a folder someone shared with you.</small></span><input class="client-input" type="url" aria-label="OneDrive sharing link" bind:value={sharedLink} placeholder="https://1drv.ms/f/..."/><button class="button small" disabled={!sharedLink.trim()}>Connect link</button></form>
        </section>
        {#if folderListLoaded}<section class="panel"><div class="folder-breadcrumb">{#each folderStack as folder, i}<button class="text-button" on:click={() => backFolder(i)}>{folder.name}</button><Icon name="chevron" size={13}/>{/each}</div>{#if folderStack[0].virtual}<p>Microsoft may omit shared folders. If one is missing, add a shortcut in OneDrive or connect its sharing link above.</p>{/if}{#each folders as folder}<div class="source-row"><span class="folder-icon"><Icon name="sources"/></span><div><button class="folder-name" on:click={() => browseFolder(folder)}>{folder.name}</button>{#if folder.shared}<p>{folder.shared_from ? `Shared by ${folder.shared_from}` : `Owner unavailable (${folder.drive_id})`}</p>{/if}</div><button class="button small" on:click={() => addSource(folder)}>Connect folder</button><button class="icon-button" aria-label={`Open ${folder.name}`} on:click={() => browseFolder(folder)}><Icon name="chevron"/></button></div>{/each}{#if !folders.length}<p class="inline-empty">No subfolders.</p>{/if}</section>{/if}
      </div>
    {:else if page === 'settings'}
      <form class="settings-content" on:submit|preventDefault={saveSettings}>
        <section class="panel"><h2>OneDrive connection</h2><p class="panel-description">Use your own Entra application registration. No credentials or tokens are stored by the API.{#if clientIDOverride} A server environment variable currently overrides this value.{/if}{#if clientIDLocked} Locked while an account is signed in; delete the server token cache to change it.{/if}</p><label class="setting-row"><span>Application (client) ID<small>Delegated Files.Read.All and offline_access permissions</small></span><input class="client-input" disabled={clientIDLocked} bind:value={settings['onedrive.client_id']} placeholder="00000000-0000-0000-0000-000000000000"/></label></section>
        <section class="panel"><h2>Junk detection</h2><p class="panel-description">These settings do not affect OneDrive originals.</p>
          {#each [['junk.triage_threshold', 'Review threshold', 'Minimum confidence for a review suggestion'], ['junk.auto_threshold', 'Automatic junk threshold', 'High-confidence items move to junk automatically']] as [key, label, description]}<label class="setting-row"><span>{label}<small>{description}</small></span><div class="range-control"><input type="range" min="0" max="1" step="0.01" bind:value={settings[key]}/><output>{Math.round(settings[key] * 100)}%</output></div></label>{/each}
          <label class="setting-row"><span>Grace period<small>Days before local junk originals are purged</small></span><input type="number" min="1" max="3650" bind:value={settings['junk.grace_days']}/></label>
        </section>
        <section class="panel"><h2>Resource limits</h2><p class="panel-description">Changes take effect on the next service check.</p>
          {#each [['sync.poll_minutes', 'Sync interval (minutes)', 1, 1440, 1], ['limits.download_concurrency', 'Simultaneous downloads', 1, 16, 1], ['limits.download_mbps', 'Download limit (Mbps)', 0.1, 1000, 0.1], ['limits.gpu_vram_gb', 'GPU memory budget (GB)', 0.1, 128, 0.1], ['limits.gpu_duty_cycle', 'GPU duty cycle (0–1)', 0, 1, 0.05], ['limits.yield_gpu_util', 'Yield at GPU utilization (0–1)', 0, 1, 0.05], ['limits.yield_cpu_load', 'Yield at CPU load (0–1)', 0, 1, 0.05]] as [key, label, min, max, step]}<label class="setting-row"><span>{label}</span><input type="number" {min} {max} {step} bind:value={settings[key]}/></label>{/each}
          <label class="setting-row"><span>Full-speed hours<small>Optional local-time window; blank means no override</small></span><select value={JSON.stringify(settings['limits.full_speed_hours'])} on:change={e => settings = { ...settings, 'limits.full_speed_hours': JSON.parse(e.currentTarget.value) }}><option value="null">No override</option><option value="[0,6]">Midnight – 6 am</option><option value="[22,6]">10 pm – 6 am</option><option value="[9,17]">9 am – 5 pm</option></select></label>
        </section><div class="save-row"><button class="button primary" type="submit">Save changes</button></div>
        <section class="panel label-editor"><h2>Categories</h2><p class="panel-description">Category changes automatically queue reclassification; existing triage suggestions update as the worker processes them. A matching category without a junk reason prevents category-only junk suggestions. Blur and duplicate checks still apply.</p>
          {#each labels as label (label.id)}
            <details><summary>{label.name}<span>{label.enabled ? 'Enabled' : 'Disabled'}</span></summary><div class="label-fields"><label>Name<input aria-label={`Label name ${label.id}`} bind:value={label.name} maxlength="160"/></label><label>Junk reason (optional)<input aria-label={`Junk reason ${label.id}`} bind:value={label.junk_reason} maxlength="160" placeholder="e.g. screenshot"/></label><label class="prompt-field">Prompts — one per line<textarea aria-label={`Prompts for ${label.name}`} bind:value={label.promptsText} rows="3" placeholder="a photo of a landscape"></textarea></label><label class="enabled-label"><input type="checkbox" bind:checked={label.enabled}/>Enabled</label><button class="button small" type="button" on:click={() => saveLabel(label)}>Save label</button></div></details>
          {/each}
          <details><summary>Add a category<Icon name="plus" size={16}/></summary><div class="label-fields"><label>Name<input aria-label="New label name" bind:value={newLabel.name} maxlength="160"/></label><label>Junk reason (optional)<input aria-label="New label junk reason" bind:value={newLabel.junk_reason} maxlength="160"/></label><label class="prompt-field">Prompts — one per line<textarea aria-label="New label prompts" bind:value={newLabel.promptsText} rows="3" placeholder="a photo of a snowy mountain"></textarea></label><button class="button small" type="button" disabled={!newLabel.name.trim() || !newLabel.promptsText.trim()} on:click={() => saveLabel(newLabel, true)}>Create label</button></div></details>
        </section>
      </form>
    {:else if page === 'status' && status}
      <div class="settings-content status-content"><div class="stats-grid">{#each [['active', 'In your library'], ['junk', 'In junk'], ['purged', 'Purged originals'], ['restore_pending', 'Restoring']] as [key, label]}<div class="stat-card"><span>{label}</span><strong>{status.counts[key].toLocaleString()}</strong></div>{/each}</div>
        <section class="panel"><div class="section-title"><div><h2>Services</h2><p>OneDrive: <strong>{status.auth.state.replaceAll('_', ' ')}</strong> {status.auth.account_label || ''}</p>{#if status.auth.last_error}<p class="danger">{status.auth.last_error}</p>{/if}</div><button class="button subtle" on:click={() => navigate('sources')}>Manage sources</button></div>
          {#each status.services as service}<div class="service-row"><span class:warning={service.state !== 'running'} class="service-dot"></span><strong>{service.service}</strong><span>{service.state}</span><small>Last heartbeat {date(service.heartbeat_at)}</small>{#if service.detail && service.detail !== '{}'}<code>{service.detail}</code>{/if}</div>{/each}
          {#if !status.services.length}<p class="inline-empty">Services have not sent a heartbeat yet.</p>{/if}
        </section>
        <section class="panel"><h2>Processing</h2><div class="table-wrap"><table><thead><tr><th>Stage</th><th>Pending</th><th>Running</th><th>Done</th><th>Failed</th><th>Skipped</th></tr></thead><tbody>{#each status.queue as stage}<tr><th>{stage.stage}</th><td>{stage.pending}</td><td>{stage.running}</td><td>{stage.done}</td><td class:danger={stage.failed > 0}>{stage.failed}</td><td>{stage.skipped}</td></tr>{/each}</tbody></table></div></section>
        <section class="panel"><h2>Originals and recovery</h2><p>Purging removes local junk originals only. Restore requires the unchanged original on OneDrive.</p><div class="button-row"><button class="button subtle" on:click={() => navigate('status', { original_state: 'purged', visibility: 'all', _title: 'Purged photos' })}>Browse purged · {status.counts.purged}</button><button class="button subtle" on:click={() => navigate('status', { visibility: 'junk', _title: 'Junk photos' })}>Review junk · {status.counts.junk}</button><button class="button subtle" on:click={() => navigate('status', { original_state: 'unrecoverable', visibility: 'all', _title: 'Unrecoverable originals' })}>Unrecoverable · {status.counts.unrecoverable}</button></div></section>
        <section class="panel"><h2>Review thresholds</h2><p>Review: {Math.round(status.thresholds['junk.triage_threshold'] * 100)}% · Automatic junk: {Math.round(status.thresholds['junk.auto_threshold'] * 100)}% · Grace period: {status.thresholds['junk.grace_days']} days</p><button class="text-button" on:click={() => navigate('settings')}>Adjust settings →</button></section>
        <section class="panel"><h2>Database backups</h2><p>Daily snapshots retain the seven most recent backups.</p><div class="service-row"><strong>{status.backup.state}</strong>{#if status.backup.file}<span>{status.backup.file} · {status.backup.retained} retained</span>{/if}{#if status.backup.error}<p class="danger">{status.backup.error}</p>{/if}</div><p>Backups exclude photos and OneDrive tokens. Back up originals and secrets separately.</p></section>
        <section class="panel"><h2>Errors</h2>{#if status.heartbeat_error}<div class="error-row"><strong>API heartbeat</strong><p>{status.heartbeat_error.error}</p><small>{date(status.heartbeat_error.at)}</small></div>{/if}{#each status.errors as item}<div class="error-row"><strong>Photo {item.photo_id} · {item.stage}</strong><p>{item.error}</p><small>Attempt {item.attempts} · {date(item.updated_at)}</small></div>{/each}{#each status.sources.filter(s => s.last_error) as source}<div class="error-row"><strong>{source.path}</strong><p>{source.last_error}</p></div>{/each}{#if !status.heartbeat_error && !status.errors.length && !status.sources.some(s => s.last_error)}<p class="inline-empty">No processing or source errors.</p>{/if}</section>
      </div>
    {/if}
  </main>
</div>

{#if detail}
  <div class="lightbox" bind:this={viewerNode} role="dialog" aria-modal="true" aria-label="Photograph viewer" tabindex="-1" inert={outageVisible} use:focusModal>
    {#if error}<div class="error-banner" role="alert">{error}</div>{/if}
    <div class="lightbox-toolbar"><button class="icon-button" aria-label="Close photograph" on:click={closeLightbox}><Icon name="close"/></button><span>{date(detail.sort_at)}</span><div class="toolbar-spacer"></div>{#if page === 'triage'}<TriageRotation bind:turn={triageTurn}/>{/if}<button class="button dark" disabled={savingDetail} on:click={() => decideDetail('keep')}><Icon name="check" size={16}/>Keep</button><button class="button dark" disabled={savingDetail} on:click={() => decideDetail('junk')}><Icon name="trash" size={16}/>Junk</button><button class="icon-button" aria-label="Toggle photo information" on:click={() => showMetadata = !showMetadata}><Icon name="info"/></button></div>
    <div class="lightbox-body"><div class="lightbox-image"><button class="previous icon-button" aria-label="Previous photograph" disabled={savingDetail} on:click={() => step(-1)}><Icon name="back"/></button>
      {#key detail.id}{#if page === 'triage' && triageTurn !== 'none'}
        <div class="turned-preview" data-turn={triageTurn}><img use:mediaImage={detail.preview_url} alt={`Photo taken ${date(detail.sort_at)}`}/></div>
      {:else}
        <img use:mediaImage={detail.preview_url} alt={`Photo taken ${date(detail.sort_at)}`}/>
      {/if}{/key}
      <button class="next icon-button" aria-label="Next photograph" disabled={savingDetail} on:click={() => step(1)}><Icon name="chevron"/></button>{#if detail.original_state !== 'present'}<div class="original-banner">Original {detail.original_state}. Preview retained.{#if detail.original_state === 'purged'}<button on:click={() => restore(detail)}>Restore original</button>{/if}</div>{/if}</div>
      {#if showMetadata}<div class="metadata"><h2>Photo details</h2><dl><dt>Taken</dt><dd>{date(detail.taken_at_local || detail.sort_at)}<small>{detail.taken_at_source ? `From ${detail.taken_at_source}` : 'Import date; capture date unknown'}</small></dd><dt>Camera</dt><dd>{[detail.camera_make, detail.camera_model].filter(Boolean).join(' ') || 'Not recorded'}</dd><dt>Image</dt><dd>{detail.width || '?'} × {detail.height || '?'} · {detail.ext.toUpperCase()} · {formatBytes(detail.bytes)}</dd><dt>Location</dt><dd>{[detail.city, detail.region, detail.country].filter(Boolean).join(', ') || 'Not recorded'}{#if detail.lat != null}<small>{detail.lat.toFixed(5)}, {detail.lon?.toFixed(5)}</small>{/if}{#if detail.city || detail.region || detail.country}<small>Location data: <a href="https://www.geonames.org/" target="_blank" rel="noreferrer">GeoNames</a> · <a href="https://creativecommons.org/licenses/by/4.0/" target="_blank" rel="noreferrer">CC BY 4.0</a> (derived)</small>{/if}</dd><dt>Original</dt><dd>{detail.original_state}{#if detail.original_state === 'present'}<a href={detail.original_url} target="_blank" rel="noreferrer">Open original ↗</a>{/if}</dd></dl>
        {#if detail.source_items.length}<h3>In OneDrive</h3>{#each detail.source_items as item}<p class="source-path">{item.path}{item.remote_deleted ? ' (removed remotely)' : ''}</p>{/each}{/if}
        <h3>People in this photo</h3>
          {#key detail.id}<FaceLabels faces={detail.faces} tagged={detail.people || []} photoId={detail.id} photoFaceToken={detail.photo_face_token || null} {api} onchanged={peopleChanged(detail.id)}/>{/key}
          {#if detail.faces.length}<details><summary>Split into a new person</summary><p class="muted small-copy">Select faces to split them into a new person.</p>{#each detail.faces as face}<label class="face-row"><input type="checkbox" checked={splitFaces.has(face.id)} on:change={() => { splitFaces = new Set(splitFaces); splitFaces.has(face.id) ? splitFaces.delete(face.id) : splitFaces.add(face.id); }}/><img use:mediaImage={`/photos/media/face/${face.id}`} alt="" loading="lazy"/><span>{face.name || 'Unknown'}</span></label>{/each}<button class="button small" disabled={!splitFaces.size} on:click={() => showDialog('split')}>          Split selected into new person</button></details>{/if}
        {#key detail.id}<PhotoCategories request={api} photo={detail} onbrowse={label => { closeLightbox(); navigate('categories', { label_id: label.id, _title: label.name }); }}/>{/key}
        <h3>Albums</h3><div class="tags">{#each detail.albums as album}<span>{album.name}</span>{/each}</div><div class="album-picker"><select aria-label="Album for this photograph" bind:value={albumTarget}><option value="">Choose album…</option>{#each albums as album}<option value={album.id}>{album.name}</option>{/each}</select><button class="button small" disabled={!albumTarget} on:click={() => addToAlbum([detail.id], albumTarget)}>Add</button></div>
        {#if detail.decision}<p class="muted">Your decision: {detail.decision} <button class="text-button" disabled={savingDetail} on:click={() => decideDetail('cleared')}>Clear</button></p>{/if}
        {#if lightboxError}<p class="danger">{lightboxError}</p>{/if}
      </div>{/if}
    </div>
  </div>
{/if}

{#if dialog}
  <div class="modal-backdrop" role="presentation" inert={outageVisible}><div class="modal" role="dialog" aria-modal="true" aria-label={dialog.type === 'delete-album' ? 'Delete album' : dialog.type === 'new-album' ? 'New album' : dialog.type === 'split' ? 'Split person' : 'Name'} tabindex="-1" use:focusModal={['name-person', 'name-people'].includes(dialog.type) ? 'input' : null}><form on:submit|preventDefault={submitDialog}><div class="section-title"><h2>{dialog.type === 'delete-album' ? 'Delete album?' : dialog.type === 'new-album' ? 'New album' : dialog.type === 'split' ? 'Split person' : 'Name'}</h2><button class="icon-button" type="button" aria-label="Close dialog" on:click={() => dialog = null}><Icon name="close"/></button></div>{#if error}<p class="danger" role="alert">{error}</p>{/if}{#if dialog.type === 'name-people'}<p>Apply one name to {selectedClusters.size} selected face groups.</p>{/if}{#if dialog.type === 'delete-album'}<p>Delete “{dialog.item.name}”? Photos will remain in the library.</p>{:else}<label>Name<input bind:value={dialogValue} maxlength="160" placeholder={dialog.type.includes('person') || dialog.type === 'name-people' || dialog.type === 'split' ? 'Person name' : 'Album name'} required/></label>{/if}<div class="button-row"><button class="button subtle" type="button" on:click={() => dialog = null}>Cancel</button><button class="button primary" type="submit" disabled={bulkBusy}>{dialog.type === 'delete-album' ? 'Delete album' : 'Save'}</button></div></form></div></div>
{/if}
{#if toast}<div class="toast" role="status"><Icon name="check" size={18}/>{toast}</div>{/if}
{#if unavailable}<Unavailable bind:visible={outageVisible} onrecovered={recovered}/>{/if}
