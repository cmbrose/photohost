# PhotoHost

A private, local-model photo library with read-only OneDrive ingestion, an
independently scheduled processing worker, and a Svelte/FastAPI browsing app.
The three services share an ownership-enforced SQLite WAL database and
content-addressed storage. Original OneDrive files are never modified.

## Deployment overview

PhotoHost runs in a dedicated `photohost` WSL2 distro and starts explicitly;
the deployment helpers do not install a startup task. Local access is at
`http://localhost/photos`. LAN forwarding, OneDrive sign-in, SigLIP and
GeoNames provisioning require per-installation setup. Keep installation
addresses, hardware inventories and operational evidence outside the repository.
Face recognition requires the explicitly provisioned YuNet and
ArcFace models; their weights use MIT and Apache 2.0 licenses, respectively.

Compose defaults to a 2-core/6-GiB worker and the in-app 4-GiB model budget.
Portable `.tools` and `.venv` directories are local verification tools only,
not the production hosting environment; neither is committed.

Clicking a named person on People opens the same page as searching `@"Name"`;
if two people share that name, it opens that search page for the selected
person (`#search?person_id=N`). The server reports which sorts each result
offers, so every route to a person's photos always matches.
On a person's page, **Sort → Recently labeled** puts the latest assignments and
confirmations first, including Is-this matches, Face check answers, bulk naming,
merges, splits, automatic assignments, and manual photo tags. Open a photo and
tap its face to correct the person or choose Unknown; manual tags have a remove
button. This replaces the Is-this-only Undo button. Existing recorded label
times are retained; historical assignments without a recorded time sort last.

## Isolated WSL2 deployment

1. For a new installation, download an **Ubuntu Base 24.04 amd64** root filesystem from
   `https://cdimage.ubuntu.com/ubuntu-base/releases/24.04/release/` and verify its
   SHA-256 against the `SHA256SUMS` from the same HTTPS directory.
2. From this directory in PowerShell, run:

   ```powershell
   .\deploy\Import-PhotoHost.ps1 -Rootfs C:\path\ubuntu-base.tar.gz
   ```

   This imports only the `photohost` distro, by default at
   `%LOCALAPPDATA%\PhotoHost\wsl`, copies the app to its ext4
   `/srv/photohost/app`, and installs Docker and NVIDIA Container Toolkit
   **inside that distro only**. All library data and Docker images stay in its
   virtual disk. It neither enables Windows features nor changes `.wslconfig`.
3. Configure the protected `/srv/photohost/.env` (root-owned regular file,
   mode `0600`) from `.env.example`. The release's `.env` points to it. For OneDrive,
   register a public-client Entra application supporting personal Microsoft
   accounts, enable device flows, and add delegated `Files.Read.All` and
   `offline_access`. Set `PHOTOHOST_CLIENT_ID`; no client secret is needed.
4. Start explicitly (no startup task is installed):

   ```powershell
   .\deploy\Start-PhotoHost.ps1
   ```

   This builds a candidate API with its own image and socket. It warms the
   installed search model and checks the actual app shell, hashed assets,
   health, database readiness, release identity and internal sync service.
   One atomic symlink rename directs new nginx connections to that slot;
   in-flight requests stay on the old API, including writes (no replay).
   The deployed marker and operator checkout follow the same pointer. A failed
   public/relay check switches back before draining anything. Both slots' hashed
   assets remain available across the swap. Verify GPU
   access inside the dedicated distro before enabling
   model processing. Model weights require explicit provisioning (see
   `worker/README.md`); unavailable weights are reported, not simulated.
   Runtime Hugging Face/Transformers access is forced offline, and the worker,
   worker and API containers sit on an internal Compose network with no route
   off the host; `sync` (OneDrive) has internet egress. The optional Tailscale
   node has separate egress and can reach only the web proxy. Downloads happen solely
   in the explicit, profile-gated `provision` service, which mounts only the
   models directory. The sync service's internal API is unauthenticated and
   relies on that internal network being reachable only by the other PhotoHost
   containers (including the unprivileged, read-only `web` proxy).
   Before adding sources, provision from the dedicated distro (after reviewing
   the weight/data licenses in `worker/README.md`):

   ```text
   cd /srv/photohost/app
   docker compose stop worker
   docker compose run --rm provision
   docker compose start worker
   ```

   If processing previously exhausted its retry budget before weights were
   installed, stop worker and run the one-off
   `docker compose run --rm --no-deps worker python -m worker --device cuda --retry-failed --once`
   before starting it again. The store lock deliberately prevents concurrent
   workers. Normal processing/search has no network path.
5. To expose `http://localhost/photos` and `http://<PC-LAN-IP>/photos` in default
   WSL NAT mode, run the narrowly scoped rule helper from **elevated** PowerShell:

   ```powershell
   $LanAddress = Read-Host 'This PC LAN IPv4 address'
   .\deploy\Enable-PhotoHostLan.ps1 -LanAddress $LanAddress -WhatIf
   .\deploy\Enable-PhotoHostLan.ps1 -LanAddress $LanAddress
   ```

   Use this PC's current LAN address. The script refuses to overwrite a
   listener on port 80. It creates proxies only on loopback and that address,
   plus the named `PhotoHost-LAN-HTTP` inbound rule, **Private profile,
   LocalSubnet only**. These are the only intended Windows networking changes.
   It also adds the address to `PHOTOHOST_ALLOWED_HOSTS` in the app's `.env`;
   rerun `Start-PhotoHost.ps1` to apply it. The API answers only requests whose
   `Host` header is in that list (DNS-rebinding defense), so add any other name
   you browse with (for example a PC name) there too.
   Do not add a router forward. Reconfigure the app's proxies if its NAT IP
   changes after a WSL restart. For existing mirrored mode, do not change the
   global mode; use an equivalent app-specific private-subnet firewall rule.
6. Open Settings/Sources, complete the device-code sign-in, and choose folders.
   Folders others shared with you are available under **Shared with me**, as
   "Add shortcut to My files" shortcuts while browsing, or by pasting a folder
   sharing link. Libraries signed in before `Files.Read.All` was required must
   add that permission to the Entra app and sign in again.
   Empty libraries are shown honestly; no demo photos are imported.
   Verify access from another LAN device before considering deployment ready.

Stop just the app using `.\deploy\Stop-PhotoHost.ps1`. This does not shut down
other WSL workloads. Stopping and each deploy first archive container logs to
`/srv/photohost/logs/containers` (see `api/README.md`, Request timing logs).

### Independent health and incident detection

`health-watch` is a separate, resource-bounded Compose container. Every 20 seconds
it checks the published WSL loopback nginx listener's `/photos` HTML,
`/photos/api/health` liveness and `/photos/api/ready` database readiness JSON,
with a **5-second wall-clock deadline for the entire
probe subprocess**, including trickling responses. Three consecutive failed
samples open an incident: roughly **40-65 seconds from a persistent outage**
in steady state. A successful sample resets the streak and records recovery.
Startup and a changed deployed commit allow 90 seconds of grace; a held deploy
lock suppresses new incidents for at most 300 seconds. Brief deploys therefore
do not generate attention requests, but a stuck deploy cannot suppress forever.
The watchdog does not query SQLite, restart services, or attempt live recovery.
Its 0.3-CPU limit is a ceiling, not a reservation: it allows the probe and
incident consumer to start together without exhausting the probe deadline
on interpreter startup. A deadline failure records how far the probe got:
`stage:"startup"` means no startup marker arrived, so this timeout gives no
evidence about any app route. `stage:"route"` identifies the first route with
no completed result, if any. Each sample also records
`watchdog_cpu_throttled_ms`, the time the watchdog's own CPU quota throttled it
during that probe. Compare it with a healthy baseline measured on the same host.
A much higher value supports watchdog contention; neither this counter nor the name
of an unfinished route establishes that the app was down.

Private evidence lives in `/srv/photohost/incidents` (directory 0700, files 0600):
`state.json` contains the latest probe; `incident-<id>.json` contains the failing
samples, build/commit, timestamps, recovery and a local attention request.
The latest 100 incidents and their consumer claims are retained. Existing
private request/container logs remain available for diagnosis. No Docker socket,
photos, database or secrets are mounted into the watchdog.
The read-only `/srv/photohost/run/health` mount holds only build metadata,
refreshed by start; directory mounting keeps atomic marker replacements visible
even when a documentation-only deploy leaves the watcher container running.
At most one request is recorded per incident; new incidents that remain failing wait for
a 15-minute request cooldown, preserved across watchdog restarts. Outages that
recover during that cooldown are not dropped: when the cooldown ends, the next
request lists them in `cooldown_incidents`. If nothing is failing then, the
latest one is requested with `deferred_after_cooldown:true`. This caps agent
new requests at one per 15 minutes while still routing recurrences.
Recording a request means
**neither delivery to an agent nor execution nor diagnosis**.

There is no built-in local Automation failure-event callback. However, the
shipped extension SDK documents `joinSession()` and `session.send({prompt})`.
The repository's **disabled-by-default resident-session bridge** polls local
requests every 10 seconds and can request a turn in an already-running, explicitly
selected main session. It sends only a fixed diagnosis instruction and the
validated incident ID, never incident text or logs. Atomic consumer claims prevent
duplicate sends; ambiguous/failed sends remain claimed for manual follow-up.
`request_state=accepted` records SDK request acceptance, **not agent execution**.
The extension stops with its CLI session; it cannot cold-start one.

Only after explicit approval, call `photohost_incident_bridge_identity` in the
intended resident **main checkout** session to obtain its SDK session ID and exact
workspace path. Create the ignored `.photohost-incident-bridge.json` in that
checkout containing `{"enabled":true,"sessionId":"<sdkSessionId>",
"workspacePath":"<exact workspacePath>"}` (escape backslashes in JSON).
Do not substitute desktop/app session IDs. Pins must match this SDK session,
checkout and `main` branch; mismatches fail closed. Delete the file or set
`enabled:false` to disarm. Foreground replacement/CLI exit loses the resident
session; a new ID requires a new explicit opt-in. Merely loading the extension
or querying identity does not arm it. No opt-in file is shipped.

This adds up to about 10 seconds polling plus local command and turn-admission
latency after detection, **not guaranteed immediate diagnosis**.
If the pinned session is unavailable, unclaimed requests
remain on disk subject to retention. The triage agent does not poll or run on
a schedule.

Use this standalone instruction for the approved incident consumer:

> Read AGENTS.md first. The bridge has already claimed the delivered ID. Make
> one bounded diagnostic pass for that ID in the dedicated `photohost` distro;
> do not scan the pending queue, re-claim, wait, re-poll, or schedule a follow-up.
> Read the incident and latest watchdog state once, alongside the deployed
> commit and bounded local logs. Report the incident's `recovered_at` if set;
> otherwise report "recovery not recorded as of [read time UTC]". A healthy
> endpoint is a separate observation, not confirmation of watchdog recovery;
> a missing recovery timestamp is not proof of an ongoing outage. The watchdog
> records later recovery without another agent turn. Count the delivered ID
> and distinct `cooldown_incidents` in the recurrence window, including
> recovered incidents. Do not stop, restart, hang, deploy
> or alter the shared app or production data. Keep private evidence local.
> Escalate to the main session under the standing triage criteria. Update only
> `claim-<id>.json` with actual execution/diagnosis timestamps and the local
> report location; never rewrite watchdog-owned incident/state files. A claim
> is not successful execution. If interrupted, leave the claim and explicitly
> report it for manual follow-up rather than silently retrying or deleting it.

This watchdog covers the published listener **inside WSL**, including a blocked
API loop and failing cheap table reads even if liveness stays green, but not a
stopped Docker daemon/distro/PC, Windows port forwarding,
LAN-client connectivity, Tailscale, or its own failure. Check its container
status and recent `state.json` timestamp after deployment. An external
availability monitor would be needed for those additional failure domains.

After code changes, `.\deploy\Test-PhotoHostTree.ps1` runs
the test suites on the exact committed tree in offline, sharded containers and
records each pass under `/srv/photohost/verified`, keyed by a hash of the suite's
input files. A branch and `main` with the same inputs share the result, so
verifying a fast-forward, or a change to docs only, costs about a second.
`.\deploy\Sync-PhotoHostCode.ps1` then stages a fresh `git archive` under
`/srv/photohost/releases/<commit>` without modifying the running tree, marker,
shared `.env` or library. Sync accepts only a clean
`main` checkout whose HEAD contains the commit recorded in
`/srv/photohost/deployed-commit` and has a recorded pass for every suite
(`-Force` overrides these), and holds
`/srv/photohost/deploy.lock` while staging, as does start while checking the
staged predecessor, building and handing over. Successful cutovers are appended
to `/srv/photohost/deploy-history.log`. `/srv/photohost/run/routing/active`
names the current Compose API service (`api` or `api-green`).

**Maintenance is not seamless.** First adoption, restarting stopped services,
DDL, changes to the singleton sync service or ingress (including Tailscale),
and incompatible API/write or worker contracts require
`.\deploy\Start-PhotoHost.ps1 -Maintenance` in a planned window. Do not mix a
schema upgrade with first adoption. A normal start refuses detected maintenance
before stopping the active service; declare semantic incompatibilities even if
the schema number is unchanged. Pause any manually launched library writers
before maintenance. In maintenance, ingress and writers drain before migration;
the suggestion helper and migrator exclude one another. Unknown DB versions
are always refused. After DDL, recover **forward** with compatible verified
code, not an old API or an automatic live DB restore. For a bad compatible
release, revert on `main` and verify/sync/start the descendant normally. Never
manually change the route or marker. A drain timeout reports incomplete cleanup
without forcing an in-flight write to exit. If a post-switch worker/cleanup
step fails, the marker identifies the serving API; retry the same commit.

On legacy adoption, an existing protected canonical `.env` wins. Otherwise
only the allowlist and worker timezone can be reconstructed automatically,
and only when the legacy entries match independently identified running API,
worker, sync and web configurations. A symlink, non-default private setting,
missing/ambiguous service, or unexpected key is not imported. To recover,
have the operator create the root-owned, mode-0600 `/srv/photohost/.env` in the
protected app root using independently trusted settings (e.g. their private
backup). Use plain `KEY=value` entries from `.env.example` and optional
`PHOTOHOST_TZ`; do not source or copy the legacy file or add Compose overrides.
Retry the verified release. Do not expose private values in logs or chat.

To measure a real deploy without changing anything, start the following in a
second PowerShell window first (extend 180 seconds to cover the whole deploy):
`wsl -d photohost --exec bash deploy/probe-handover.sh http://127.0.0.1 180 500 1000`.
It follows `/photos` to the app HTML and checks `/photos/api/health` in an
independent lane, with no retries, 500 ms cadence and 3 s total deadlines.
The gap is the longest time between successive successful completions per
lane; first/last success offsets expose uncovered edges. For a reproducible
disposable comparison, export baseline `d0b937aa` and candidate `HEAD` with
`git archive --format=tar -o before.tar d0b937aa` and
`git archive --format=tar -o after.tar HEAD` to a temporary directory, then run
`wsl -d photohost -u root --exec bash deploy/test-handover.sh <WSL-before.tar> <WSL-after.tar>`
from the candidate checkout. It runs both actual start scripts, with synthetic
empty libraries, local-only ports, cached runtime dependencies/frontend,
no GPU, and worker/watch replaced by idle processes. Its 100 ms/500 ms
comparison does not measure phone latency, migrations or actual model load.

To uninstall, export
backups first and, only when ready to
permanently lose this app's data, unregister the `photohost` distro. Remove only
its two portproxy entries and its named firewall rule; never reset all proxies
or the firewall.

## Private Tailscale access

Enable MagicDNS and HTTPS certificates in the Tailscale admin console. Create
`tag:photohost`, restrict access to that tag in the tailnet policy, and create
a one-time, non-ephemeral auth key with `tag:photohost` selected under **Tags**.
Start PhotoHost, then run:

```powershell
.\deploy\Enable-PhotoHostTailscale.ps1
```

Paste just the full `tskey-auth-...` value at the masked PowerShell prompt and
press Enter. If the terminal rejects the paste, copy the key and run
`.\deploy\Enable-PhotoHostTailscale.ps1 -FromClipboard` instead. Do not put
the key in a command or `.env` file. The key is removed after enrollment; the
node identity persists inside the dedicated
distro. If setup is interrupted after enrollment, correct the reported problem
and run `.\deploy\Enable-PhotoHostTailscale.ps1 -Resume`. Subsequent normal
starts and stops include the Tailscale node. Setup reports the actual
`https://photos.<tailnet>.ts.net/photos/` URL.

Tailscale Serve provides HTTPS to devices permitted by the tailnet policy;
Funnel, subnet routing, and Tailscale SSH are not enabled. HTTPS certificate
transparency records expose the device and tailnet DNS names publicly. Existing
LAN access remains separate and unauthenticated, and anyone permitted to reach
the Tailscale URL can use the app. No Windows Tailscale client or global network
setting is needed.

The Tailscale container uses a 1200-byte tunnel MTU to fit WireGuard packets
inside WSL's 1280-byte network MTU. This avoids stalled TLS handshakes and
transfers without changing Windows or WSL interface settings.

## Storage and resource boundaries

Use `@` in the search bar to suggest people. Select names such as
`@"Alex Smith" @"Taylor Jones"` to find photos containing everyone mentioned,
including face assignments, corrections, and manual person tags. Names with
spaces are quoted automatically. Remove a mention to broaden the results;
add ordinary text to search semantically within the matching photos.
When editing a Recently labeled search, sorting follows the new query: it
stays Recently labeled for one person, or returns to the applicable default
when words or another person make that sort unavailable. Other filters stay.
Apply a date range on any photo grid, and search within the current grid to
combine its person, place, category, album, or status filters with the query.
Use **Filters** on Timeline or Search to select a place, category, album,
visibility, and original state independently. Timeline and Search links retain
the applied filters and submitted query after reload or when opened in a new tab.
Person-only lookups do not need the semantic model. Both `/photos/api/photos`
and `/photos/api/search` accept the same filters; repeated `person_ids` and
the existing `person_id` filter combine with mentions using AND. A search may
omit `q` when `person_id` or `person_ids` selects a person.

All production files are under `/srv/photohost` on ext4: `app`, `db`,
`originals`, `derived`, `models`, `secrets`, `backups`, optional `tailscale`
state, and Docker's `docker` directory. Only `originals` may instead live on a
pinned Windows volume (see "Originals on a separate drive"); the database stays
on ext4. Only sync mounts OneDrive secrets and
writes originals; only worker writes
derived files; API mounts these read-only. Each service writes only its own
database columns/tables and heartbeat row. The schema guards insert boundaries,
forbids deletion/replacement of photo/source identities, and computes visibility
and person membership with generated columns/views.

OneDrive files explicitly reported as zero bytes are recorded with
`skipped_reason=empty_file` and logged without blocking the rest of the import.
If content is added later, the next OneDrive change downloads it normally.
An unexpectedly empty download (nonzero or missing reported size) still fails
the page and retains its checkpoint for retry.

**Data at rest is not encrypted by PhotoHost.** The WSL disk image
(`ext4.vhdx` under the distro's install folder) holds the OneDrive refresh
token (`secrets/token_cache.json`), originals, face embeddings, GPS coordinates,
and the optional Tailscale node identity. Keep the Windows volume encrypted with
BitLocker (or Device Encryption), and treat backups the same way; a separate
originals volume needs the same protection and an owner-only folder ACL. Anyone with
admin rights on the Windows host can read the distro. Face vectors are removed
only by deleting the database row or the store; there is no "forget person"
action yet.

Compose sets CPU/RAM/process caps and bounded logs. The service entrypoint
uses `nice` and `ionice` for low CPU/I/O priority; WSL may not provide
Docker's cgroup I/O-weight interface.
Only worker receives the GPU; its governor throttles batches and yields to
other work. GPU memory is an application/model budget, **not an enforceable
hardware partition**. Docker CPU/RAM caps require a Compose restart to change.
Do not resize the VM or set global WSL resource limits on this shared PC.
The ML dependency lock targets Linux/Python 3.12 and pairs CUDA-13-family
PyTorch 2.14.1/torchvision 0.29.1 with ONNX Runtime GPU 1.31.1 (requires an
NVIDIA driver with CUDA 13 support, 580+); only worker is
started with `--device cuda`. API uses the same installed model code on CPU.
EXIF extraction uses Pillow/pillow-heif rather than an exiftool subprocess;
the metadata precedence, GPS-only location rule, and local/UTC fields remain
as specified. libvips performs thumbnail resizing and WebP encoding; HEIC
decoding can use the installed pillow-heif codec before libvips processing.

## Originals on a separate drive

By default the originals sit on the distro's ext4 disk. They can instead live in
a folder on another Windows NTFS volume (for example a large internal HDD) that
is mounted over `/srv/photohost/originals` with drvfs before any container
starts. Compose, the database and every container path stay the same.

**What moves, and what stays.** Only `originals` moves. They are the bulk of the
data, are written once, and are read mostly one file at a time. Everything else
stays on the distro disk: the SQLite database (WAL mode must not live on drvfs/9p
and needs fast `fsync`), `derived` thumbnails (many small random reads while
scrolling), `models`, `secrets`, logs, releases and Docker's data root. On a
rotating disk, random reads are far slower than on an SSD and drvfs adds
per-file metadata latency (no inotify), which suits a large sequential store but
not the database or thumbnail grids. Rejected placements: an ext4 image stored on
the HDD (still needs a loop mount, doubles the failure modes and has the same
random-read cost), `wsl --mount --vhd`, and moving the whole distro disk (puts the
database on the HDD). Re-measure on your hardware before changing the choice.

**Identity and fail-closed behavior.** `/srv/photohost/storage.conf` (root-owned,
not a symlink, not group- or world-writable; never sourced and fully validated)
pins the store:

```
originals_volume_guid=<volume GUID, lower case>
originals_path=PhotoHost\originals
originals_store_id=<32 hex digits, the "id" in the folder's .photohost-originals marker>
```

The drive letter and the label can change, so neither is trusted.
`Start-PhotoHost.ps1` resolves the GUID to a drive letter at every start
(`deploy/PhotoHostStorage.ps1`, which throws when the volume is missing or
ambiguous) and passes the path to `deploy/storage.sh`. Before Docker is started
(so Docker cannot auto-restart containers against an empty directory), the script
mounts the folder, checks that it is mounted from the pinned folder, and compares
the marker's store id with the pinned one. Any difference refuses the start. The
empty mount point is made immutable while unmounted. At run time, sync and worker
(and `Store`) also refuse to work unless `originals/.photohost-originals` exists
(`PHOTOHOST_REQUIRE_ORIGINALS_MARKER=1` in Compose), sync re-checks it every cycle,
and sync refuses to mark a large share of present originals as purged when they are
missing (more than 100 and more than 5%) unless `PHOTOHOST_ALLOW_MASS_PURGE=1`.
The boot-time restore (`deploy/boot.sh`, when present) calls the same
`ensure_originals_storage` function with the path from `Get-PhotoHostOriginalsPath`.
Without `storage.conf`, a marker is written once on the distro disk and nothing
else changes; a vanished originals directory is never recreated as an empty store,
and nothing starts while `originals.c-premigration` exists (an interrupted cutover).

**Move runbook.** Everything is driven from the clean `main` checkout by
`deploy/Move-PhotoHostOriginals.ps1` and works on the staged release, so it follows
`Sync-PhotoHostCode.ps1`. Nothing deletes an original.

1. Owner, once: create the folder on the target volume and restrict it, because a
   new top-level folder inherits the volume root's permissions, which often include
   *Authenticated Users: Modify*:
   `icacls <folder> /inheritance:r /grant:r "<you>:(OI)(CI)F" "SYSTEM:(OI)(CI)F" "Administrators:(OI)(CI)F"`.
   Verify the effective ACL, keep the volume encrypted, and leave the volume root
   alone. Find the GUID with `Move-PhotoHostOriginals.ps1 -Action Plan -VolumeLabel <label>`.
2. While PhotoHost keeps serving: `-Action CatchUp -VolumeGuid <guid>` (read-only
   source, 50 MB/s, two workers, paused while the distro load is high) as often as
   needed, writing a manifest of the files each pass wrote. Supply `-VolumeGuid
   <guid>` for **each** operation before cutover. Windows resolves the actual
   directory's volume and checks its migration ID; WSL checks the same ID on the
   mounted folder. `.photohost-migration-id` identifies the pre-copy but is **not**
   a service marker. Then `-Action Verify -Mode full` re-hashes every destination
   original (SHA-256, with names and sizes checked against source and database);
   `-Action Mark` then writes the marker, once. Run `-Action Verify -Mode pending`
   after any later CatchUp; the cutover refuses to run until every manifest has been
   hash-verified after its last write. Catch-up, verify, mark, cutover and rollback
   all hold the deploy lock. Proof is valid only for the verified GUID, folder,
   directory identity, migration ID and marker state. An interrupted copy or a
   changed destination requires another full pass, not just a pending-manifest check.
3. In the agreed window: `Stop-PhotoHost.ps1`, then `-Action Cutover -VolumeGuid
   <guid>`. It refuses while any container can still write the originals, copies the
   last delta unthrottled, hash-verifies exactly the files it wrote and the database
   against the volume, unmounts the staging mount, renames the distro copy to
   `originals.c-premigration` (kept), writes `storage.conf`, mounts through
   `ensure_originals_storage` and re-counts. A failure after the switch restores the
   distro copy automatically. Then run `Start-PhotoHost.ps1 -Maintenance`, which needs
   the same commit to be staged. Downtime is the final delta plus a restart (minutes).
   Cutover and rollback also refuse containers with writable database mounts. For
   a stopped database with no WAL, shared-memory or rollback-journal file, the
   verifier binds only `photos.sqlite` read-only under a private tmpfs so SQLite
   can create temporary sidecars there. If sidecars exist, or for any live check
   (including the retained audit), SQLite reads the whole database directory
   read-only, including committed WAL pages. An unreadable database blocks the
   move; do not remove its journals or make the production mount writable.
4. After PhotoHost is healthy, run `-Action Verify -Mode retained`. Require
   **`Retained-copy audit passed. Nothing was deleted.`** It checks the pinned live
   mount directly (not the staging mount) against the distinct, plain
   `originals.c-premigration` directory recorded at cutover. It verifies the
   cutover inventory, hashes **both** copies, and accounts for every current
   `present` DB original. New, DB-backed ingests on the live store are allowed.
   Missing, corrupt or unrecognized files (including leftover staging files),
   unexpected mounts or a changing inventory block cleanup. Investigate rather
   than bypass a refusal. `full` runs the same audit **after cutover only**;
   `counts`, `pending` and a pre-copy pass are never cleanup clearance. There is
   no automatic delete. Keep the retained copy until an owner-approved manual
   cleanup; repeat the audit if the library changes before cleanup.

**Rollback.** With PhotoHost stopped, `-Action Rollback`: copies any original that
was added or changed on the new store back to `originals.c-premigration`
(hash-verified), then switches back and removes `storage.conf`. The volume copy is
left untouched. Start with `-Maintenance`. Never switch back by renaming
directories by hand; that would drop everything written since the move.
If a cutover was killed (power loss) after renaming the distro copy but before
writing `storage.conf`, start and boot refuse to run. `-Action Rollback -VolumeGuid
<guid>` puts `originals.c-premigration` back only if the originals directory is
empty or missing and no container can write either copy. This pre-config recovery
does not need to start Docker: if Docker is unreachable, it requires a successful
process inspection with no dockerd, containerd, shim, runc or docker-proxy processes
and no `/var/run/docker.sock`. Remaining runtime state or failed inspection blocks
recovery; keep PhotoHost stopped and investigate rather than bypassing the startup
guard. After restoring the distro copy, run `Start-PhotoHost.ps1 -Maintenance`;
repeat `-Action Verify -Mode full` before the next cutover. Normal cutover and
post-cutover rollback still require a reachable Docker daemon.

**Reclaiming space on C:.** Deleting files inside the distro does not shrink its
`ext4.vhdx`. After the originals are removed, the owner reclaims the space with a
separately scheduled, distro-specific step. Check `wsl --help` for
`--manage <distro> --compact` and confirm this WSL version's stop and elevation
requirements first. Do not shut down WSL globally or change sparse settings as
part of this migration.

**Drive missing or lettered differently.** A letter change needs nothing: the next
start resolves the GUID again. A missing or replaced drive stops the start with a
clear message and leaves the library untouched; reconnect the drive and run
`Start-PhotoHost.ps1`. If a running distro loses the drive, sync and worker stop with
the marker error, and nothing is purged.

## Development

Python 3.12 and Node 22 are used in containers. Default tests are offline and
need no GPU. The test extra includes a local libvips wheel for the real
thumbnail-stage end-to-end harness:

```text
python -m pip install -e ".[test]"
python -m pytest
make verify-sync
make verify-worker
make verify-api
make verify-e2e
```

Run these inside the dedicated distro or an already isolated development
environment, not as global Windows installations. Build the front end with
`npm ci` and `npm run build` in `api/frontend` (`.npmrc` disables package
install scripts). Public routes are
`/photos/`, `/photos/api`, and `/photos/media`; the deployment intentionally
prefixes the plan's API/media paths to meet subpath hosting.

See `plan.md`, `contracts/service-contract.md`, and the service READMEs for
the storage contract, CLI details, explicit model setup, and harnesses.

The cross-service harness adds a source through HTTP, backfills mocked Graph
items, checks exact-hash deduplication and idempotent polling, runs all eight
stages with test-only deterministic models and real libvips, browses/searches
through HTTP, purges an aged junk original, restores its verified bytes from
mocked Graph, and exercises the worker CLI. This does not substitute for a real
WSL/GPU/OneDrive-account or second-device LAN acceptance run.

### Source privacy

Use synthetic accounts, names, locations and documentation-only addresses in
tests and examples. Do not commit installation details, production counts or
identifiers, photos, snapshots, logs, agent session IDs or local evidence,
including in comments and commit messages. Keep runtime configuration and
private reports outside the checkout; ignore rules are only a backstop and do
not remove files already tracked or present in history.

Before publishing, review both the selected tree and all history and metadata
reachable from the refs to be uploaded. Author and committer names, emails,
trailers and tag messages can disclose identity even with a noreply email.
Never publish this working copy's `.git` directory or mirror local agent,
checkpoint, stash or preserved-work refs. A current-tree cleanup is not a
history cleanup; choose and approve the publication history separately.

The source publisher can mirror approved deployed trees to
`github.com/cmbrose/photohost`. Local `main` stays authoritative, and private
history is never pushed. Publication requires explicit owner approval of the
destination, visibility, public identity and one-time or recurring scope;
deployment alone does not authorize a public push.
`deploy/Publish-PhotoHostSource.ps1` checks the live commit and adds its tree as
one new public commit under the public author identity, using a generic message
rather than copying private commit subjects. It pushes only the selected branch,
without incidental tags or other refs, and honors pre-push hooks.
Use the literal HTTPS destination (not a configured remote name); Git URL
rewrites are refused before contact. Network pushes must publish the deployed
commit on local `main`; `-AllowUndeployed` is limited to dry runs or local test
directories.
It refuses to publish when a file matches a secret pattern or a
private pattern in `%LOCALAPPDATA%\PhotoHost\publication-denylist.txt` (kept
outside the checkout), matches an ignore rule, is an unexpected binary or is
larger than 5 MB. It also refuses when GitHub has changes that local `main`
lacks, so do not merge pull requests (including Dependabot's) on GitHub; apply
them through a local branch instead.
The privacy scan is enforced even when the selected tree is already published.

Run `.\deploy\Test-PhotoHostSource.ps1` to exercise publication against isolated
local repositories without accessing the live app or GitHub.

### Dependency updates

Python dependencies are installed only from hashed locks
(`requirements*.lock`, `pip --require-hashes`), including the build backends
for the two sdist-only packages, so nothing unpinned is fetched at build time.
`make lock` re-resolves with uv and refuses releases younger than
`COOL_OFF` (default 7 days) to give the ecosystem time to catch malicious or
broken uploads; review the version diff before committing. `make audit` checks
the locks with pip-audit and `npm audit` (these send package names/versions
only). Base images are pinned by tag and digest; Dependabot
(`.github/dependabot.yml`) proposes image and npm updates with the same 7-day
cool-off when the repository is hosted on GitHub. For manual npm updates use
`npm install --before "$(date -d '7 days ago' -I)"`.

## License

PhotoHost is released under the [MIT License](LICENSE). Models and GeoNames
data are downloaded at setup under their own licenses and are not part of this
repository.
