# Public API and photo library

Run `python -m api` after `python -m contracts.migrate`. It listens on port 8000;
`PHOTOHOST_BIND` can restrict the listening interface. This is a trusted,
single-user LAN application, **not an Internet-facing authenticated service**.
All owner resolution goes through `current_user()` (currently user 1), and
HTTP requests cannot supply an owner ID.

## Frontend

From `api/frontend`, run `npm ci` and `npm run build`. FastAPI serves the built
Svelte application at `/photos/`; `/photos` redirects there. All JSON endpoints
are under `/photos/api`, all media under `/photos/media`. Vite's development
server proxies API/media requests to port 8000. No frontend assets, fonts,
analytics, or photo data are requested from third-party services.

Run `npm run check` to check Svelte components with TypeScript 7. The
`@typescript/native` alias supplies the native compiler; `svelte-check` still
needs the TypeScript 6 JavaScript API, so keep both dev dependencies.

Browser Back/Forward restores pages, collection filters, Places drill-downs,
and submitted searches. Reloading retains the current history entry's view;
refreshing a view does not add a navigation entry. Breadcrumbs beside the page
title return to up to three actual previous entries in this tab, including their
filters. Links, buttons and searches within a page add to the trail; choosing a
page from the menu (or the PhotoHost logo) starts a fresh trail, even for the
page already open. Back/Forward restores each entry's own trail. Opening a link
directly starts with no breadcrumbs. The trail is kept
in browser history and is not reported to the server.
Submissions preserve the current scroll position, and same-view refreshes keep
existing content visible while fetching updates, including already-loaded
timeline pages.

**Suggestion box** (`#suggestions`) stores owner requests and agent replies
separately from photo-labeling feedback. It supports text, optional app-page
context without search values, conversation history, clarification, unread
replies, closing/withdrawal and explicit reopening. Access uses the current
trusted LAN/Tailscale boundary through `current_user()`; there is no extra
sign-in or pairing requirement. Do not paste secrets or private library data.
Text is escaped, never rendered as HTML, and no attachment/URL is fetched.
On phones, the new-suggestion form keeps Submit suggestion, Back to list and
Discard draft in one equal-width row with touch-sized buttons.

Submissions are saved before any agent is contacted. The API uses per-operation
idempotency keys and revision checks; failed/stale saves preserve the UI draft.
While a save is in flight, the toolbar shows **Saving…**. If the receipt is
lost, **Retry original request** resends the same request without creating a copy.
GETs never mark replies read. Agent state/replies cannot be written through HTTP.
Processing says **Not connected yet** until the separately activated router
actually runs. A sent assignment is not Working, and a code handoff is not
Completed. See [router setup, protocol and recovery](suggestion-router.md).

**Changelog** (`#changelog`) lists notable deployed changes, newest first, from
`api/changelog.json` via `GET /photos/api/changelog`. Each entry is a real
`date` plus at most two plain sentences with no area or agent tag; trivial
fixes are left out. `api/changelog.py` enforces these rules in tests and when
serving, and a bad file returns 503. Main adds entries when it deploys.

**Memories** (`#memories`) is an early scaffold for trying out ways to revisit
photos; it is not a recommendation system. Each of four modes is a plain query
over the owner's active, dated photos with ready previews, followed by an even,
deterministic sample (the same question gives the same photos; nothing is
learned or shuffled). Every mode shows as
a gallery grouped by year or month and as a slideshow (button, tiles, arrow
keys, Space, swipe, Esc; the **Slideshow** button autoplays unless the device
asks for reduced motion). In the slideshow, stepping slides the next photo in
from the side and autoplay crossfades; the current photo stays until the next
has loaded. Modes: **Person over time** (one named person, grouped
by year), **This day** (a date's anniversary in earlier years, within 0 to 7
days either side, grouped by anniversary year; the current year is excluded),
**Year recap** (one year, grouped by month; defaults to the latest earlier year
with photos) and **Our family** (up to 8 named people, any of them or all
together in one photo, grouped by year). Limits: only photos with a known date
taken between 1900 and the current year, so undated and clock-error photos are
skipped; only named, not hidden people; images only; at most 200 photos per
request (60 by default), always reported as "Showing N of M".

The landing page has a horizontal row per mode, with up to three ready-made
memories and a blurred **Create your own** card at the end. Suggestions use the
three named people with the most eligible photos, three anniversary windows,
the three latest earlier years, and pairs of those people (not inferred family
relationships). Sparse libraries show fewer cards with an explanation. Single
preview thumbnails crossfade to the next every six seconds while the page is
visible; **Pause previews** stops rotation, and reduced-motion devices start
paused. On devices that ask for reduced motion, slideshow and preview
transitions are off and photos change at once.

In a gallery, **Select photos** then **Remove & replace** excludes the selected
photos from that memory and fills their places with other matching photos.
Unselected photos stay, removals do not reappear, and a shortage is reported
explicitly. Nothing in the library is deleted or relabeled. Changes are kept
when returning to the same selection from the landing page, but only until
leaving the Memories page; **Reset selection** restores the original sample.
Each selection can exclude up to 2,000 photos before it must be reset.

Set **Photo limit** to 1–200 and **Apply**. Increasing the limit keeps the
current photos; decreasing it resamples the memory. **Prefer variety** (on
by default) compares available 64-bit perceptual hashes from the same local
capture day, skipping shots within 10 differing bits of a recent representative
(up to 12) or a pinned photo. Family selection favors the shot with more selected
people. Photos without hashes remain eligible. This is a bounded heuristic, not
junk detection: it never changes duplicate groups or decisions. It can return
fewer photos than requested; the match count is before similarity filtering.
Choose **Include similar shots** to turn it off. Changing the preference resamples;
neither resizing nor changing it restores explicitly removed photos.

**Save to album** takes the gallery's displayed photos, in slideshow order.
Choose an existing album name or use/create an exact name, then **Save photos**.
The destination is a unique name in your library, not a reusable album ID. If
multiple albums have that name, choose another name or rename one in Albums. The atomic
`POST /photos/api/albums/save-selection` adds only missing entries without
reordering existing entries. If any photo is unavailable, none are added and
no album is created. After a lost response, retrying an unchanged destination
cannot duplicate entries. Closing the picker without saving writes nothing.

The slideshow's **Photo details** button opens the shown photo in the same
Photo details view as the library, where faces, categories and junk can be
handled. Junk there opens the next photo in the memory, and closing returns to
the photo last viewed. The memory is then resynced: a junked photo is dropped
and replaced, and a photo the server no longer matches after a relabel is
replaced too. Photos whose match changed only through another photo's label are
not tracked, so a later replacement may be refused and the page then offers
reset.
Endpoints are `GET /photos/api/memories/options`, `GET /photos/api/memories`,
`GET /photos/api/memories/suggestions` and the read-only
`POST /photos/api/memories/replace` (same selection query, a JSON body of
`keep_ids` and cumulative `exclude_ids`). Every kept ID must still match the
owner, visibility, date and people filters; otherwise the request is refused
and the page offers reset. Exclusions are never saved server-side. All requests
send the viewer's local calendar date. See OpenAPI for parameters. Memories
appears as `other` in page timing.

The landing page resolves the suggested people and family cards together in
one read snapshot. Their counts and previews use the same selection rules as
an opened memory; nothing is cached between requests.

Page-data GETs retry proxy 502/503 failures at roughly 1, 3 and 7 seconds
after the first failure. API errors (including query timeouts), HTTP 504,
network exceptions and writes are not replayed. Background status and
suggestion polls retain their own refresh schedules.

The timeline loads bounded pages and virtualizes month headings and image rows,
so only the viewport and an overscan buffer create DOM elements. In the date
picker, choose a start date, an end date, or both. Each specified day is
included; a blank start or end leaves that side unrestricted. Apply with both
blank or use **All dates** to clear the filter. The photos API accepts
`start_date` and `end_date` independently as `YYYY-MM-DD` dates. Every grid supports multi-select and album
membership; albums support earlier/later reordering, rename, and deletion.
Deleting an album does not delete its photos. Earlier/later movement operates
on the server's full album order, including photos outside loaded grid pages.
Bulk operations accept up to 500 selected photos per request. Album cards count
only active photos and never use junk photos as covers; junk memberships are
preserved so keeping or restoring a photo makes it reappear automatically.
Album moves write only the positions that changed, without renumbering the
rest of the album or imposing a total-album size cap.

People can be browsed before naming. Named people and unnamed clusters can be
merged into an existing named person; photo details allow selecting detected
faces and splitting them into a new person. Face previews identify the relevant
person even when a photo contains multiple faces. Corrections write only mappings
and overrides, never worker-owned face assignments.
The ten-face **Check face matches** batches keep their stable review ordering,
priority rules and targeted/uniform mix. Margin scoring reads embeddings in
face-ID order (at most 4096 IDs per query), independently of the randomized
review order, releasing each vector batch before fetching the next, and bounds
each score matrix to 1024 candidates. Only scalar margins survive between
batches; the raw candidate embedding buffer stays at most 8 MiB. This avoids
repeatedly rereading sqlite-vec embedding chunks between random samples;
the next batch is still assigned only when explicitly requested. Within one
API process, up to 32768 faces' scalar own/other similarity maxima are reused
between requests. Eligibility, person mappings and embedding fingerprints are
rechecked each time. New verified examples update those maxima; removing or
changing an example rebuilds the scores. No queues, assignments or raw
candidate vectors are retained by this cache. So the first batch after a
restart does not rescore the whole review pool, the API fills this cache at
startup for the owner of the latest
face-check event, from a read-only snapshot and only when both face-check
settings are on. This also applies when the app uses the standard
`PHOTOHOST_ROOT/db/photos.sqlite` database rather than an explicit path.
A blue/green slot candidate (`PHOTOHOST_SLOT`) does this
before it reports ready, while the old slot keeps serving; otherwise it starts
in a low-priority background thread before serving begins and readiness does
not wait. The background load holds the margin lock from before serving
starts, so a queue request that arrives during it waits for the remaining load
rather than scoring the pool cold or twice. Removing or changing a verified example still rebuilds the
scores on the next batch. Set `PHOTOHOST_FACE_CHECK_PREWARM=0` to skip it.
Queue requests and the startup prewarm use a 64 MiB SQLite page cache so adjacent sqlite-vec lookups
can reuse embedding-chunk pages; other request connections retain SQLite's
default 2 MiB cache. This is separate from the 8 MiB raw-vector buffer and
scalar score cache, and is released when the request connection closes.
After each successful ordinary queue save commits, the API emits one INFO
`Face check queue` record: `mode=optimistic|locked`, `attempts=1|2|3`,
`selection_s`, `transaction_s`, and `total_s`. Selection time sums all plans,
including discarded ones. Transaction time sums writer acquisition, work and
commit; on locked fallback it also includes the final selection, so it overlaps
selection time and is not a pure lock-held timer. Total time covers the ordinary
handler path, not database admission, response transfer or browser readiness.
No review IDs, names, scores or payloads are logged. Held lookaheads and failed
requests do not emit a success record; use proxy statuses/timings for those.
The existing private container-log retention applies. These diagnostics measure
fallback frequency among successful ordinary requests, not among all queues.
That denominator includes empty and disabled ordinary responses.
The `python -m api` entry point enables the `api.app` INFO logger through
Uvicorn's existing stderr handler; unrelated library loggers keep their defaults.
Client-disconnect INFO records use route templates, never concrete path identifiers.
Use the search bar for person lookups: type `@` to suggest names and select one
with the mouse or arrow keys and Enter. Names are inserted as `@"Taylor Smith"`
so spaces, quotes, and punctuation are preserved. Multiple mentions require
every named person in the same photo, for example `@"Taylor Smith" @Alex beach`.
Remaining text is a semantic search within those photos; mentions alone do not
require the text model or photo embeddings and support pagination using
`offset` and `limit` on `/photos/api/search`, with an exact `total`.
Semantic pages use sqlite-vec KNN with the filters applied inside it, and they are
exact: ties at a page boundary widen the search. If `offset + limit` would need
more than 4096 neighbours, the request falls back to a full vector scan.
Both photo endpoints return the applied `sort` and available `sorts`:
`date`/`date_asc` (timeline date), `added`/`added_asc` (PhotoHost ingest),
`updated` (last library change) and `recently_labeled` (latest current
assignment or manual tag among selected people, otherwise all visible people;
undated last). `album` requires an album; `relevance` requires search words.
The default is relevance, then album position, otherwise date descending.
Explicit non-relevance text sorts order the 300 nearest eligible results
before pagination; `total` counts that set and `match_pool_limited` indicates
whether there are more results in relevance order.
Matches include both face identities and manual person tags.
Full unquoted names also work;
quote names when a shorter name overlaps a longer one. Unknown, hidden, and
ambiguous names produce an explicit error. Named-person cards open this same
search instead of a separate person-filter view.
Merge destinations are selected independently on each person's card and reset
when the People view reloads.

**People** and **Help improve** show a prominent **Review additional face groups**
shortcut only when there are extra matches from reviewed examples. When the count
is known the shortcut includes it. The directory opens the person's existing
**Is this &lt;name&gt;?** dialog directly on the additional list. Empty or paused
results hide the shortcut; a direct link still explains either state. Availability
is checked without blocking the page, on return to a visible tab and every five
minutes while one of these pages is visible. `GET /photos/api/people/additional-groups`
checks only the current owner's cached candidates, two people per page (`after` / `next_cursor`).
Empty candidate pages are skipped until a verified match or the end; raw cache
rows and ordinary matches never count. These reads do not offer a review, change
a name, or reorder usual matches.

In **Is this &lt;name&gt;?**, Done stays in a fixed header while only the cards
scroll. Answered cards leave inactive slots so the remaining faces and buttons
stay put during a batch. Both the usual and additional lists use this layout.

The **Is this &lt;name&gt;?** suggestion undo endpoint reverses the most recent
successful Yes or No choice for a group/person pair. Undoing Yes
also restores the prior assignment and training labels/rejections. Undo refuses
to overwrite a group that has changed since that choice.
The dialog preserves its usual twelve visual matches, including their order
and preview crops. **From reviewed examples** means the worker independently
supported that same group and crop. When other groups qualify, **Additional
groups from reviewed examples** opens them separately; they do not displace
ordinary results. Neither label is a confidence percentage or a measured accuracy gain.
Yes assigns the whole group. Only the displayed crop can receive a direct preview
receipt. A replay answer is refused if its inputs changed; use **Refresh
suggestions** to see current offers. Missing, stale or paused replay results
never block the ordinary matcher. An explicit rejection on any current member
excludes that group from replay.
The collapsible **Unknown faces** section on People starts with 24 groups and
loads more on demand. **Open full face backlog** opens a dedicated page that
loads 100 groups at a time and offers **Load all groups**. Both pages lazy-load
face thumbnails near the viewport, with at most four image requests in flight,
and show groups with the most photos first. Scrolling away removes queued
previews; navigating away cancels their loading. This bounds HTTP/2 fan-out
without increasing the API's database admission limit. Failed previews show a
refresh-to-retry message. Select matching
groups (up to 100 at a time), then **Assign
selected** to an existing person or **Name selected** to create one name for the
entire selection. Alternatively, switch to **Click to name**, choose an existing
name, and click each matching thumbnail to assign its group immediately.
Each selection represents a face cluster, so all faces in those groups are assigned,
not just the preview face. In **Select groups** mode on either page, choose a
name from a card's **Merge into…** dropdown and press **Merge** to assign just
that group. No checkbox selection is needed. Enabled card actions, photograph
counts, and group-loading progress on both pages must meet 4.5:1 text contrast,
including on selected cards.
`GET /photos/api/people/unknown?limit=24` returns `items`, `next_cursor` (null at
the end), and `total` on the first page. Pass `next_cursor` as `after` for the
next page. The server orders by distinct active photo count (largest first),
then by cluster ID for ties. The cursor stays usable after group assignment.
`GET /photos/api/people?named_only=true` lists people without unknown groups.
When answering a token-bound replay suggestion the client may include `replay_list`
(`usual` or `additional`) and the decoded `preview_face_id`. Without a replay token
no replay answer receipt is created. The receipt is private, opt-in and linked to
undo; No rejects the group suggestion, not the identity of every face inside it.
`POST /photos/api/people/clusters/{cluster_id}` accepts an optional `cluster_ids`
list of up to 99 additional groups to name together in one atomic transaction.
Use **Mark as unknown** for background people or anyone you do not want to
identify. This persists the group's hidden state, removes it from People and
merge choices, and excludes its faces from photo details and person filters.
Photos remain in the library, and future faces assigned to that cluster stay
excluded. The API accepts `POST /photos/api/people/clusters/{cluster_id}/unknown`
for unnamed groups and `PATCH /photos/api/people/{person_id}` with `hidden: true`
for existing people. Setting `hidden: false` restores an existing person. Person
updates preserve fields omitted from the request.

Places are organized by state or region, then city; locations with the same
state name in different countries remain separate. Missing location components
are shown as unknown. The photos API's `exact_place=true` matches all three
components, treating omitted or empty components as missing; without it,
omitted location filters continue to match any value unless `exact_region=true`
selects a state group. That flag treats omitted country and region as missing
but leaves an omitted city unrestricted. When both country and region are
missing, the group contains city-only photos, not photos without a location.
The filter dialog requests `/places?include_junk=true` so places unique to junk
photos remain selectable; `/places` still lists only active photos by default.

Triage is grouped by reason and near-duplicate group, with suggested keepers,
bulk decisions, and group decisions. Duplicate groups with no detected faces come
first because owners almost always junk their non-keepers. Open a photo to use left/right navigation,
`K` to keep, `J` to junk, and Escape to close. In Photo details, **Junk**
shows “Moved to junk” and opens the next photo in the same
results or duplicate group. At the end it shows the nearest earlier non-junk
photo if one remains; otherwise it returns to the list. A failed save stays on
the current photo. Within a duplicate group,
left/right navigation includes every undecided group member, including an unflagged
suggested keeper. Previously kept or junked members are available separately for
comparison; group actions never change or re-record those decisions. If a batch looks sideways,
set **Review rotation** in Triage or in the open photo. It turns all previews
for this visit, including already cached ones. Set it to **None** or leave Triage
to reset it. It does not edit originals, thumbnails, or review decisions.
Status exposes original recovery,
pipeline errors, source errors, queue counts, heartbeats, and backup state.
Periodic Status and pending OneDrive sign-in checks pause while the tab is
hidden, refresh on return, and do not stack up when a poll is slow.
Face runs from an older model version count as pending rather than current
errors while they await reprocessing.

**Help improve** (`#contribute`, also linked from Timeline) ranks useful contributions:
junk conflicts that may put photos at risk, short face-check batches, junk triage,
then ready duplicate comparisons. `GET /photos/api/contributions` returns owner-only
task counts and distinct explicit reviews over the last seven days. It uses a read
transaction and creates no assignments, exposures or decisions. Empty/paused
tasks are hidden. Review totals are evidence collection, not measured accuracy
or a promise that training has happened.

**Triage > Review duplicates** (`#duplicate-preview`) compares keeper A with
candidate B using originals, side-by-side synchronized scrolling, 100% detail,
and a single-image A/B flip. Only the selected pair's originals load; pair
metadata uses bounded keyset pages (12 in the UI, at most 24 through the API).
Existing triage/Keep decisions and experimental proposals are shown separately.
**Correct, junk it (feedback only)** and **Keep both (false positive)** save
append-only feedback, not photo decisions. Saving either review automatically
advances to the next pair, loading the next page when needed; failed saves leave
the current pair selected. Both photos must remain active, and explicit Keeps
on the candidate always block a proposal. A false-positive review vetoes later evaluations of the same ordered
pair until a newer review of that pair corrects it. No shadow action hides or purges a photo.

The UI defaults to `view=ready`: evaluated, unreviewed pairs (excluding errors).
Technical experiment diagnostics are collapsed and both comparison buttons say
**feedback only**. Pending work does not ask for unusable judgments.
`#duplicate-preview?view=conflicts` deep-links directly to unresolved junk conflicts.

`GET /photos/api/duplicate-preview?after=0&limit=12&view=unreviewed` returns
unreviewed ordered pairs by default, so leaving and returning resumes at the next
unreviewed pair. The `view` filter can be `reviewed` or `all` to inspect prior
work, or `conflicts` to list pairs whose latest review is Keep both while
candidate B is still marked junk (count in `keep_both_junk`; each item has
`keep_both_conflict`). Keep both never changes a photo decision; the UI offers
an explicit **Keep B** that uses the normal restore endpoint. Feedback records
both photos' decisions at review time. Filtering is based on the latest saved feedback for each ordered pair,
even if that feedback references an older evaluation. Keyset paging (`after`)
continues within the selected view. The response includes current pairs,
`next_cursor`, and counts/precision by evidence class. `include_summary=false` skips technical
aggregates for the fast review queue; the default remains `true`. The UI consumes
loaded pairs after successful answers and preloads the next two originals in
temporary bounded memory, without changing the originals' revalidate-every-use policy.
Selecting a pair whose background original is still loading reuses that pending
fetch instead of downloading it again through the image element. Decisions
remain disabled until both originals load; a failed preload falls back to the
normal image request with the existing visible retry warning.
Originals advertised above the 12 MiB background limit are rejected at the
response headers instead of downloading 12 MiB before retrying when shown.
Responses without a usable length still enforce the limit while streaming.
Mobile defaults to single-image flip with sticky, adjacent decision controls.
Every API response carries `X-PhotoHost-Build` (a hash of the served
`index.html`); when it changes, open tabs show a reload banner so review pages
do not keep running old code after a deploy.
`proposed` counts detector check-passes before Keep/feedback vetoes. Precision is correct reviews divided
by all reviewed detector matches, not a population accuracy estimate;
only the latest feedback per current evaluation counts. Pending and abstained
pairs remain inspectable. `POST /photos/api/duplicate-preview/{evaluation_id}/feedback`
accepts new labels `{"label":"exact_duplicate"}`,
`{"label":"redundant_near_duplicate"}`, or `{"label":"keep_both"}`.
Exact and redundant-near are positive examples for duplicate-vs-not-duplicate
evaluation, while the subtype is retained separately. Legacy `decision` values
remain accepted and are reported as unspecified exact/near labels.
Saving a label never changes a photo's junk decision. The separate
`POST /photos/api/duplicate-preview/feedback/{feedback_id}/decision` endpoint
accepts an explicit `{"decision":"keep"}` or `{"decision":"junk"}` and links
that human junk decision to its duplicate label. `{"decision":"prefer_candidate"}`
(**Prefer B; junk A**, offered beside Keep B) keeps B and marks keeper A as junk in
one transaction, logging both with the same duplicate label; use it when B is
the better shot (expression, pose) so A stops reappearing in junk triage. Keep B
alone still leaves A unchanged. Junk keeps the existing grace
period; a duplicate label alone never schedules a purge.
Conflict decisions additionally send `resolve_conflict=true`, so stale or
already-resolved reviews return 409 without writing. Repeating a Keep-both label
on an unresolved junk conflict also returns 409 with instructions to reload and
use Keep B, Prefer B or Leave B as junk; re-labeling does not resolve a junk decision.
`POST /photos/api/duplicate-preview/{evaluation_id}/retry` queues a worker recheck
(exposed for errors), retaining the historical evaluation and feedback.

## Local model and sync integration

Search uses the same normalized 768-dimensional SigLIP space as the worker,
encoding text on CPU. Install the optional ML dependencies and explicitly
provision the worker's model bundle before searching:

- `PHOTOHOST_ROOT/models/siglip.safetensors`
- `PHOTOHOST_ROOT/models/siglip/tokenizer/`

`PHOTOHOST_SIGLIP_CHECKPOINT` optionally overrides the checkpoint path;
`PHOTOHOST_TEXT_THREADS` defaults to 2. Encoding is serialized to keep local
CPU/model usage bounded. Runtime imports are offline and never download model
files. When the model files are installed, the API loads the encoder in a
low-priority background thread 5 s after startup, so the first text search
after a restart does not wait about 10 s for it; neither startup nor readiness
waits for the load. Set
`PHOTOHOST_TEXT_PREWARM=0` to load it on first search instead. Missing dependencies, weights, or tokenizer assets yield a visible
HTTP 503 rather than fallback/fake search results. Default tests inject a
deterministic test encoder and require neither a GPU nor downloads.

`PHOTOHOST_SYNC_URL` defaults to `http://sync:8001`. Device sign-in and the
live folder browser proxy the two internal sync endpoints; the API never
reads or stores tokens. Client-ID changes write `onedrive.client_id`, which sync
reads live unless a nonempty `PHOTOHOST_CLIENT_ID` environment override is set.
The value can only change while no account is signed in (`client_id_locked`).
The Settings page indicates when this server override is active. Full-speed hours use `null`
or a two-integer local-time pair `[start_hour, end_hour]`; overnight windows
are supported, and identical hours mean all day.

Settings validate thresholds, positive limits, and whole-number counters
atomically. Triage confidence cannot exceed automatic-junk confidence.
Source removal is a reversible disable, preserving imported photographs.
The compact category editor in Settings creates and edits names, prompt lists,
enabled state, and optional junk reasons using `/photos/api/labels`. Prompts
are nonempty JSON string arrays over HTTP (one prompt per line in the UI).
Disabling a label preserves its historical scores; the worker's classification
version changes automatically when the shared labels change.

## Media and backups

Canonical media URLs are `/photos/media/thumb/{sha256}/{size}` and
`/photos/media/original/{sha256}`; owner-checked ID aliases remain supported.
Owner-checked face previews are available at `/photos/media/face/{face_id}`.
Paths are derived only from validated hashes/extensions through the shared
store helpers. Media requests first verify photo ownership. Missing previews
return a non-cacheable processing placeholder. Purged/unrecoverable originals
return non-cacheable HTTP 410; purged originals can be queued for restore by a
keep decision. Only existing hash-addressed thumbnails are immutable-cached;
original URLs and unavailable responses are never immutable-cached. Available
originals are `private, no-cache` with a content-hash ETag, so a repeat view
revalidates after the ownership and purge checks and gets a bodiless 304
(skipping any HEIC transcode); a purged original still returns 410. HEIC originals are
decoded to JPEG in memory without modifying the read-only original store.

The lifespan task checks the calendar date every minute and uses SQLite's
consistent backup API outside application transactions to create one snapshot
per local calendar day under `PHOTOHOST_ROOT/backups`. Seven snapshots are
retained, with atomic publication. Retention counts only regular non-symlink
snapshot files. Date-shaped directories
and symlinks are preserved with a warning instead of preventing pruning of older
snapshots; a symlink at today's destination is refused explicitly.
The backup directory must be mounted writable; models, originals, and derived
media can remain read-only. Backup errors are
visible in Status and retried. Snapshots contain the database, not photo files
or sync's secrets: back up those separately. Do not copy a live SQLite database
file without its WAL or use ordinary file copying in place of SQLite backup.
Heartbeat and backup failures are logged explicitly. The last heartbeat
failure is also exposed through Status until a successful heartbeat clears it.

## Request timing logs

The `web` proxy (`deploy/nginx.conf`) writes the `photohost_timing` access log
format: path without query string, status, response bytes as sent (after the
proxy's gzip of JSON, JS, CSS and SVG for clients that accept it), total request time
(`rt=`), upstream time (`urt=`, `-` for proxy-served responses), upstream status,
and only the `limit`, `offset`, and `after` pagination arguments. Pagination
values are logged only when they are the integers (or `count:id` cursor) the API
accepts; any other value is logged as `invalid`. Paths containing characters
outside `A-Za-z0-9/._-` (for example decoded spaces) or longer than 256
characters are logged as `/{other}`. Client addresses, user agents, search
text, sharing links, and other query values are not logged; paths still contain
the numeric IDs and content hashes that the app's routes use. Lines go to the web
container's Docker log, which deploys reload or restart rather than recreate (10 MB × 3
files, roughly a week at current traffic). Deploys and `Stop-PhotoHost.ps1`
first run `deploy/archive-logs.sh`, which appends each compose service
container's new log lines (with Docker timestamps) to one file per UTC day the
lines were logged,
`/srv/photohost/logs/containers/<service>/<created>_<container-id>.<YYYYMMDD>.log.gz`
(root-only directory, 0600 files), so API, sync and worker logs survive the
recreation on every deploy. Every compose service is covered, including
`tailscale` and `tailscale-relay`. Archives are raw, access-restricted container
output, not redacted logs: they can include anything a service printed, such as
request lines with query strings or Tailscale login and device details. Keep
them on the host and report only aggregates. Day files older than 14 days
(`PHOTOHOST_LOG_ARCHIVE_DAYS`) are deleted by the date in their name, so a
long-lived container's oldest lines expire on time; lines already older than
that are not archived. A failed archive warns without blocking the
deploy. The Tailscale relay uses its own
timing log with fixed route templates rather than raw paths, IDs, hashes, or
pagination values. Unknown paths are grouped into `/{other}` or
`/photos/api/{other}`. Face-check queue requests have their own fixed
`/photos/api/face-check/queue` bucket, so remote queue latency is not hidden
among unrelated POSTs. Its request time measures the relay's local response to
the Tailscale proxy, not end-to-end client transfer or render time.
The relay forwards requests to `web` using HTTP/1.1 so its gzip negotiation
survives this hop; nginx's default HTTP/1.0 upstream requests suppress gzip.
The isolated proxy check in `test_relay_transport.py` accepts a loopback-only
`PHOTOHOST_TEST_RELAY_URL` and verifies compressed and identity responses match.

Summarize these logs without printing IPs or query values:

```bash
python -m api.access_metrics [--since ISO] [--until ISO] <docker-json-plain-or-archived-.log.gz>...
```

The JSON output contains per-route-template request counts, statuses, bytes,
`request_s`/`upstream_s` distributions (n, p50, p90, p95, max, sum), and
identical GET repeats within 5 seconds. For relay template logs, exact request
identity is unavailable and `repeat_get_5s` is null, including when a route
is mixed with other log formats. Lines in the older combined format are
counted without timing.

### Client page timing

Server and relay times end when the proxy has the bytes, so they cannot show
what a phone over Tailscale waits for. After each page's data has been painted, the
frontend sends one `GET /photos/api/client-timing` beacon, which the `web`
proxy answers with 204 without reaching the API. The proxy logs only
`m` (`load`: navigation start, including HTML, scripts and API calls; `view`:
an in-app navigation), whole milliseconds `v`, a fixed page name, whether a
filter was applied (`f`), and the access path derived from the Host header
(`ts` for `*.ts.net` through the Tailscale relay, `local` for localhost, otherwise
`lan`). Any other value is logged as `invalid`; the host, address, filters and
query text are not logged. Only pages whose data `navigate()` loads are timed
(not Help improve, face check or duplicate review), as are only successful,
visible, non-refresh loads. The time ends at the first paint with data, before
thumbnails finish downloading. `access_metrics` reports these under
`client_timing.seconds`, keyed `<path> <metric> <page>[ filtered]`, and
does not count them in `requests`. The relay counts them as
`/photos/api/client-timing`.

Face check separately reports `batch` for the first requested batch in that
page visit and `next-batch` for subsequent batches, with
`page=face-check` and `f=0`. A manual timer starts at the request; with **Keep
going** it starts when the last answer succeeds and the next batch is needed,
including the completion-event round trip but excluding preparation time. Each
ends after its first face crop and context image have loaded, the person
choices are available, and a paint has occurred. These are browser-ready
durations, not queue-request times or server-cache cold/warm classifications.
Unnamed-face proposals do not contribute to these samples. At most one beacon is
sent per batch, never per answer. Hidden, abandoned, failed, paused, empty or
broken-image loads do not report a successful readiness sample, so these
samples cannot measure failure/abandonment rates. No face or person IDs,
names or image URLs are sent. The existing private log retention applies.

Duplicate review reports `pair` for its first selected comparison and `next-pair`
for later selections, with `page=duplicate-preview` or `duplicate-conflicts`
and `f=0`. Timing starts at queue loading, pair selection, or submission of an
answer that advances within the loaded queue. It ends after both current
originals have loaded, decision controls are enabled, and a paint has occurred.
Across a queue-page boundary, timing starts at loading that page and excludes
the preceding answer write. Flipping A/B, zooming, and background preloading
do not send additional samples. Empty, failed, hidden, abandoned or stale
selections are excluded; this measures successful readiness, not abandonment
or failure rates. No pair IDs, image URLs, labels or decisions are sent.

Two connection timings cover what the paint timers cannot see.
`ttfb` is sent once per document load: the navigation entry's `responseStart`,
which is the time from navigation start to the HTML's first byte. It includes
the `/photos` redirect, connection setup and any Tailscale tunnel stall. It is
sent even when the page is hidden, but nothing before navigation start is
measured (for example, launching the Home Screen app). `page` is the route in
the URL. When the page becomes visible again after at least 60 seconds
hidden, the frontend sends one `GET /photos/api/health`. Many phones need a
new tunnel handshake after that long, and this request starts it before the
next tap. Its successful, still-visible round trip is reported as `resume`
with the page shown when it became visible. Routes not listed above as timed pages are reported as
`contribute`, `suggestions`, `changelog`, or otherwise `other`. Both use `f=0`.

After draining that same tiny health response, optional Resource Timing
samples report `resume-connect` (`requestStart - startTime`, browser scheduling,
DNS and connection setup) and `resume-headers` (`responseStart - requestStart`,
request/response transit and server wait). Connection reuse can make the first
phase zero; neither phase isolates Tailscale or server execution. The original
`resume` still ends at the fetch header callback, so it can also include
main-thread delivery delay. Missing, cleared, stale or inaccessible entries
omit both phases instead of inventing zero. They use the same fixed page,
path and whole-millisecond fields and private log retention; no URLs or
identifiers are emitted. At most two extra beacons accompany a successful,
still-visible long-background probe; there are no additional health requests.
Use naturally slow resumes with these phases to separate pre-request delays
from first-byte waits, not to claim a measured phone-latency improvement.

## Validation and HTTP contract

From the repository root:

```powershell
python -m pytest api\tests
python -c "import json; from pathlib import Path; from api.app import app; Path('api/openapi.json').write_text(json.dumps(app.openapi(),indent=2)+'\n',encoding='utf-8')"
```

From `api/frontend`, run `npm run check` and `npm run build`. The canonical
generated contract is `app.openapi()`, persisted as `api/openapi.json`. The
schema and Swagger docs are not served, because Swagger UI loads assets from a
third-party CDN. HTTP tests exercise a migrated
temporary database, real file serving, fake sync HTTP transport, cross-owner
denials, rollback, decisions/restore, albums, people, semantic errors, settings,
and consistent bounded backups. The parent integration harness covers CLI/
deployment integration. No production service is installed on Windows.

Slow SQLite work must never run on the event loop, where it would stall
every request, health included (a runaway search hung the API for ~2 h on
2026-11-21). Every route or dependency that uses the database (`DB`/`HealthDB`)
is therefore a plain `def`, so FastAPI runs it in its thread pool;
`test_database_routes_never_run_on_the_event_loop` enforces this. Each request
owns one connection, opened and closed off-loop (`check_same_thread=False`
only because open, use and close happen on different pool threads, strictly in
sequence; the connection is never shared). The heartbeat's `BEGIN IMMEDIATE`
also runs in a thread, because it can wait 5 s on another writer.

Concurrency is bounded: at most `DB_REQUEST_SLOTS` (8) database requests run
at once. Others wait up to `DB_ADMISSION_WAIT_SECONDS` (10 s) for a slot, then
get HTTP 503 with `Retry-After` and a warning log line. Health uses its own
connection outside the slots, so it stays responsive while they are full;
`/ready` deliberately takes a slot, so sustained saturation shows up as not
ready. When
a client disconnects during a read, its query is interrupted and the slot is
freed (logged as 499). Read requests (GET/HEAD/OPTIONS) also stop their SQLite
work after 30 s (`QUERY_BUDGET_SECONDS`, below the proxy's 60 s timeout) with
HTTP 503 and a warning log line; search's text encoding is not counted. Writes
are not interrupted. sqlite-vec may wrap an interrupt during a chunk read as
`SQLITE_ERROR` (`chunks iter error` or a vector-blob open error). Only these
known wrappers, with a recorded client disconnect or an actually triggered
read-budget handler, receive the cancellation response; other errors still
propagate. The original wrapper is logged at INFO.
`api/tests/test_isolation.py` runs a real server with a
runaway query, full slots and disconnects, and checks that health and cheap
requests stay under 1 s. Photo filters on the `UNION` views (`v_photo_person`,
`v_photo_labels`) must stay uncorrelated `p.id IN (SELECT ...)` subqueries:
as correlated `EXISTS`, a category plus a person filter made SQLite rescan both
views for every photo and hung the API (2026-11-21).

The browser suite is `npm run test:browser` in `api/frontend`, after
`npx playwright install chromium`. Set `PLAYWRIGHT_BROWSERS_PATH` to an
app-scoped directory when installing and running. `PHOTOHOST_TEST_PYTHON`
can name an absolute Python executable when it is not on PATH. The suite
starts a transient loopback-only server on port 18080 with a synthetic
test-only library and fake sync, then checks virtualized desktop browsing,
lightbox, album membership, settings, responsive navigation, folder
connection, semantic search, and status. This is not a production launcher.

Face check shows the "No, it's..." person dropdown immediately, alongside the
other answers. Choosing a person enables Save; saving advances to the next face
and clears the selection.

With face feedback enabled, editing a detected face in **Photo details**
confirms the other visible automatic names and Unknowns on that photo. The
picker can still change any face immediately. A visible multi-face detail
response includes a `photo_face_token` binding the displayed list, identities,
crops and automatic/manual state. Only a picker save (with its prior identity)
or an explicit selection split from that photo supplies it. Both the edit and
its companion confirmations commit together. If the photo changed, a valid
single-face edit still saves but no siblings are confirmed; a stale selection
split is refused. Empty/legacy contexts, failed edits, opening a photo, and
adding/removing an undetected-person tag do not confirm any other face.

Face checks and unnamed-face proposals stop after ten unless the reviewer
selects **Keep going**. For one batch ahead, the queue accepts `in_hand` (up
to ten face IDs already assigned or offered to this owner). Those faces are
excluded from this response and its `eligible` count, not marked as reviewed.
Selection runs without a SQLite writer lock until it records assignments or
offers. If a concurrent write invalidates the snapshot, HTTP 412 confirms no
new batch was saved. The page can prepare again on a later face, or load a
fresh batch when needed. It never retries an uncertain write automatically.
Ordinary Face check requests also select in a read-only snapshot. Before saving,
they acquire the writer lock and compare `PRAGMA data_version` on the same
connection; any intervening commit discards the entire plan. Two optimistic
read-only attempts are allowed. If both are invalidated, the final attempt
selects and saves under the writer lock, as before, so ingest does not make
review unavailable. This fallback holds the lock through selection; successful
optimistic attempts hold it only for assignment. The lookahead's HTTP 412
behavior and sampling evidence are unchanged.

## Private face-review priority

An optional `models/face-review-priority.json` under the data root silently orders
eligible automatic Face check matches before fresh study samples. It contains
only `version: 1`, an ISO-8601 `generated_at` with timezone, and `entries` with
`owner_id`, `face_id`, `person_id` and `photo_sha256`. No source labels, names,
explanation or new response field is exposed. Private experiments stay outside
the app; this file is only a review-order hint, never a label or training import.
Install a validated artifact atomically through the coordinating main operator;
the automation must not write it into production.

Hints expire after 30 days and apply only if the owner, face, current automatic
person and photo hash still match. Existing pending assignments remain selected
first. Overrides, verified labels, rejections, skips and all previous answers
remain excluded. Priority assignments record `priority=1` with no sampling arm,
margin or selector; they are not uniform/low-margin evaluation samples. After
they drain, the existing study selector resumes unchanged. Missing/expired files
disable priority; malformed/unreadable files produce a logged 503 without any
assignment. Remove the file to disable priority immediately. Schema 18 adds only
this assignment provenance flag; no identities, labels, models or gallery state
are changed.

## Suggested names for unnamed faces

**Help improve → Identify unnamed faces** (`#face-proposals`) offers at most ten individual faces per batch.
Unlike Face check, these faces do **not** already have the displayed name. Confirmation or a different
choice labels only that face, never its cluster. “Not [name] · leave unnamed” records only a rejection of
that particular name; “No, not anyone named” also records a verified Unknown. Can't tell and Skip retire
the face without changing its label. Each face can leave the queue once, even across manifest replacements.

Main may atomically install `models/face-name-proposals.json` (API-readable, mode 0600) from an
offline study. The private v1 manifest has `generated_at`, a short `model` identifier, and at most
128 distinct owner/face `entries` with `owner_id`, `face_id`, `person_id`, `photo_sha256` and
`person_sha256` (from `api.face_proposals.person_fingerprint`). No weights or names are in the file.
Both feedback settings (`feedback.face_v1`, `feedback.face_check_v1`) must be enabled. Only active,
unnamed, unreviewed faces in unprotected groups qualify. Every answer rechecks the exact offer,
including the photo and proposed person's identity. Remove the file to disable the queue; it also
expires after 30 days. Keep schema 22 and saved human decisions. No model is run on the request path.

## Blind face comparison

**Help improve → Start blind review** (`#blind-faces`) collects an independent identification for
each sampled crop. Both models' predictions, disagreement status, sampling weights and current
library name stay out of the reviewer manifest and review responses. The picker shows the entire
frozen, alphabetic owner roster with no highlighted or preselected name. “Nobody on the list,”
“Not a face,” “Can't tell,” and “Skip” are distinct exits. Cards show the photo's local capture
day (or “Date unknown”), never its import date. This is presentation context, not part of either
model's prediction or the frozen face binding. For a study spanning this change, report the
presentation change; a previously loaded batch may lack dates even after deployment.
“Save name” records the comparison and a verified individual face label in the same transaction.
Nobody on the list, Not a face, Can't tell and Skip record only comparison outcomes: none changes
a library identity, removes a detection, or assigns the whole group. Old tabs promising no library
changes must refresh before saving a name. Cards stop after ten; completed faces
never return. The frozen name list is checked only when there are eligible faces left:
renaming someone after the study is complete does not warn on Help improve or reopen reviews.
A roster change during an active review, face/cluster edit, prior face exposure elsewhere,
expired manifest, or disabled feedback prevents stale answers.

Main installs only the owner-specific `face-blind-review.json` in `models/` (mode 0600, API uid).
Never install the sealed predictions. Missing/expired files disable this queue; removing the file
does not remove answers. A malformed file fails closed without disabling other Help improve tasks.
Contributions is read-only; a queue POST records offers, so do not use it as a production smoke test.

The temporary **Save earlier names** and **Redo unknown answers** workflows are retired.
Their POST endpoints (`earlier-names/apply`, `reopen`, `redo-queue`, `{key}/redo-exposed`,
`{key}/redo-answer` under `/photos/api/blind-faces`) return 410 without writing anything.
`#blind-faces?view=redo` displays a retirement notice, including after reload or Back, and never
mounts the ordinary review or requests a queue. Other explicit, unsupported blind modes also fail
closed. Return to Help improve to deliberately start an ordinary review.
No labels, comparison answers, corrections, application receipts or junk decisions are migrated,
deleted, replayed or backfilled. Historical correction scoring remains available to the offline
evaluator; retirement does not turn corrected names into library labels or close pending corrections.

## Review decisions and non-decisions

Library decisions persist their intended state and feedback in one transaction, without a later
bulk-save step. Review wording determines the scope of consent, not simply the presence of a name
or the word "junk" in an answer:

| Mode and offered answer | Persisted effect |
|---|---|
| Ordinary blind review: Save name | Verified label and override for this face, rejection of a different inherited identity, comparison answer and application receipt together. `save_to_library: true` is sent automatically by the current UI; a named answer without it receives 409 because older clients promised comparison-only behavior. |
| Blind review: Nobody on the list / Not a face / Can't tell / Skip | Comparison outcome only; no identity, detection or photo decision changes. Each exits this queue. |
| Check face matches: Yes / different person / No, not anyone named | Verified per-face identity (or explicit unknown), applicable rejection, response and correction feedback together. A stale prior identity is refused. |
| Check face matches: Can't tell / Skip | Retires the face from this queue without changing the library identity. |
| Suggested names: Yes / different person / No, not anyone named | Verified per-face identity or explicit unknown and proposal feedback together; never assigns the entire group. The bound offer must still be current. |
| Suggested names: Not this person, leave unnamed | Rejects just that suggestion and retires it, without certifying an unknown identity. |
| Suggested names: Can't tell / Skip | Retires the suggestion only; no label, override or rejection. |
| Triage: Keep / Junk, bulk selection, Keep all / Keep suggested or selected and junk rest / Junk all | Photo decisions and junk feedback, atomically for all affected photos. No face labels. |
| Duplicate comparison: Exact / Near duplicate / Keep both (feedback only) | Comparison feedback only, even when a photo is already junk. Does not implicitly keep, junk or overwrite either photo. |
| Duplicate explicit decisions: Keep B / Junk B / Prefer B / Leave B as junk | Linked junk decision log and photo state together; Prefer B keeps B and junks A atomically. Conflict decisions require the current unresolved feedback. |
| Duplicate follow-up: Leave junk decision unchanged | Dismisses the optional follow-up only; the comparison stays saved and neither photo decision changes. |
| Photo category: add / confirm / restore / remove | The saved category review is the authoritative library inclusion decision as well as feedback. |
| Is this person?: Yes / No | Yes labels the group while preserving individual overrides; No saves rejection of that group suggestion only. Undo checks the saved state before restoring it. |

Failed saves keep the item available and roll back their associated state and feedback. Intentional
non-decisions and non-destructive comparisons must not be reinterpreted as permission to label,
delete detections, junk or restore photos. Existing picker, group naming and manual person-tag
actions remain explicit library edits, not comparison answers.
