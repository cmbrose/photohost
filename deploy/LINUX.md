# Native Linux migration and operations

This is the **operator-run, app-first migration adapter**, not a Linux installer
or evidence that a particular host has been qualified. Keep Windows/WSL running
through its existing PowerShell entrypoints until the agreed cutover. The native
entrypoint rejects Windows and WSL; do not spoof environment variables to use it.

The initial target is rootful Docker Engine with Compose v2 on a native Linux
host. Podman/rootless operation, native Copilot bridges and automatic agent
enrollment are deferred. The adapter does not install packages, mount or format
disks, change the shared Docker daemon, configure networking, install systemd
units, or publish source without a separate approval file. All automatic agents
must remain paused. Normal application work still uses the shared Compose stack,
container boundaries, blue/green activation and schema exclusion.

**Still required on the real host:** build the verifier images; run the exported
tree gate; qualify mount identity, enforced SELinux/socket access, NVIDIA access,
LAN/Tailscale, startup/shutdown and failure recovery. A WSL fixture pass or a
successful `preflight` is not that qualification. The private migration plan
holds the owner's disk, media, snapshot and risk decisions.

## 1. Owner prepares the host and restores private inputs

Choose the compatible Bazzite-DX NVIDIA image using the official installer.
On Fedora Atomic, follow the distribution's supported Docker/NVIDIA setup, not
the WSL `provision.sh`, Windows import scripts, or ad hoc host package changes.
Do not assume the presence of Podman means Docker/Compose compatibility.

The owner configures persistent native mounts, the already-running rootful
Docker service, Compose v2, NVIDIA Container Toolkit, Python 3.11+, Git, Bash,
util-linux (`findmnt`, `flock`), curl and tar. The publication command additionally
needs authenticated `gh`. Configure only the approved LAN/subnet ingress and
hostnames; Docker-published ports need actual external-device/firewall checks,
not an assumption that firewalld's ordinary host-input rules cover them.
Check that port 80 is not owned by another workload. Do not start a second copy
of the saved Tailscale node identity.

Use three **canonical, nonoverlapping paths**, for example:

| Purpose | Example | Constraints |
|---|---|---|
| Runtime: DB, derived media, models, private config, locks and releases | `/var/lib/photohost` | Local ext4/Btrfs/XFS; protected root-owned directory below `/var` |
| Original photos | `/var/mnt/photohost/originals` | Local pinned filesystem; writable by container UID 1000 |
| Private work, source checkout, evidence and release records | `/var/mnt/photohost/work` | Separate filesystem from runtime; root-owned protected root named `work` |

Use the real `/var/...` paths, not Atomic's `/srv` or `/mnt` aliases. Pin the
filesystem UUID, mountpoint, filesystem type **and Btrfs FSROOT** for each path.
A copied marker or matching UUID alone does not distinguish a wrong subvolume.
There is no automount, empty-directory or alternate-drive fallback.

On the **new** host, restore the package to the confirmed data disk, not the
runtime SSD or a container layer. `work.tar` has a top-level `work` directory;
`runtime.tar` has a top-level `runtime` directory. Extract to fresh private
locations. The runtime archive is a *selection*, not a WSL filesystem image.
Keep its unselected `run` files and historical ledgers as evidence rather than
reanimating old locks, jobs, sockets or routing state.

Populate the runtime path with:

- The **selected** `db/photos.sqlite`, without unrelated `-wal`/`-shm` sidecars.
- The complete `models` and `secrets` directories, including the original
  `account_id` and `token_cache.json`; preserve symlinks and permissions.
- The protected `.env`, `tailscale-hostname`, `tailscale` state and, if desired,
  historical `incidents`/deployment logs. Do not copy Docker storage.

Do not restore an `app` symlink, old releases/routing, Windows `storage.conf`,
`boot-hold`, deployment locks, or Windows admission state into the native runtime.
The adapter records the old source revision as provenance, not as proof that the
new host has served it. Keep models/DB versions unchanged during this move.

The runtime root and its parent directories must be root-owned and not
group/world-writable. The DB directory/file, models, secrets, derived media,
backups and originals must be accessible to their container UID 1000; `.env`
remains root-owned, mode 0600. The native control plane is root-owned, mode 0700,
with mode-0600 JSON/lease files. Normalize the restored private
`work/release-coordination` directories to 0700 and control files to 0600:
Windows work-volume archives can retain permissive NTFS mode metadata. Do not
make the library or private archives world-readable to work around an error.

Restore `.photohost-work-root` and the saved `.photohost-originals` marker.
Do not invent a new originals ID for an existing library. If originals were
omitted, create an empty store at the *verified mount*, retaining that saved ID.
Normal sync remains fenced until explicit rehydration and sealing.

Restore the **private Git bundle**, not just the public source snapshot.
The portable handoff must name its exact preparation branch/SHA and the
snapshot's source SHA. In a fresh restoration clone, check out that exact prep
SHA as local `main` before using `sync`/`start`. Do not reset another checkout's
branch. This becomes authoritative only after the old producers are stopped.
The public repository deliberately cannot reconstruct private commit history.

Restore the final Windows maintenance enrollment/history into private work.
Before erasing the old host, its owners must account for unfinished
windows/jobs/claims/receipts and fence future scheduled, queued and manual
launches. If `work.tar` captured an unfinished obligation, take a **small final
control-state copy after reconciliation**, not another DB snapshot. Native
adoption refuses unfinished history and outstanding `job-*.json`; it never
deletes them or treats an unreadable store as OPEN. Windows release records are
historical context, not native gate passes or automatic dispatch permission.

## 2. Pin the native host

Copy `linux-host.example.json` to `/etc/photohost/host.json`, filling every
placeholder from actual observations. Keep the directory root-owned/0700 and
the file root-owned/0600. Generate a new native host ID, retain the saved
originals ID, and hash the restored work-root marker. Inspect the mount table
without probing unmounted paths:

```sh
findmnt --json --list --nocanonicalize --output TARGET,UUID,FSTYPE,FSROOT,OPTIONS
systemctl is-active docker.service
# Only after the preceding command reports active:
docker info --format '{{json .}}'
sha256sum /var/mnt/photohost/work/.photohost-work-root
```

`engine_id` is the actual Docker daemon ID. `selinux` asserts the daemon's
`name=selinux` security option; it does not change policy. Never disable SELinux
or weaken isolation to make a preflight pass. Shared binds receive `z` labels,
but that alone is **not proof** that enforcing SELinux permits web/API Unix
socket connections. `selinux_level` is empty unless the owner has qualified a
specific app-only shared MCS level on the real host. `agents` must be `paused`.

The native commands below run from the private source checkout:

```sh
sudo python3 deploy/linux.py preflight
sudo python3 deploy/linux.py adopt \
  --source-commit "$SAVED_WINDOWS_SOURCE_SHA" \
  --snapshot-sha256 "$SELECTED_SNAPSHOT_SHA256" \
  --old-producers-stopped
```

Get both saved values from the private backup/handoff, not from a newly created
DB. `--old-producers-stopped` is an explicit owner assertion, not a command that
stops them. Adoption checks the snapshot bytes and schema, original account
pin, old obligations, mounts and absence of PhotoHost containers. It records
the DB inode and enters `rehydrating`; a missing, replaced or wrong DB is not
an empty-library bootstrap. An interrupted adoption can resume the same
snapshot only. It does not import photos or migrate schemas.

Adoption reads only the pinned, closed snapshot without creating WAL/SHM
sidecars. Runtime schema and sealing queries instead honor committed WAL
frames and run in a short-lived root-launched child scoped to the DB directory,
with the database owner's UID/GID. This avoids leaving root-owned SQLite
sidecars that would block container UID 1000. These reads require ordinary
root `chroot`/credential-switch privileges; they never change the host's root
directory or disregard a running database's WAL.

## 3. Build, gate and stage without serving

Image construction is a separate, explicit network-enabled preparation step.
It exports the selected commit, builds its production `ml-runtime` base and
the `deploy/Dockerfile.verify` targets, then removes the temporary base tag.
Failures retain their exact job/logs for accounting. Do not prune shared Docker
storage or overwrite another installation's images to repair a failure.

```sh
sudo python3 deploy/linux.py build-verifiers --allow-downloads
sudo python3 deploy/linux.py verify
sudo python3 deploy/linux.py sync
```

`verify` uses the existing offline sharded runner. Suite definitions are shared
with PowerShell in `verify-suites.json`; keys include the actual image IDs and
tracked inputs. New Linux images therefore need their own passes, not imported
WSL pass files. Frontend packages/Chromium are baked into the browser verifier;
native verification does not download them. `--check-only` only reports passes.
`sync` requires clean committed `main`, predecessor ancestry and every pass.
It stages the immutable tree and native configuration, without activating it.

Every native service uses `restart: "no"` and explicit long bind mounts with
`create_host_path: false`; the default WSL Compose file is unchanged. Do not run
raw `docker compose up` against that default file on the native host.

## 4. Restore originals and preview work, then seal

With every API, worker and ordinary sync writer stopped:

```sh
sudo python3 deploy/linux.py rehydrate
# Only if reported necessary; keep the terminal/device code private:
sudo python3 deploy/linux.py sign-in
sudo python3 deploy/linux.py rehydrate
sudo python3 deploy/linux.py prepare-previews
sudo python3 deploy/linux.py seal-originals
```

`sign-in` performs only the existing pinned-account device flow; it does not
start HTTP, recovery, delta processing or normal sync. It cannot silently
switch the library to a different account. Missing client configuration or
failed authentication must be resolved explicitly.

`rehydrate` restores **only missing originals still marked present in the
selected DB**. Existing regular files of the recorded size are retained;
unexpected files/symlinks are refused, not overwritten. Downloads try the
recorded remote copies and must match the saved SHA-256. No delta checkpoint,
photo/face ID, embedding, person name, label, album or human decision is reset.
It deliberately does not run ordinary recovery, purge, grouping or imports.
Transient failures and interrupted runs remain retryable. Remote content that
is deleted/changed is reported as unrecoverable, with its identities retained.
Intentionally purged originals are not resurrected by this command.

`prepare-previews` requeues missing 256/1600px thumbnails **only**. It does not
rerun face detection, embeddings or grouping. Completed thumbnail stage rows
otherwise prevent omitted derived files from being rebuilt automatically.
The ordinary worker produces those previews after the first activation.

`seal-originals` uses the existing names/sizes verifier, not a deep rehash of
the retained collection. It refuses missing or mismatched files, preview
preparation that was skipped, and extra originals absent from the snapshot.
Preserve such extras outside the active originals store before retrying;
ordinary sync would otherwise delete unreferenced bytes. Sealing also requires
`--ack-unrecoverable N` when the exact reported total is nonzero. This is an
owner decision, never an automatic acceptance of missing photos.

Only sealing changes the native restore phase to `ready`. Never use
`PHOTOHOST_ALLOW_MASS_PURGE=1`, an empty DB, or face regrouping as a migration
shortcut. Do not refresh the chosen cutover DB implicitly.

## 5. First activation and normal operations

Initial slot adoption is a maintenance start even though the new host has not
served the app. Hold the exact revision, confirm all old producers remain
stopped, then activate:

```sh
REV=$(git rev-parse HEAD)
sudo python3 deploy/linux.py window hold --release "$REV" --reason "Native migration activation"
# Use the exact returned ID:
sudo python3 deploy/linux.py start --maintenance --window "$WINDOW_ID"
sudo python3 deploy/linux.py window reopen --id "$WINDOW_ID" --reason "Named native post-checks completed"
```

Do not reopen on an unresolved failure. Start reuses the established schema
lock, graceful drains, API readiness/asset checks, slot handover and source/
deployed-marker switch. Schema changes still require explicit maintenance;
irreversible migrations recover forward, not by rolling code back over a
newer DB. Staging, provenance, a pass or an activation receipt alone never
proves that facial recognition and private access behave correctly.

Inspect the actual API response, server errors and saved state. Check
representative saved named people, verified decisions and albums against the
selected snapshot's documented state. Adoption pins the complete DB bytes;
the adapter does not require a full vector digest audit or pre-wipe restore
drill. Check a restored original,
both preview sizes, search, worker GPU behavior, new cloud-photo ingestion,
LAN access and Tailscale from another device. Do not credit later cloud sync
with recovering human edits made after the snapshot.

| Action | Native command |
|---|---|
| See maintenance state/unfinished jobs | `sudo python3 deploy/linux.py window status` |
| Intentionally stop app services | `sudo python3 deploy/linux.py stop` |
| Keep ingress serving the maintenance page | `sudo python3 deploy/linux.py stop --keep-ingress` |
| Drain for host shutdown but preserve desired intent | `sudo python3 deploy/linux.py shutdown` |
| Resume exact recorded containers, without build/migrate/pull | `sudo python3 deploy/linux.py resume` |
| Reserve a private evidence directory | `sudo python3 deploy/linux.py work-dir NAME` |
| Release records | `sudo python3 deploy/linux.py release COMMAND --role owner-or-main --actor SESSION --rev SHA --data JSON` |

Stop records intentional stopped state **before** its graceful effect.
Shutdown preserves prior intent. Resume does not infer intent from exit codes:
it verifies container IDs, image IDs, restart policy, binds and GPU reservation.
Missing/pruned or foreign containers need operator recovery, never blind
recreation. There is no daemon-autostart fallback after a crash or Docker
restart; use guarded resume. The app never starts/stops the shared daemon.

If work/originals checks fail during resume, the adapter attempts to drain only
exact recorded containers, preserving desired intent. Graceful stop itself
needs only the pinned runtime control plane, not the missing data volume.
Unknown/foreign containers are untouched and reported. If the **runtime
control plane or engine identity** is unavailable, automatic ownership cannot
be established: leave the operation refused and independently account for
the exact app containers. Never stop the shared daemon as a shortcut.

Jobs are recorded before effects and hold inherited `flock` leases through
completion/receipts. HOLD blocks new launches; it is not evidence that old
effects have stopped. An interrupted operation stays uncertain. Use
`reconcile --job ID --reason TEXT --evidence /.../work/FILE --effects-accounted`
only after independently accounting for its processes, named containers,
builds and sends. A released handle or dead PID is insufficient. Reconciliation
does not undo a schema change, reset a snapshot, or resend an uncertain push.
Restoring missing identity/state is an owner recovery task, not deletion of a
ledger until a guard passes.

## 6. Optional autostart, only after real-host qualification

The owner first runs manual shutdown/resume and the failure cases above on the
target host. Record private observations in a root-owned mode-0600 JSON file
under work with `host_id`, `config_hash` (from preflight), exact serving `commit`,
`observed_at`, and `checks` containing these keys, each genuinely `passed`:
`mount_identity`, `selinux_sockets`, `gpu`, `serving_and_tailscale`,
`deliberate_stop`, `shutdown_resume`, `daemon_restart`, `failure_recovery`.
Include companion logs/screenshots there. This is an owner attestation, not
an automated test or a way to turn source inspection into qualification.

```sh
sudo python3 deploy/linux.py unit --qualification-evidence "$WORK/host-qualification/result.json"
```

This **prints** an app-scoped unit; it does not install or enable it. The owner
reviews/installs it through the normal systemd procedure. It orders after the
already-managed Docker service and requires the configured mounts, but does
not start/stop/reconfigure Docker. A unit started without Docker running fails
closed. `boot-hold`, maintenance HOLD, pending deployment, unready originals,
schema mismatch and unfinished jobs prevent resume. Do not enable unattended
startup until actual reboot/daemon-restart and deliberate-stop behavior have
been observed. Physical removal/failure is not proven by a mocked mount table.

## 7. Source publication and deferred integrations

Native publication keeps the same privacy boundary: only a healthy **serving
tree**, generic public message and approved public identity; never private
history, tags, DBs, models or operational evidence. Main must use clean `main`
whose HEAD is the serving revision. Restore the private denylist and a
root-owned mode-0600 approval file under work:

```json
{
  "schema": "photohost-publication/1",
  "remote_url": "https://github.com/APPROVED_OWNER/APPROVED_REPOSITORY.git",
  "branch": "main",
  "author_name": "APPROVED_PUBLIC_NAME",
  "author_email": "APPROVED_PUBLIC_EMAIL",
  "visibility": "public",
  "scope": "once",
  "revision": "EXACT_APPROVED_SERVING_SHA",
  "owner_approval": "REFERENCE_TO_EXPLICIT_OWNER_APPROVAL"
}
```

Use `scope: "recurring"` only when that approval really covers recurring
publication; omit `revision` in that case. These placeholders and this document
are not approval.

```sh
sudo python3 deploy/linux.py publish --approval "$WORK/publication/approval.json" \
  --denylist "$WORK/publication/denylist.txt" --dry-run
# Remove --dry-run only with the applicable owner approval.
```

The command rechecks endpoint rewrites, repository visibility, content/privacy,
public ancestry and the final public ref. A failed or uncertain receipt is
**live but not confirmed synced**; inspect it rather than resend, force push,
push private refs or undo a healthy app.

Private release records use the existing core with a validated native work-root
evidence context. Its owner/main rules and notification deduplication are
unchanged. Generated notifications are text only; automatic router/incident
dispatch is not enabled. Existing Windows pins, Copilot schedules, startup
tasks and native SDK session identity are not portable authorization.
Keep app optimization, recognition improvement, mobile review, job health,
Incident triage and the Suggestion router paused until their Linux host,
admission, identities, paths and receipts are separately commissioned.

Windows removal, Podman/Quadlet conversion, MTU changes, Btrfs tuning, automatic
backup jobs and automation re-enrollment are later work, not hidden side
effects of this adapter.
