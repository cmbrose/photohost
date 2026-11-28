# Personal Photo Hosting Site: Project Plan

Original design reference. See `README.md` for current deployment instructions.

## Goal and scope

A self-hosted photo library on a home Windows 11 PC. It pulls photos from a personal OneDrive, classifies them with local models, and serves a browsing site to the home network only.

### Goals

- Ingest photos automatically from selected OneDrive folders, with a one-time backfill when a folder is added.
- Classify every photo locally: people, location, time taken, content categories, and junk.
- Score junk by confidence. Purge high-confidence junk automatically and send the rest to a triage page.
- Provide a web UI for timeline browsing, browsing by person, place and category, text search, and albums.
- Index everything in SQLite. Every photo maps to both its OneDrive source item and its local file.

### Constraints

- Host is Windows 11 with an NVIDIA GPU. The app runs inside WSL2.
- The app must coexist with other applications: cap its own CPU, memory, GPU, disk and network use, and spread heavy work over time.
- The app keeps all of its files in its own dedicated location. It must not clutter the root of a WSL environment that other applications use.
- The site is reachable from the local network only. No public endpoints.
- All inference runs locally. No cloud ML services.
- OneDrive is read-only to the app. The app never writes to or deletes from OneDrive.
- Deletions in OneDrive do not remove photos locally.
- The OneDrive sign-in must renew itself without manual steps.
- Provision local disk capacity for originals, derived files, models and backups before ingestion.
- Single user for now. The schema must allow multiple users later without a migration.

### Non-goals for v1

- Video files.
- The motion clip of Live Photos (stills are imported).
- Writing junk decisions or deletions back to OneDrive.
- Login, remote access, or a mobile app.

## Decisions

These are settled. Each row gives the choice and the reason, so the alternatives do not need to be revisited.

| Decision | Choice | Reason |
| --- | --- | --- |
| Build or adopt | Custom build, using Immich as a design reference | Immich needs Postgres and has no junk triage or OneDrive ingestion |
| OneDrive access | Microsoft Graph API through an Entra app registration | The Windows sync-client folder cannot list unsynced folders, has no file-change events in WSL, stops when no user is logged in, and propagates local deletes to the cloud |
| Change detection | Delta polling every 10 minutes | Graph webhooks need a public HTTPS endpoint, which conflicts with LAN-only |
| Sources | Multiple OneDrive folders, added in the app, behind a pluggable source interface | New folders must be addable without config changes; a local-directory source can follow later |
| File layout | Content-addressed by SHA-256 | Exact duplicates collapse at ingest; the database is the index, so directory structure does not matter |
| Database | SQLite in WAL mode, with the sqlite-vec extension for embeddings | Single file, fast enough at this scale, required by the brief |
| Language | Python for sync, pipeline and API | The ML libraries are Python; one language keeps the project small |
| Live Photos | Import the still image only | Graph returns only the still; the motion clip needs an undocumented endpoint |
| Junk | Local flag with a confidence score and two tiers | Auto-purge is safe because OneDrive keeps the original |
| Multi-user | `owner_id` on every owned row, one seeded user, no login | Adding auth later is additive |
| Isolation | A dedicated WSL distro for this app, with its own virtual disk and its own Docker Engine | The PC's other WSL applications keep their own root filesystem; removing the app is one command |
| Load | Hard container caps plus an in-app governor that throttles and yields | The PC is shared; a backfill must not starve other work |
| Sign-in | Public client with a self-renewing refresh token; no secret or certificate | App-only credentials do not work for personal OneDrive, and a secret would not extend the token's life |
| People | Unsupervised face clustering; name a person after the fact | No reference photos or enrollment should be needed to recognise a person |
| Coordination | One writer per table, column and directory; services react to state; no shared job queue | Lets three services be built and verified independently, and removes write conflicts |

## Architecture

Three long-running processes share one SQLite database and one content store. They run as Docker Compose services inside a WSL2 distro dedicated to this app.

| Service | Responsibility |
| --- | --- |
| `sync` | Polls each OneDrive source, records changed items and downloads new files. Owns sign-in, OneDrive facts and the original files, including purge and restore |
| `worker` | Owns the GPU and everything computed from a photo. Finds photos that lack a stage result and runs the stages |
| `api` | FastAPI app. Serves the JSON API, thumbnails, originals, and the built front end. Owns everything the user decides or configures |

### Storage layout

All data lives on an ext4 volume, not under `/mnt/c`, which is slow and has no reliable file watching. The one exception is `originals/`, which may be mounted from a folder on a separate Windows volume (drvfs) at the same path, pinned by volume GUID and a marker file (see the README, "Originals on a separate drive"). The database, thumbnails and models never leave ext4.

```
/srv/photohost/originals/ab/cd/<sha256>.<ext>
/srv/photohost/derived/thumbs/ab/cd/<sha256>_<size>.webp
/srv/photohost/db/photos.sqlite
/srv/photohost/models/
/srv/photohost/secrets/token_cache.json
/srv/photohost/app/        (repository checkout and Compose file)
```

The local path is derived from the hash and extension. It is not stored in the database.

### Runtime on Windows

- **Isolation:** the app gets its own WSL distro, named `photohost`, created with `wsl --import` into a dedicated Windows folder such as `D:\photohost\wsl`. The distro has its own root filesystem and its own virtual disk file in that folder. Docker Engine is installed inside this distro and is not shared with other distros. Inside the distro, every app file lives under `/srv/photohost`. `wsl --unregister photohost` removes the app completely.
- **What stays shared:** all WSL distros run in one virtual machine. They share its kernel, memory, CPU, GPU and network. The global `.wslconfig` limits apply to every distro, so the app does not change them. The app limits itself instead, as described under Load limits.
- **Networking:** the app does not change the WSL networking mode, because that setting is also global. In the default NAT mode, a Windows `netsh` port proxy forwards one dedicated LAN port to the app's port in WSL. A Windows Firewall inbound rule opens that port on the private network profile only. If the PC already uses mirrored networking, only the firewall rule is needed.
- **Startup:** a Windows scheduled task at boot starts the `photohost` distro and runs `docker compose up`. WSL does not start on its own.
- **GPU:** the NVIDIA Windows driver plus the NVIDIA Container Toolkit inside the distro. Only the `worker` service gets the GPU.
- **Disk:** the distro's virtual disk holds the whole library. Resize it above its default cap with `wsl --manage photohost --resize`.

### Technologies

| Area | Choice |
| --- | --- |
| API | FastAPI, uvicorn |
| Database | SQLite (WAL), sqlite-vec, numbered plain-SQL migrations |
| Graph client | httpx, MSAL for Python |
| Metadata | exiftool |
| Image decode and thumbnails | libvips with libheif (HEIC support) |
| Image embeddings | SigLIP via open\_clip |
| Faces | YuNet detection (MIT) and ArcFace ResNet100 embeddings (Apache 2.0), 512 dimensions |
| Face clustering | HDBSCAN for the first pass, nearest-person assignment afterwards |
| Reverse geocoding | Offline GeoNames data |
| Front end | Svelte single-page app, static build, virtualized grid |
| Tests | pytest with a mocked Graph API |

## OneDrive sync

The app reads OneDrive through Microsoft Graph with delegated, read-only permissions. One code path handles both backfill and ongoing sync.

### Entra app registration

This is a one-time manual step in the Microsoft Entra admin center.

1. Create a new app registration. Set supported account types to include personal Microsoft accounts.
2. Under Authentication, enable public client flows.
3. Under API permissions, add the delegated Microsoft Graph permissions `Files.Read.All` and `offline_access` (`.All` is needed for folders shared with you).
4. Copy the application (client) ID into the app config. There is no client secret.

### Authentication

- The Settings page starts a device-code flow and shows the code and URL to open. This is done once.
- Renewal is automatic. Before each sync, MSAL silently exchanges the stored refresh token for a new access token. Each exchange also returns a new refresh token, so polling every 10 minutes keeps the sign-in alive indefinitely.
- The token cache is `/srv/photohost/secrets/token_cache.json`, outside the database, written atomically and readable only by the app.
- No client secret or certificate is used. App-only access is not available for a personal OneDrive, because personal accounts have no tenant to grant it. A secret would not extend the refresh token's life either.
- A manual sign-in is needed again only if the app is offline for about 90 days, the Microsoft account password changes, or the app's consent is revoked. The Status page then shows a re-authenticate prompt and sync pauses. No data is lost, and sync resumes from the stored delta tokens.

### Sources

- The Sources page browses the OneDrive folder tree live. The `api` gets the listing from `sync` through the internal interface.
- Adding a folder inserts a `sources` row. `sync` starts the backfill on its next cycle.
- Removing a source disables it and stops polling. Photos already imported stay.
- If a parent and a child folder are both sources, items dedupe by OneDrive item ID.

### Sync loop

1. Every 10 minutes, run a folder-scoped delta query for each enabled source, starting from its stored delta token.
2. A source with no token gets a full enumeration. That is the backfill. When it completes, the phase becomes `live`.
3. For each returned item, upsert a `source_items` row keyed by OneDrive item ID.
4. Skip non-image files and record the skip reason, so video can be backfilled later.
5. If the item is new or its content tag changed, download it to a temp file, compute SHA-256, and move it into the content store.
6. If the hash already exists, link the source item to the existing photo. Otherwise insert the `photos` row. The worker finds it on its own.
7. Purge the originals listed in `v_purge_due` and download again those listed in `v_restore_due`.

### Rules

- A deletion in OneDrive sets `remote_deleted` on the source item. The photo stays.
- A purged photo is not downloaded again unless its content changes in OneDrive.
- Honor `Retry-After` on throttled responses. Download concurrency and bandwidth follow the Load limits section.
- Accepted types for v1: JPEG, HEIC/HEIF, PNG, WebP.

### Live Photos

- Graph returns only the still image for a Live Photo uploaded from iOS.
- OneDrive's reported size and hash for these files include the motion clip, so they do not match the downloaded bytes. Never validate a download against them.
- Set `is_live` when a HEIC download is smaller than the reported size. This marks items for a later motion-clip backfill.

### Source interface

Sources implement three operations: `list_folders(parent)`, `changes_since(source, token)`, and `fetch(item)`. Graph is the first implementation. A local-directory source is a planned second one.

## Processing pipeline

Each photo passes through idempotent, versioned stages. The worker finds its own work by comparing photos against recorded stage results; there is no shared job queue. The exact protocol is in the Shared contract section.

| Stage | Output | Runs on |
| --- | --- | --- |
| `metadata` | Time taken, GPS, camera make and model, dimensions, orientation | CPU |
| `thumbs` | 256 px and 1600 px WebP thumbnails | CPU |
| `phash` | 64-bit perceptual hash | CPU |
| `embed` | SigLIP image embedding stored in sqlite-vec | GPU |
| `faces` | Face boxes and one embedding per face | GPU |
| `geocode` | Country, region and city from GPS | CPU |
| `classify` | Category labels and junk score | CPU, from cached embeddings |
| `group` | Near-duplicate groups and face-to-person assignment | CPU |

A failed stage retries up to 3 times with backoff and records the last error.

### Classification

- **Time taken:** EXIF original date with offset first, then OneDrive's photo metadata, then a date parsed from the file name. `taken_at_source` records which was used.
- **Location:** from EXIF GPS only. Photos without GPS have no place. Location is not inferred from image content.
- **People:** faces are grouped by similarity alone. No reference photos or enrollment are needed. Each cluster becomes a person row with no name, and all of that person's photos are browsable before naming. Naming a cluster later labels every photo in it. Clusters can be merged and split. New faces attach to the nearest named person above a similarity threshold; the rest wait for periodic re-clustering.
- **Categories:** zero-shot matching of the image embedding against text prompts. Labels and prompts live in a `labels` table and are editable. Editing them re-runs only `classify`. Scores are a softmax over all enabled labels plus generic background captions ("a photo", …), because raw SigLIP sigmoid scores are too small for a fixed cutoff. A photo is in a category at score ≥ 0.2; a photo that fits no label stays uncategorized.
- **Search:** a text query is embedded with the same model and matched against image embeddings.

Starting labels: portrait, group, kids, pets, landscape, travel, events, sports, home and garden, vehicles, food, documents and receipts, screenshots, memes. Each has several prompts (e.g. pets: "a photo of a dog", "a photo of a cat", "a photo of a pet").

## Load limits

The app assumes it shares the PC with interactive use and other services. It enforces hard caps on itself and yields when the machine is busy.

| Setting | Default | Effect |
| --- | --- | --- |
| `limits.worker_cpu_cores` | 2 | Compose CPU cap on the `worker` service |
| `limits.worker_memory_gb` | 6 | Compose memory cap on the `worker` service |
| `limits.download_concurrency` | 2 | Parallel OneDrive downloads |
| `limits.download_mbps` | 20 | Bandwidth cap for downloads |
| `limits.gpu_vram_gb` | 4 | Models and batch sizes are chosen to fit; one model is loaded at a time |
| `limits.gpu_duty_cycle` | 50% | The worker sleeps between GPU batches to stay under this share |
| `limits.yield_gpu_util` | 30% | GPU stages pause while other processes use more than this |
| `limits.yield_cpu_load` | 70% | CPU stages pause while host load is above this |
| `limits.full_speed_hours` | none | Optional daily window with throttles lifted |

The defaults are placeholders until the PC's core count, memory and VRAM are known.

- **Priority:** all three services run at low CPU and disk priority, so other processes win contention.
- **Polling:** the 10-minute poll is one small request per source. New photos go through the same throttled queue.
- **Backfill:** a backfill only fills the queue. The worker drains it at the capped rate, so a large backfill takes days by design.
- **Order:** newest photos first. The cheap `metadata` and `thumbs` stages run for the whole queue before the GPU stages, so the library is browsable early.
- **Yielding:** other load is sampled in the gaps between the worker's own batches. While paused, the worker rechecks every minute.
- **Visibility:** the Status page shows the current throttle state, queue depth and processing rate.

## Junk handling

Every photo gets a junk score from 0 to 1 and a reason. Two configurable thresholds split photos into an auto tier, a triage tier, and not junk.

| Reason | Signal | Tier in v1 |
| --- | --- | --- |
| Exact duplicate | Same SHA-256 from a different OneDrive item | Collapsed at ingest; never a second photo |
| Screenshot | No camera make or model, screen-sized dimensions, and a high screenshot label score | Auto when all three agree, otherwise triage |
| Near-duplicate | Small perceptual-hash distance, high embedding similarity, taken close in time | Triage, as a group |
| Food, documents, memes | Zero-shot label score | Triage |
| Blurry or dark | Low sharpness or exposure measure | Triage |

Starting thresholds: `junk.auto_threshold = 0.95` and `junk.triage_threshold = 0.5`.

### Auto tier

- The photo is hidden from all views immediately, with status `junk_auto`.
- After a 30-day grace period, the sync service deletes the local original. The row stays as a tombstone with `purged_at` set, and the 256 px thumbnail is kept.
- Restore is a keep decision. Within the grace period it only changes visibility. Restore after purge downloads the file again from OneDrive by item ID.
- OneDrive is never touched.

### Triage page

- Items are grouped by reason.
- A near-duplicate group shows its photos side by side with a suggested keeper: sharpest first, then highest resolution, then earliest.
- Group actions: keep the selected photos and junk the rest, keep all, or junk all.
- Single items take one-key keep or junk decisions, plus bulk select.
- Photos junked by hand follow the same 30-day purge path. Photos kept by hand are marked so they are not flagged again.

### Learning from decisions

Every triage decision is logged with the photo's score and reason. The log is used to tune the thresholds, and later to train a small junk classifier on the stored embeddings.

## Shared contract

The three services share one database and one content store, and coordinate only through them. Every piece of state has exactly one writing service: per table in most cases, and per column in the two tables that all services contribute to. The schema has 21 tables.

### Ownership rules

1. **Single writer.** Each piece of state is written by exactly one service. Ownership is per table where a table has one natural owner, and per column in `photos` and `sources`. Every service may read everything except secrets.
2. **Facts, derivations and decisions are separate.** `sync` writes what OneDrive and the disk say. `worker` writes what was computed from a photo. `api` writes what the user decided.
3. **Combined state is computed, never written.** A photo's visibility is a generated column. The person a face belongs to is a view. No service writes either.
4. **No commands between services.** No service hands another service work. Each one compares the state it reads with the state it owns and acts on the difference. There is no shared job queue.
5. **One exception.** Sign-in and folder browsing need a live answer from OneDrive. The `api` calls a small internal HTTP interface on `sync` for those two. It carries no persistent state.
6. **A table is split only when behaviour needs it.** SQLite locks the whole database on every write, so separate tables add no concurrency. A separate table is justified by a different row count or lifetime, not by ownership.

### Conflicts this design removes

| Shared state | Conflict without rules | Resolution |
| --- | --- | --- |
| Photo status | All three services would write one status column: auto-junk, triage, purge, restore | `sync` owns `original_state`, `worker` owns `junk_tier`, `api` owns `decision`; `visibility` is generated from them |
| Pending work | Sync and the API would enqueue jobs, the worker would update them | The worker derives its own work from state |
| A source row | The API writes the folder, sync writes the token and phase | One row, with separately owned columns |
| Person of a face | The worker assigns it, the user corrects it | Worker-owned clusters; api-owned mapping and overrides in their own tables, so corrections survive re-clustering |
| Purge and restore of files | One service deletes, another downloads again | `sync` owns the full life of original files |

### Ownership matrix

Tables owned whole by one service:

| Writer | Tables | Meaning |
| --- | --- | --- |
| `sync` | `auth_state`, `source_items` | Sign-in state and what OneDrive holds |
| `worker` | `photo_labels`, `dup_group_members`, `faces`, `face_clusters`, `vec_photos`, `vec_faces`, `stage_runs` | Multi-row results computed from image content |
| `api` | `users`, `junk_decision_log`, `labels`, `people`, `cluster_person`, `face_overrides`, `photo_people`, `albums`, `album_photos`, `settings` | Everything the user chose or configured |
| Each service, its own row | `service_status` | Heartbeat and throttle state |
| `migrate` (one-shot) | `schema_migrations`, all DDL | Schema changes |

Tables owned by column:

| Table | Service | Inserts rows | Columns it may update |
| --- | --- | --- | --- |
| `photos` | `sync` | Yes | `original_state`, `purged_at` |
| `photos` | `worker` | No | `width`, `height`, `orientation`, `taken_at_local`, `taken_at_utc`, `taken_at_source`, `lat`, `lon`, `country`, `region`, `city`, `camera_make`, `camera_model`, `phash`, `sharpness`, `junk_score`, `junk_reason`, `junk_tier`, `junk_tiered_at` |
| `photos` | `api` | No | `decision`, `decided_at` |
| `sources` | `api` | Yes | `enabled`, `path` |
| `sources` | `sync` | No | `phase`, `delta_token`, `items_seen`, `last_synced_at`, `consecutive_failures`, `last_error` |

- The identity columns of `photos` (`id`, `owner_id`, `sha256`, `ext`, `bytes`, `ingested_at`) are set on insert and never updated.
- An insert sets only the inserting service's columns. All other columns start as NULL, which means "not computed yet" or "no decision".
- No service deletes rows from `photos` or `sources`.

### Derived views

| Name | Kind | Computed from | Result |
| --- | --- | --- | --- |
| `photos.visibility` | Generated column, indexed | `decision`, `junk_tier` | `active`, `junk_auto` or `junk_user` |
| `photos.junk_since` | Generated column | `decision`, `decided_at`, `junk_tier`, `junk_tiered_at` | When the photo became junk; starts the grace period |
| `photos.sort_at` | Generated column, indexed | `taken_at_local`, `ingested_at` | Timeline order; uses ingest time until the metadata stage has run |
| `v_purge_due` | View | `photos`, `settings` | Junk photos past the grace period whose original is still present |
| `v_restore_due` | View | `photos` | Active photos whose original was purged |
| `v_face_person` | View | `faces`, `face_overrides`, `cluster_person` | The person for each face |
| `v_photo_person` | View | `v_face_person`, `photo_people` | Unified person-per-photo relation, including manual tags where no face was identified |
| `v_people` | View | `people`, `v_photo_person`, `face_clusters`, `cluster_person` | Named people with photo counts plus one unnamed group per unmapped cluster |

The timeline is a single-table query on an index over owner, visibility and sort time. The triage queue is the photos with `junk_tier = 'triage'` and no decision.

Visibility precedence: a `keep` decision gives `active`; a `junk` decision gives `junk_user`; with no decision, the `auto` tier gives `junk_auto`; anything else is `active`.

Person precedence: a face override wins; otherwise the mapping of the face's cluster; otherwise the face belongs to the unnamed group identified by its cluster.

### How each flow works without commands

| Flow | State change | Reaction |
| --- | --- | --- |
| Add a folder | `api` inserts a `sources` row | `sync` sees an enabled source whose `phase` is NULL and starts a backfill |
| Remove a folder | `api` sets `sources.enabled = 0` | `sync` stops polling it and sets its `phase` to `stopped` |
| New photo | `sync` inserts a `photos` row | `worker` finds a photo with no stage results and processes it |
| Edit labels or thresholds | `api` updates `labels` or `settings` | The `classify` stage version includes a hash of both, so `worker` sees stale results and re-runs only `classify` |
| Mark junk or keep | `api` sets `photos.decision` | `visibility` changes at once; `sync` purges when `v_purge_due` lists the photo |
| Restore a purged photo | `api` sets the decision to `keep` | `sync` sees it in `v_restore_due`, downloads it again and verifies the hash |
| Name, merge or split people | `api` writes `people`, `cluster_person`, `face_overrides` | Views change at once; `worker` is not involved |
| Sign in, browse folders | `api` calls the internal `sync` interface | `sync` answers live and records sign-in state in `auth_state` |

### Schema

This DDL is the contract. Conventions: integer primary keys; timestamps are UTC text in the form `YYYY-MM-DDTHH:MM:SSZ`; booleans are integers 0 or 1; enumerations are text with a `CHECK`; hashes are lowercase hex.

```sql
-- ============ owned by column (see the column ownership table) ============
CREATE TABLE photos (                 -- one row per unique image per owner
  -- sync: inserts the row; identity columns never change
  id INTEGER PRIMARY KEY,
  owner_id INTEGER NOT NULL REFERENCES users(id),
  sha256 TEXT NOT NULL,               -- of the downloaded bytes
  ext TEXT NOT NULL CHECK (ext IN ('jpg','heic','png','webp')),
  bytes INTEGER NOT NULL,
  ingested_at TEXT NOT NULL,
  original_state TEXT NOT NULL DEFAULT 'present'
    CHECK (original_state IN ('present','purged','unrecoverable')),
  purged_at TEXT,
  -- worker: NULL until the stage has run
  width INTEGER, height INTEGER, orientation INTEGER,
  taken_at_local TEXT,                -- wall-clock time
  taken_at_utc TEXT,                  -- NULL when the offset is unknown
  taken_at_source TEXT CHECK (taken_at_source IN ('exif','onedrive','filename')),
  lat REAL, lon REAL,
  country TEXT, region TEXT, city TEXT,
  camera_make TEXT, camera_model TEXT,
  phash INTEGER,                      -- 64-bit perceptual hash
  sharpness REAL,
  junk_score REAL,                    -- 0..1
  junk_reason TEXT,
  junk_tier TEXT CHECK (junk_tier IN ('none','triage','auto')),
  junk_tiered_at TEXT,                -- changes only when junk_tier changes
  -- api: NULL = no decision
  decision TEXT CHECK (decision IN ('keep','junk')),
  decided_at TEXT,
  -- generated: written by nobody
  visibility TEXT GENERATED ALWAYS AS (
    CASE WHEN decision = 'keep' THEN 'active'
         WHEN decision = 'junk' THEN 'junk_user'
         WHEN junk_tier = 'auto' THEN 'junk_auto'
         ELSE 'active' END) VIRTUAL,
  junk_since TEXT GENERATED ALWAYS AS (
    CASE WHEN decision = 'junk' THEN decided_at
         WHEN decision IS NULL AND junk_tier = 'auto' THEN junk_tiered_at END) VIRTUAL,
  sort_at TEXT GENERATED ALWAYS AS (COALESCE(taken_at_local, ingested_at)) VIRTUAL,
  UNIQUE (owner_id, sha256)
) STRICT;

CREATE TABLE sources (
  -- api: inserts the row
  id INTEGER PRIMARY KEY,
  owner_id INTEGER NOT NULL REFERENCES users(id),
  kind TEXT NOT NULL CHECK (kind IN ('onedrive')),
  drive_id TEXT NOT NULL,
  folder_item_id TEXT NOT NULL,
  path TEXT NOT NULL,                 -- display path
  enabled INTEGER NOT NULL DEFAULT 1,
  added_at TEXT NOT NULL,
  -- sync: NULL phase = not started
  phase TEXT CHECK (phase IN ('backfilling','live','stopped')),
  delta_token TEXT,
  items_seen INTEGER NOT NULL DEFAULT 0,
  last_synced_at TEXT,
  consecutive_failures INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  UNIQUE (owner_id, drive_id, folder_item_id)
) STRICT;

-- ===================== written by api =====================
CREATE TABLE users (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  created_at TEXT NOT NULL
) STRICT;

CREATE TABLE junk_decision_log (      -- append-only history, for threshold tuning
  id INTEGER PRIMARY KEY,
  photo_id INTEGER NOT NULL REFERENCES photos(id),
  decision TEXT NOT NULL CHECK (decision IN ('keep','junk','cleared')),
  score REAL, reason TEXT, tier TEXT, -- copied from photos at decision time
  decided_at TEXT NOT NULL
) STRICT;

CREATE TABLE labels (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  prompts TEXT NOT NULL,              -- JSON array of strings
  junk_reason TEXT,                   -- non-NULL: feeds the junk score under this reason
  enabled INTEGER NOT NULL DEFAULT 1
) STRICT;

CREATE TABLE people (                 -- created on the first user action on a group
  id INTEGER PRIMARY KEY,
  owner_id INTEGER NOT NULL REFERENCES users(id),
  name TEXT,                          -- NULL = not named yet
  cover_face_id INTEGER REFERENCES faces(id),
  hidden INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
) STRICT;

CREATE TABLE cluster_person (         -- merge = several clusters, one person
  cluster_id INTEGER PRIMARY KEY REFERENCES face_clusters(id),
  person_id INTEGER NOT NULL REFERENCES people(id)
) STRICT;

CREATE TABLE face_overrides (         -- split, or correction of single faces
  face_id INTEGER PRIMARY KEY REFERENCES faces(id),
  person_id INTEGER REFERENCES people(id)   -- NULL = exclude this face
) STRICT;

CREATE TABLE albums (
  id INTEGER PRIMARY KEY,
  owner_id INTEGER NOT NULL REFERENCES users(id),
  name TEXT NOT NULL,
  cover_photo_id INTEGER REFERENCES photos(id),
  created_at TEXT NOT NULL
) STRICT;

CREATE TABLE album_photos (
  album_id INTEGER NOT NULL REFERENCES albums(id),
  photo_id INTEGER NOT NULL REFERENCES photos(id),
  position INTEGER NOT NULL,
  PRIMARY KEY (album_id, photo_id)
) STRICT;

CREATE TABLE settings (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,                -- JSON
  updated_at TEXT NOT NULL
) STRICT;

-- ===================== written by sync =====================
CREATE TABLE auth_state (
  owner_id INTEGER PRIMARY KEY REFERENCES users(id),
  state TEXT NOT NULL CHECK (state IN ('signed_out','pending','signed_in','needs_reauth')),
  account_label TEXT,
  last_refresh_at TEXT,
  last_error TEXT
) STRICT;

CREATE TABLE source_items (
  id INTEGER PRIMARY KEY,
  source_id INTEGER NOT NULL REFERENCES sources(id),  -- first source that saw it
  drive_item_id TEXT NOT NULL UNIQUE,
  path TEXT NOT NULL,
  name TEXT NOT NULL,
  etag TEXT, ctag TEXT,
  reported_size INTEGER,
  remote_created_at TEXT,
  remote_modified_at TEXT,
  remote_taken_at TEXT,               -- OneDrive photo metadata, if present
  is_live INTEGER,                    -- NULL = unknown
  remote_deleted INTEGER NOT NULL DEFAULT 0,
  skipped_reason TEXT,                -- 'video', 'unsupported_type', ...
  photo_id INTEGER REFERENCES photos(id),
  first_seen_at TEXT NOT NULL
) STRICT;

-- ===================== written by worker =====================
CREATE TABLE photo_labels (
  photo_id INTEGER NOT NULL REFERENCES photos(id),
  label_id INTEGER NOT NULL REFERENCES labels(id),
  score REAL NOT NULL,
  PRIMARY KEY (photo_id, label_id)
) STRICT;

CREATE TABLE dup_group_members (      -- a group is just a shared group_id
  photo_id INTEGER PRIMARY KEY REFERENCES photos(id),
  group_id INTEGER NOT NULL,
  suggested_keeper INTEGER NOT NULL DEFAULT 0
) STRICT;

CREATE TABLE face_clusters (
  id INTEGER PRIMARY KEY,
  model_version TEXT NOT NULL,
  created_at TEXT NOT NULL
) STRICT;

CREATE TABLE faces (
  id INTEGER PRIMARY KEY,
  photo_id INTEGER NOT NULL REFERENCES photos(id),
  x REAL NOT NULL, y REAL NOT NULL, w REAL NOT NULL, h REAL NOT NULL,  -- 0..1 of image
  det_score REAL NOT NULL,
  cluster_id INTEGER REFERENCES face_clusters(id),   -- NULL = not clustered yet
  model_version TEXT NOT NULL
) STRICT;

-- sqlite-vec tables; exact syntax follows the pinned sqlite-vec version.
-- Vectors are float32, L2-normalised, compared by cosine distance.
CREATE VIRTUAL TABLE vec_photos USING vec0(
  photo_id INTEGER PRIMARY KEY, embedding FLOAT[768] distance_metric=cosine);
CREATE VIRTUAL TABLE vec_faces USING vec0(
  face_id INTEGER PRIMARY KEY, embedding FLOAT[512] distance_metric=cosine);

CREATE TABLE stage_runs (             -- one row per photo and stage; re-runs overwrite
  photo_id INTEGER NOT NULL REFERENCES photos(id),
  stage TEXT NOT NULL CHECK (stage IN
    ('metadata','thumbs','phash','embed','faces','geocode','classify','group')),
  version TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('running','done','failed','skipped')),
  attempts INTEGER NOT NULL DEFAULT 0,
  error TEXT,
  run_after TEXT,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (photo_id, stage)
) STRICT;

-- ===================== row-partitioned =====================
CREATE TABLE service_status (         -- each service writes only its own row
  service TEXT PRIMARY KEY CHECK (service IN ('sync','worker','api')),
  heartbeat_at TEXT NOT NULL,
  state TEXT NOT NULL,                -- 'running','throttled','paused','error'
  detail TEXT                         -- JSON
) STRICT;

-- ===================== views and indexes =====================
CREATE VIEW v_purge_due AS
SELECT id AS photo_id FROM photos
WHERE visibility <> 'active' AND original_state = 'present'
  AND junk_since <= strftime('%Y-%m-%dT%H:%M:%SZ', 'now',
      '-' || (SELECT CAST(value AS INTEGER) FROM settings
              WHERE key = 'junk.grace_days') || ' days');

CREATE VIEW v_restore_due AS
SELECT id AS photo_id FROM photos
WHERE visibility = 'active' AND original_state = 'purged';

CREATE INDEX ix_photos_timeline ON photos(owner_id, visibility, sort_at);
CREATE INDEX ix_photos_place ON photos(country, region, city);
CREATE INDEX ix_photos_triage ON photos(junk_tier) WHERE decision IS NULL;
CREATE INDEX ix_photos_original ON photos(original_state);
CREATE INDEX ix_dup_group ON dup_group_members(group_id);
CREATE INDEX ix_faces_photo ON faces(photo_id);
CREATE INDEX ix_faces_cluster ON faces(cluster_id);
CREATE INDEX ix_items_photo ON source_items(photo_id);
CREATE INDEX ix_stage_status ON stage_runs(stage, version, status);
```

`v_face_person` maps detected faces to people; `v_photo_person` adds explicit photo-level person tags; `v_people` derives named-person counts from that unified relation. Model versions and vector sizes are constants in the `contracts/` package, not rows in the database. The image vector size of 768 is a placeholder until the model is chosen.

### State machines

Each stored state has one owner. Visibility has no owner because it is a view.

| State | Owner | Transitions |
| --- | --- | --- |
| `photos.original_state` | `sync` | Created as `present`. `present` to `purged` when the photo is in `v_purge_due`. `purged` to `present` when it is in `v_restore_due` and the new download matches the stored hash. `purged` to `unrecoverable` when the OneDrive item is gone or its content differs. |
| `sources.phase` | `sync` | NULL to `backfilling` when an enabled source appears. `backfilling` to `live` when the first full enumeration completes. Any phase to `stopped` when the source is disabled. `stopped` back to `live` when re-enabled, or to `backfilling` if the stored delta token is rejected. Failures do not change the phase; they increment `consecutive_failures`. |
| `auth_state.state` | `sync` | `signed_out` to `pending` when a device code is issued. `pending` to `signed_in` on completion. `signed_in` to `needs_reauth` when a refresh fails. `needs_reauth` to `pending` on a new device code. |
| `stage_runs.status` | `worker` | No row, or a row at an old version, to `running`. `running` to `done`, `skipped` or `failed`. `failed` to `running` once `run_after` has passed and `attempts` is below 3. A `running` row left by a crashed worker is run again at startup. |
| `photos.junk_tier` | `worker` | NULL until first classified. Recomputed on every `classify` run. `junk_tiered_at` changes only when the tier changes, so a re-run does not restart the grace period. |
| `photos.thumbs_ready_at` | `worker` | NULL until the first successful `thumbs` run, then set once and never cleared, so a thumbnail version bump does not hide photos. The API hides photos with NULL here from every browse, people, review and count view; detail and media endpoints still work by id. |
| `photos.decision` | `api` | NULL to `keep` or `junk` on a user action. Either value can change to the other, or back to NULL when the user clears it. |

### Worker stage protocol

| Stage | Depends on | Writes | Version includes |
| --- | --- | --- | --- |
| `metadata` | none | `photos` size, time, GPS and camera columns | Code version |
| `thumbs` | `metadata` | Thumbnail files | Code version, thumbnail sizes |
| `phash` | none | `photos.phash`, `photos.sharpness` | Code version |
| `embed` | none | `vec_photos` | Image model version |
| `faces` | none | `faces`, `vec_faces` | Face model version |
| `geocode` | `metadata` | `photos.country`, `photos.region`, `photos.city` | Geodata version |
| `classify` | `embed`, `metadata` | `photo_labels`, the `photos` junk columns | Image model version, hash of `labels`, hash of the junk thresholds |
| `group` | `phash`, `embed`, `faces` | `dup_group_members`, `face_clusters`, `faces.cluster_id` | Code version, grouping thresholds |

- **Finding work:** a photo needs a stage when its original is `present`, the stage's dependencies are `done` at their current versions, and `stage_runs` has no row for that photo and stage at the stage's current version.
- **Atomicity:** a stage writes its output rows and its `stage_runs` row in one transaction. Output files are written before that transaction commits.
- **Retries:** 3 attempts, with backoff of 1 minute, 10 minutes and 1 hour. After that the row stays `failed` until the stage version changes or an operator runs the worker's retry command.
- **Purged photos:** if the original is missing when a stage starts, the stage records `skipped`.
- **Single worker:** one worker process runs at a time, so there is no claim protocol.
- **Cluster stability:** within one face model version, a cluster ID never changes meaning. The worker may add faces to a cluster and create new clusters. It never deletes, merges or renumbers them. Merging is a user action recorded in `cluster_person`.
- **Face model upgrades:** a new face model needs a dedicated migration that carries names over to the new clusters. That is out of scope for v1.

### Internal sync interface

The `api` service calls these two endpoints on `sync`. They are reachable only on the internal Compose network.

| Endpoint | Purpose |
| --- | --- |
| `POST /internal/auth/device-code` | Starts a sign-in and returns the code and URL to show the user. Progress is then read from `auth_state`. |
| `GET /internal/folders?parent=<item id>` | Returns the child folders of a OneDrive folder, live. |

### Content store contract

| Path under `/srv/photohost` | Writer | Rules |
| --- | --- | --- |
| `originals/ab/cd/<sha256>.<ext>` | `sync` | Written to a temp directory on the same filesystem, then renamed. Never modified. Deleted only by `sync` on purge. |
| `derived/thumbs/ab/cd/<sha256>_256.webp` and `_1600.webp` | `worker` | Same atomic write. Kept after the original is purged. |
| `models/` | `worker` | The `api` reads the text encoder from here. |
| `secrets/` | `sync` | Not mounted into the other services. |
| `db/photos.sqlite` | All, per the ownership matrix | Opened only through the shared connection helper. |

- **Ordering:** on ingest, the file is in place before the `photos` row commits. On purge, the row is set to `purged` before the file is deleted. A `present` row therefore always has its file.
- **Marker:** `originals/.photohost-originals` identifies the initialized store. With `PHOTOHOST_REQUIRE_ORIGINALS_MARKER=1` (set in Compose), `sync`, the `worker` and the shared `Store` refuse to start or continue without it, so a missing or unmounted originals volume is never read as an empty library: no purge, no skipped stages. `sync` additionally refuses a purge pass that would mark more than 100 and more than 5% of present originals as missing, unless `PHOTOHOST_ALLOW_MASS_PURGE=1`.
- **Readers:** the `api` returns 410 for the original of a purged photo and a placeholder for a thumbnail that does not exist yet. It converts HEIC to JPEG in memory and writes nothing to the store.

### Database access rules

- WAL mode, foreign keys on, a 5-second busy timeout.
- Writes use `BEGIN IMMEDIATE` and stay short. No network call, GPU work or file I/O happens inside a write transaction. A batch is at most 500 rows.
- A one-shot `migrate` service applies migrations before the other services start. Each service checks the schema version at startup and exits on a mismatch.
- Settings are read again at the start of every loop, so a change applies within one cycle. Container CPU and memory caps are Compose settings and need a restart.

### Enforcement

Ownership is enforced by the system, not by convention.

- **Database:** every service opens the database through one shared helper in `contracts/`. The helper installs a SQLite authorizer for the service's role. It rejects inserts and deletes on tables the service may not insert into, and updates to any column the service does not own.
- **Inserts into shared tables:** the authorizer cannot see which columns an insert sets. Each harness therefore checks that a new `photos` or `sources` row has only the inserting service's columns set.
- **Files:** Compose mounts match the store contract. The `api` gets the store read-only. The `worker` gets `originals/` read-only and `derived/` read-write. Only `sync` mounts `secrets/`.
- **Tests:** each harness fails if its service attempts a write outside its tables, columns or directories.
- **Shared code:** the `contracts/` package holds only the connection helper, the ownership map, store path functions, enumerations and model constants. Services share no other code.

### Embedding contract

- **Image vectors:** one active model, named by a version constant in the `contracts/` package. Vectors are float32, L2-normalised, and compared by cosine distance.
- **Text search:** the `api` runs the same model's text encoder on the CPU, using the same version constant. Search does not call the `worker`, so it works while the worker is throttled or paused.
- **Face vectors:** 512 dimensions, float32, L2-normalised, cosine distance.
- **Changing a model:** a new model version is a contract change. It bumps the constant, and a migration recreates the vector table if the size changes.

### Settings keys

| Key | Default | Read by |
| --- | --- | --- |
| `sync.poll_minutes` | 10 | `sync` |
| `junk.grace_days` | 30 | `sync` |
| `junk.auto_threshold` | 0.95 | `worker` |
| `junk.triage_threshold` | 0.5 | `worker` |
| `limits.download_concurrency`, `limits.download_mbps` | 2, 20 | `sync` |
| `limits.gpu_vram_gb`, `limits.gpu_duty_cycle`, `limits.yield_gpu_util`, `limits.yield_cpu_load` | 4, 50%, 30%, 70% | `worker` |
| `limits.full_speed_hours` | none | `sync`, `worker` |

Only the `api` writes `settings`. The worker's CPU and memory caps are Compose values, not rows in this table.

## Web app

A single-page front end over a JSON API, served by the `api` service on one port.

| Page | What it does |
| --- | --- |
| Timeline | Virtualized grid grouped by month; junk hidden |
| Photo | Full image, metadata, people, labels, OneDrive path; add to album; mark as junk |
| People | Named people and unnamed clusters; name, merge, split |
| Places | Browse by country, region, city |
| Categories | Browse by label |
| Search | Free-text search over image embeddings |
| Albums | Create, rename, reorder, add from any grid by multi-select |
| Triage | Junk review as described under Junk handling |
| Sources | OneDrive folder picker, per-source state and backfill progress |
| Status | Sign-in state, queue depth, thresholds, purged photos and restore |

- JSON endpoints live under `/api`.
- Images are served at `/media/thumb/<sha256>/<size>` and `/media/original/<sha256>`, with immutable cache headers.
- HEIC originals are converted to JPEG on request for browser display.
- There is no login in v1. Every request resolves the current user through one function, which returns user 1. Adding auth later changes only that function.

## Development and verification

Development is verification-focused. Each of the three services is built against a written contract and proven by its own validation harness, with no remote dependency.

### Principles

- A deliverable is done when its harness passes, not when its code is written. Every milestone's "done when" maps to executable checks.
- Unit tests are not enough. Each service is tested through its real interfaces: its CLI, its HTTP API, and the database and files it reads and writes.
- No test calls the real Graph API or a real OneDrive. Default test runs need no GPU and no network.
- Each harness runs with one command from a clean checkout, for example `make verify-sync`.
- Time and machine load are injected, so polling, grace periods and throttling are tested with a fake clock and a fake load probe.

### Contracts that allow parallel work

The three services meet only at shared state. The Shared contract section defines them. They become files in the contracts directory before any service work starts:

- The SQLite schema and views, as numbered migrations.
- Table, column and directory ownership, enforced by the shared connection helper and the Compose mounts.
- The worker stage protocol.
- The content store layout and rules.
- The internal `sync` interface.
- The HTTP API, as an OpenAPI document.
- The subset of the Graph API the app uses.

After that, separate agents can build `sync`, `worker` and `api` at the same time. A change to a contract is made in the contract first, then in the services.

### Harness per service

| Service | Harness | Mocks and fixtures | What it proves |
| --- | --- | --- | --- |
| `sync` | CLI integration tests that run commands such as add-source and run-once, then assert on the database and content store | A fake Graph HTTP server covering device-code sign-in, token refresh and expiry, folder listing, paged delta results, delta tokens, throttling with `Retry-After`, deletions, and Live Photo size mismatch | Backfill, incremental sync, idempotent re-runs, overlap dedupe, tombstones, sign-in renewal, download limits |
| `worker` | CLI integration tests that run stages once against a seeded database and a fixture photo set | Fixture images (EXIF with GPS, HEIC, screenshot, near-duplicate pair, faces), deterministic stub models for CPU-only runs, fake clock and load probe | Each stage's output, idempotency, retries, versioned re-runs, junk tiers and purge, unnamed face clusters and later naming, throttling and yielding |
| `api` | HTTP integration tests against the running service, validated against the OpenAPI contract, plus browser smoke tests of the front end | A seeded database and store representing a fully processed library, and a fake source for the folder picker | Every endpoint, media serving, triage actions, albums, people naming, merge and split, restore |

The front end ships with `api` and is covered by its harness.

### Additional suites

- **Model suite:** an opt-in run with the real models on the GPU, checked against expected results for the fixture photos. It guards model and threshold changes.
- **End-to-end suite:** all three services together against the fake Graph server. It proves that adding a folder leads to a browsable, classified photo. It runs only after the three harnesses pass.

### Repository layout

```
contracts/   schema migrations, job semantics, OpenAPI, Graph subset
fixtures/    sample photos, seeded-database builders, fake Graph server
sync/        service code and its harness
worker/      service code and its harness
api/         service code, front end, and its harness
tests/e2e/   end-to-end suite
```

Each agent works only inside its service directory and treats `contracts/` and `fixtures/` as read-only.

## Milestones

Seven milestones, each ending in something usable. M1 can be built and tested against a mocked Graph API before M0 is finished. Within each milestone, work on the three services proceeds in parallel against the frozen contracts.

| Milestone | Deliverables | Done when |
| --- | --- | --- |
| M0 Environment | Dedicated WSL distro, Docker Engine, NVIDIA Container Toolkit, LAN port proxy and firewall rule, resized virtual disk, boot task, Entra app registration | A container sees the GPU, and a test page on the app port loads from another device on the LAN |
| M1 Sync core | Repo scaffold, Compose file, schema and migrations, source interface, Graph implementation, device-code sign-in, delta sync, downloader, content store, contracts package with ownership enforcement, stage-run skeleton, load limits, tests | Adding a folder backfills every image in it; a new phone photo arrives within one poll; a second run downloads nothing |
| M2 Browse | `metadata` and `thumbs` stages, HEIC support, API, Timeline and Photo pages, Sources page with folder picker | The whole library is browsable by date from a phone on the LAN, and a folder can be added from the UI |
| M3 Embeddings | `embed` and `classify` stages, labels table, Categories and Search pages | Text search returns relevant photos, and each label has a browsable page |
| M4 Junk | `phash` stage, near-duplicate grouping, junk scoring, auto tier with grace period, purge and restore, Triage page, decision log | Screenshots are hidden automatically, near-duplicates can be resolved as groups, and a purged photo can be restored |
| M5 People | `faces` stage, clustering, People page with name, merge and split, incremental assignment | Naming a cluster labels its photos, and new photos of a named person are assigned automatically |
| M6 Albums and places | Albums, `geocode` stage, Places page, nightly database backup, Status page | Albums can be built from any grid, photos are browsable by place, and a database backup exists from the previous night |

### After v1

- Video files and Live Photo motion clips.
- A local-directory source for non-OneDrive photos.
- Login and a second user with their own OneDrive.
- A trained junk classifier based on the triage log.

## Prerequisites, risks and open questions

None of the assumptions below has been tested on the target machine or account. Each has a fallback.

### Prerequisites (manual, on the Windows PC)

- [ ] Create the dedicated photohost WSL distro and install Docker Engine in it.
- [ ] Install the current NVIDIA Windows driver and the NVIDIA Container Toolkit in WSL.
- [ ] Add the LAN port proxy and the firewall rule.
- [ ] Choose the Windows drive and folder for the distro, and resize its virtual disk.
- [ ] Create the Entra app registration and note the client ID.
- [ ] Create the code repository.

### Unverified assumptions

| Assumption | Confidence | Fallback |
| --- | --- | --- |
| Folder-scoped delta queries work on personal OneDrive | About 80% | Root delta, filtered by parent path |
| In NAT mode, a port proxy to the WSL localhost port exposes the app to the LAN | About 80% | Mirrored networking, if the PC's other WSL applications tolerate the change |
| The WSL virtual disk has a default size cap near 1 TB and can be resized | About 75% | Dedicated physical disk via `wsl --mount` |
| A personal-account refresh token lasts about 90 days and renews on every use | About 85% | Re-authenticate prompt on the Status page |
| App-only (secret or certificate) access is unavailable for personal OneDrive | About 90% | None needed; delegated access is the design |
| GPU use by other processes is visible from inside WSL | About 75% | Fixed duty cycle and the full-speed window only |
| A size mismatch reliably identifies Live Photos | About 70% | Leave `is_live` unset |
| Zero-shot labels are accurate enough for junk triage | Unknown until run on the real library | Keep those reasons triage-only and tune from the decision log |
| The SQLite version on the target machine supports column-level authorizer checks and indexed generated columns in strict tables | Verified on SQLite 3.53; untested on the target | Split the affected columns back into single-owner tables |

### Open questions

- Which GPU model, and how much VRAM? This sets model sizes and batch sizes. How many CPU cores and how much memory does the PC have? That sets the default load limits.
- Which Windows drive and folder holds the app's WSL distro?
- Which OneDrive folders to add first?
- Where does the repository live?

### Sources

- [Live Photos come to OneDrive (Microsoft)](https://techcommunity.microsoft.com/blog/onedriveblog/live-photos-come-to-onedrive/1953452)
- [rclone OneDrive notes on Live Photo size mismatch](https://git.frostfs.info/alexvanin/rclone/commit/34333d9fa8cd0c8b9bd37fe853ccc3d319109e6b.diff)
- [abraunegg/onedrive discussion #1670 on Live Photo downloads](https://worker-github.zxx930427.workers.dev/abraunegg/onedrive/discussions/1670)
