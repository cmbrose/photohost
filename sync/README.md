# OneDrive sync

Run `python -m sync` for the internal HTTP server on port 8001 and the sync loop,
or `python -m sync --once` for one cycle (nonzero exit on failure or sign-in required).
Run migrations first with `python -m contracts.migrate`. Set `PHOTOHOST_ROOT` to
the shared store and configure `PHOTOHOST_CLIENT_ID`, or set `onedrive.client_id`
through the application Settings page. The environment value overrides Settings;
when it is unset or blank, Settings is used. Changes apply on the next request.
The Settings value is locked (HTTP 409) once sign-in starts.

The first account that signs in is pinned in `secrets/account_id`. A later sign-in
with a different Microsoft account is rejected and removed from the token cache.
To change the account or client ID, delete `secrets/token_cache.json` and restart
sync.

Register a public-client Entra application supporting personal Microsoft
accounts, enable device code flows, and grant delegated **Files.Read.All** and
**offline_access**. MSAL requests its reserved offline-access scope automatically;
no client secret is needed. POST `/internal/auth/device-code` returns only the
public code, verification URL, expiry and message. Poll `auth_state` for progress.
GET `/internal/folders?parent=<item-id>&drive_id=<drive-id>` returns
`{"folders": [{"id": "...", "name": "...", "drive_id": "...", "path": "..."}]}`.
Omit both parameters to browse the signed-in user's drive root. These endpoints
must remain private to the Compose network.

Folders shared with the signed-in account are supported. Shortcuts added with
"Add shortcut to My files" appear while browsing and resolve to the sharer's
drive (`"shared": true`). GET `/internal/folders?shared=true` combines all pages
of Graph's `sharedWithMe` folders and shared shortcuts in the drive root,
deduplicating by owner drive and item ID, not folder name. Entries include
`shared_from` when Microsoft supplies a sharer or owner identity.
Microsoft has deprecated `sharedWithMe` and it may return partial results.
For folders absent from both listings, add a shortcut to My files or use
GET `/internal/shared-folder?url=<sharing-link>` to resolve a
folder sharing link through `/shares/{id}/driveItem`. When browsing
inside a shared folder, pass `parent_path` so child paths stay readable; shared
sources are labelled under `/Shared with me`. Reading shared items requires
**Files.Read.All**; libraries signed in before this permission was requested must
sign in again (the same pinned account is accepted).

All Microsoft Graph requests are GETs. Signed download redirects never receive
the Graph bearer token. MSAL cache rotation is atomic under `secrets/` with
owner-only permissions on POSIX. Download concurrency and aggregate Mbps are
reloaded from settings each cycle. Downloads are streamed to `originals/.staging`,
hashed locally, and installed before database insertion. Remote sizes and hashes
are deliberately not used to verify Live Photos.
`limits.full_speed_hours` lifts the bandwidth cap during a local hourly window:
`"22-06"`, `[22, 6]`, or `{"start": 22, "end": 6}`. Overnight windows are supported;
the start is inclusive and the end exclusive. Download concurrency remains bounded.
Equal start and end hours mean all day.

Sync refuses to run (heartbeat `error`, nothing purged) unless
`originals/.photohost-originals` exists when `PHOTOHOST_REQUIRE_ORIGINALS_MARKER=1`,
and checks it at the start of every cycle. The `recover` pass also refuses when
more than 100 present originals and more than 5% of them are missing, which
indicates a detached or wrong store rather than deletions; set
`PHOTOHOST_ALLOW_MASS_PURGE=1` for one deliberate run to override it.

Each successful delta page advances a durable next-link or delta-link checkpoint;
failed pages replay safely. Overlapping sources dedupe item IDs, and equal
downloaded bytes dedupe photo hashes. Cloud deletion only marks a tombstone.
Purge commits the local state before unlinking; startup completes interrupted
unlinks and discards interrupted staging downloads. Restore checks all available
remote copies and requires an exact SHA-256 match. Transient failures remain
retryable; missing or changed content becomes `unrecoverable`.
Transient restore failures leave originals `purged`, set the heartbeat to `error`
with a `failed_restores` count, and make `--once` exit nonzero. Subsequent successful
cycles clear the failure count. Logs identify the photo and failure category,
never a signed download URL or token; HTTP client request tracing is disabled
in the CLI to keep capability URLs out of informational logs.

Offline verification:

```powershell
python -m pytest sync\tests --basetemp=sync\.test-work
```

Tests use HTTPX mock transports and fake MSAL; no Microsoft credentials or network
access are required. The sync process must be a singleton for a given store.
