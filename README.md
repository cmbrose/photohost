# PhotoHost

A private, local-model photo library with read-only OneDrive ingestion, an
independently scheduled processing worker, and a Svelte/FastAPI browsing app.
The three services share an ownership-enforced SQLite WAL database and
content-addressed storage. Original OneDrive files are never modified.

## Deployment overview

PhotoHost runs in a dedicated `photohost` WSL2 distro and starts explicitly;
the deployment helpers do not install a startup task. The owner can opt in to
[automatic start after a Windows reboot](#automatic-start-after-a-windows-reboot).
Local access is at
`http://localhost/photos`. LAN forwarding, OneDrive sign-in, SigLIP and
GeoNames provisioning require per-installation setup. Keep installation
addresses, hardware inventories and operational evidence outside the repository.
Face recognition requires the explicitly provisioned YuNet and
ArcFace models; their weights use MIT and Apache 2.0 licenses, respectively.

Compose defaults to a 2-core/6-GiB worker and the in-app 4-GiB model budget.
Portable `.tools` and `.venv` directories are local verification tools only,
not the production hosting environment; neither is committed.

For the operator-run native Linux migration adapter, see
[`deploy/LINUX.md`](deploy/LINUX.md). It retains the Windows/WSL path and adds
explicit snapshot adoption, identity-preserving original/preview recovery,
guarded native deployment and desired-state resume. It does not install or
configure the host. Actual Bazzite, SELinux, NVIDIA and systemd qualification
is required on the new machine; native agents and bridges remain paused.

Clicking a named person on People opens the same page as searching `@"Name"`;
if two people share that name, it opens that search page for the selected
person (`#search?person_id=N`). Every photo grid offers date taken and date
added (newest or oldest first), **Last updated**, and **Recently labeled**.
Date taken uses the import date when capture time is unknown. Last updated
includes keep, junk, clear, triage, original status, face and category reviews,
manual person tags, album membership, and changes to displayed photo metadata.
Older edits without a recorded time cannot be reconstructed.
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
4. Start explicitly (nothing starts it for you unless you opt in to
   [automatic start](#automatic-start-after-a-windows-reboot)):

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

   When Docker is not running yet, `start.sh` launches it in a session of its
   own. A daemon left in the `wsl.exe` session that started it is hung up when
   that session closes: it keeps the containers, but its `docker-proxy`
   processes die, so the published port refuses connections even though the
   readiness checks made during the start passed. After `start.sh` returns,
   `Start-PhotoHost.ps1` therefore asks the web container's published port for
   `/photos/api/health` from a new session and fails if it does not answer.
   The remedy is to restart the web container while holding
   `/srv/photohost/deploy.lock`; it does not need a redeploy.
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
   changes after a WSL restart using the owner-only manual forwarding procedure
   below; the startup task warns about stale rules but does not change them.
   For existing mirrored mode, do not change the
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
`-KeepIngress` stops only the application and its workers and leaves the ingress
(and Tailscale) running so people see the maintenance page; finish with
`.\deploy\Start-PhotoHost.ps1 -Maintenance`.

### Automatic start after a Windows reboot

Nothing restarts the app after a Windows reboot unless you opt in. The WSL VM is
gone after a reboot, so the distro, Docker, the originals volume and the LAN
forwarding all have to come back. The opt-in is **one non-elevated scheduled task**
for your own Windows account. LAN forwarding remains manual. Registration is an
owner action, not part of deployment. It is not a SYSTEM task (WSL distros are
per-user, so SYSTEM cannot see `photohost`), and changes no global Windows or WSL
setting: no `.wslconfig`, `wsl.conf` or
systemd, no other distro, no firewall rule and no new forwarding rule. While the
task runs, the WSL VM stays up instead of idling out.

| Task | Runs as | Triggers | Does |
|---|---|---|---|
| `PhotoHost startup` | you, **not elevated**, no time limit | Windows startup (after 1 minute) and your logon | `Start-PhotoHostOnBoot.ps1`: starts the distro, resumes the deployed release, then stays resident so its `wsl.exe` client keeps WSL from idling out |

No elevated process executes WSL or code obtained from WSL. The distro is
user-controlled: validating its output after executing a command there is not a
privilege boundary. `Register-PhotoHostStartup.ps1 -PrepareTo` exports the
deployed Windows helpers as data from a **normal** PowerShell. The elevated
installer copies that bundle to `$env:ProgramData\PhotoHost\startup` (admin-only
write access), without executing it, and registers only a **Limited** task.
Bundle hashes detect inconsistent copies, not trusted code. Keep the bundle
private, review it, and register using the owner-reviewed Windows checkout.
An elevated distro launch would also put Docker in a different mount namespace.

A Startup-folder shortcut only runs at logon, with less control of retries and
lifetime. WSL's `wsl.conf` boot command or systemd can start Linux services only
after something launches the distro, cannot handle the Windows-side volume lookup
or forwarding, and do not replace an attached WSL client for keep-alive. Neither
is configured here. Other distros' configuration and services are untouched.

**What a boot does.** It only resumes what is already deployed. It never syncs,
builds, migrates, recreates containers or switches the API slot (only
`Start-PhotoHost.ps1` does), and `deploy/boot.sh` holds `deploy.lock` for the
whole run.

1. Starts the distro and holds it awake.
2. With external originals storage, resolves the pinned volume with
   `Get-PhotoHostOriginalsPath` (`PhotoHostStorage.ps1`; it waits up to five
   minutes for the volume) and passes its path to `deploy/boot.sh`.
   `ensure_originals_storage` mounts it and checks its marker **before** Docker
   starts. A failure prevents this boot path from starting Docker; already-running
   processes are not stopped.
3. `deploy/boot.sh` runs as root from the immutable release directory. It checks
   the deploy lock, the deployed commit, `.env`, the maintenance latch and
   `pending`, then takes the shared schema lock. **Before cold Docker can restore
   anything**, a native SQLite checker reads the actual database, including its
   WAL, and compares the applied migrations to this release. Missing, inconsistent
   or newer/older migration state, a missing checker or a failed read refuses
   startup. It never migrates or trusts a cached schema marker.
4. Only after that check succeeds does it start `dockerd` in its own session if
   needed. Docker restores the existing `unless-stopped` containers; a second
   check through the deployed image precedes explicit retries. If Docker was
   **already running**, refusal leaves it alone rather than claiming nothing
   was running or attempting an automatic rollback.
5. Warns if LAN forwarding is stale, then probes the published port from a fresh session and
   `http://localhost/photos/api/health`.

Before starting Docker it refuses `boot-hold`, a missing `deploy/boot.sh`, an
interrupted maintenance latch, an interrupted start of the deployed release, or
missing/ambiguous originals storage. A newer staged release is not deployed by
boot. Missing or deliberately stopped containers are detected **after Docker
starts**, unlike the cold schema barrier. Read `boot.log` and use `Start-PhotoHost.ps1`
yourself (with `-Maintenance` when indicated).

Normal deployment builds the checker inside the existing image build, verifies
its host ABI with an in-memory self-test, and stages it under
`/srv/photohost/run/schema-preflight/<commit>/check` with root-only write access.
It reads the artifact from a never-started disposable container, then removes
that container. No Python or sqlite3 CLI is installed on the distro, no package
is installed at boot, and a missing/incompatible native SQLite library refuses
the start. Schema migrations must continue to honor `schema.lock` and `deploy.lock`.

**Register** only after main deploys the corrected startup implementation. Use
`powershell.exe -NoProfile -ExecutionPolicy RemoteSigned` for these owner-run
terminals (process-only policy, no machine policy change; managed policy can
still refuse scripts). First, in a **normal** terminal in this repository, with
PhotoHost already running:

```powershell
$bundle = Read-Host 'New private bundle folder on D: (must not already exist)'
.\deploy\Register-PhotoHostStartup.ps1 -PrepareTo $bundle
```

Then open an **elevated** terminal in the same Windows account
and repository. No WSL process is launched in this second phase:

```powershell
$bundle = Read-Host 'The bundle folder prepared above'
.\deploy\Register-PhotoHostStartup.ps1 -PreparedScripts $bundle -WhatIf
.\deploy\Register-PhotoHostStartup.ps1 -PreparedScripts $bundle
```

The password lets the task run before you log on. It goes only to Task
Scheduler and is never saved by the script (for a Microsoft account, use the
account password, not the PIN). `-AtLogonOnly` stores no password: the task then
runs only while you are logged on, so the app returns after you log on.
`-WhatIf` also lists each script as new, unchanged or updated against the
prepared bundle. Registration, `-ScriptsOnly` and removal refuse a same-named
foreign or modified task by checking the versioned ownership description, exact
action, account SID, and Limited privilege level. They also refuse the retired
`PhotoHost LAN refresh` task rather than replacing, starting or deleting it.
Inspect conflicts manually; do not bypass these checks.

After a deploy that changes the startup helpers or `PhotoHostStorage.ps1`,
prepare a **new bundle in a normal terminal**, then in the elevated terminal run
`.\deploy\Register-PhotoHostStartup.ps1 -PreparedScripts $bundle -ScriptsOnly`.
Stop and start the `PhotoHost startup` task to switch the resident copy.
Remove your prepared bundle after successful installation. A later Linux deploy
is resolved from `deployed-commit` at boot; no boot operation syncs or deploys code.

**Owner check** from a normal PowerShell before relying on it. These start the
real Limited task without rebooting; agents must not run them:

```powershell
Start-ScheduledTask -TaskName 'PhotoHost startup'
Get-ScheduledTaskInfo -TaskName 'PhotoHost startup'
Get-Content "$env:ProgramData\PhotoHost\logs\boot.log" -Tail 50
wsl -l -v
curl.exe -fsS http://localhost/photos/api/health
```

`/srv/photohost/logs/boot.log` in the distro has the script's own log. After a
real restart also check that `http://localhost/photos/api/health` and the LAN
address answer after any needed manual forwarding refresh, that originals are
mounted, and that the first cold-start dockerd has its own session:
`wsl -d photohost -u root --exec bash -c 'ps -o pid,sid,tty -p $(cat /srv/photohost/run/docker.pid)'`
(PID equals SID, TTY is `?`). **Real reboot behavior remains unverified until
the owner tests it**, including pre-logon WSL lifetime, localhost relay, volume
availability and account-password acceptance.

**Manual LAN refresh (owner only).** In a **normal** terminal, read the candidate
NAT address with `wsl -d photohost --exec hostname -I`. Do not invoke WSL from
the elevated terminal or pipe its output into an elevated command. In an
elevated `powershell.exe -NoProfile`, inspect the Windows adapter addresses and
existing rules using only the system's native netsh:

```powershell
$netsh = "$env:SystemRoot\System32\netsh.exe"
& $netsh interface ipv4 show addresses
& $netsh interface portproxy show v4tov4
```

Verify the candidate is inside Windows' WSL NAT subnet, not the host adapter's
address. Identify only the already-existing PhotoHost listen address (the LAN
address, or loopback if configured) on port 80; keep the previous target for
rollback. **If unsure, leave the forwarding unchanged.** Then type the reviewed
addresses yourself; nothing is automatically passed across the privilege boundary:

```powershell
$listen = Read-Host 'Existing PhotoHost listen IPv4 address on port 80'
$nat = Read-Host 'Reviewed WSL NAT IPv4 target'
foreach ($value in @($listen, $nat)) {
    $ip = $null
    if (-not [Net.IPAddress]::TryParse($value, [ref]$ip) -or
        $ip.AddressFamily -ne [Net.Sockets.AddressFamily]::InterNetwork -or
        $ip.ToString() -cne $value) { throw 'A canonical IPv4 address is required' }
}
& $netsh interface portproxy set v4tov4 "listenaddress=$listen" listenport=80 "connectaddress=$nat" connectport=80
if ($LASTEXITCODE -ne 0) { throw 'Forwarding refresh failed' }
& $netsh interface portproxy show v4tov4
```

Repeat only for another existing PhotoHost rule if needed; no firewall or new
rule is needed. Verify the LAN URL from another device. Roll back a manual
forwarding edit with the same command and the recorded previous target.

**Restarts.** Windows *Restart* is a cold boot, so the startup trigger runs. With
Fast Startup on, *Shut down* hibernates the kernel and the next power-on is a
resume: the startup trigger does not run, and the app returns at your logon.
Restart instead, or turn Fast Startup off yourself; these scripts do not change
that global setting. A restart ends the distro abruptly, so containers resume
from a crashed state like after a power loss. If you run `Stop-PhotoHost.ps1`
first, the app deliberately stays stopped until you run `Start-PhotoHost.ps1`.
Reserve this PC's LAN address in your router; the distro NAT address can still
change. Test both Restart and Shut down, not just starting the task by hand.

**Hold and remove.** `wsl -d photohost -u root --exec touch /srv/photohost/boot-hold`
turns automatic start off without elevation (delete the file to turn it back on).
`.\deploy\Unregister-PhotoHostStartup.ps1`, from an elevated PowerShell, removes
the owned task and the script copies it installed and leaves the app, the distro,
WSL, the firewall rule and the port forwarding alone. A running resident task
needs `-StopRunning` (ideally after `Stop-PhotoHost.ps1`); `-RemoveLogs` also
deletes the logs.

**Inert regression checks (no task registration).** Run
`.\deploy\tests\Test-PhotoHostStartup.ps1 -ScratchRoot <existing-private-D-folder>`
in both Windows PowerShell 5.1 and PowerShell 7 with `-NoProfile` and process-only
`-ExecutionPolicy RemoteSigned` where needed. The test runner
stubs all task, process, ACL and networking mutations; it removes its own scratch.
The committed-tree Python gate builds the native checker from its export using
the same pinned offline compiler image as the Dockerfile. That image is part of
the cache key; missing compiler coverage fails rather than skipping the tests.

### Maintenance page

While the API is unavailable, nginx answers `503` instead of a refused
connection or a bare `502`: navigation to `/photos/` gets a branded HTML page with
`Retry-After`, and `/photos/api/`, `/photos/assets/` and `/photos/media/` get a
JSON body of the declared type, whatever the URL suffix or `Accept` header
(`deploy/nginx.conf`, tested in `api/tests/test_maintenance_page.py`). The page's
files live in `deploy/maintenance/public/` and are served from
`/srv/photohost/run/ingress/unavailable`, which `start.sh` refreshes atomically
without recreating ingress. `/photos/_unavailable/?preview` shows the page while
the app is up.

An open tab treats a network error or the `X-PhotoHost-Unavailable` header as one
"down for maintenance" screen (`api/frontend/src/outage.js`, `Unavailable.svelte`).
It retries reads, polls `/photos/api/ready` with backoff, and recovers by itself
without a reload loop; it offers the update banner if the build changed.

Tell people what is happening with
`.\deploy\Set-PhotoHostMaintenance.ps1 -Message 'Moving the library to a larger disk.' -Until (Get-Date).AddHours(2)`
(1 to 200 characters, one line; `-Until` is optional and shown in each viewer's
local time) and remove it with `-Clear`. A notice takes effect at once, needs no
restart, and is cleared at the end of any start that took the app down. Starts
write their own plain notice ("PhotoHost is being updated", "starting", or "The
update did not finish. It is being fixed.") but never replace one you set.

`-Maintenance` keeps the ingress running while writers drain. `start.sh` validates
the new `nginx.conf` with `nginx -t` before touching anything, recreates `web`
only when that file changed or its published port no longer answers (a lost
`docker-proxy`), and otherwise leaves a working ingress untouched. The first release
that adds the maintenance page changes `nginx.conf` and the `web` mounts, so it needs
`-Maintenance` once.

What it covers, by outage and client:

| Outage | Fresh visit | Open tab | Notes |
|---|---|---|---|
| API down, ingress up (stopped or crashed API, `-Maintenance`, `-KeepIngress`) | page (`503`) | one screen, auto-recovers | every origin, including plain-HTTP LAN |
| Ingress or distro stopped | **not covered** | one screen, auto-recovers | nothing inside the distro can answer |
| Distro stopped, browser has visited a secure origin (`localhost`, Tailscale HTTPS) | page, from a service worker | one screen, auto-recovers | no owner message; at `/photos` and `/photos/` |
| Listener accepts but never answers (a stalled forwarder) | not covered without the service worker | bounded probes; "Check now" always re-enables | the service worker serves its own files cache-first and gives up on the network after 12 s |

A service worker needs a secure context, so plain-HTTP LAN
(`http://192.0.2.10/photos`, for example) cannot have one: with the distro stopped that origin
still shows a refused connection on a fresh visit. Its scope is `/photos`, so
unrelated paths on the same origin are untouched, and it reads and prunes only its
own `photohost-unavailable-*` caches. Covering a fresh visit or plain-HTTP LAN while
the distro is stopped needs something answering on the Windows side (a small fallback
server or a changed portproxy). That is a global Windows change, so it is deliberately
not part of this deployment and needs the owner's explicit approval first.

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
before maintenance. In maintenance, writers drain while ingress keeps answering
with the maintenance page, before migration;
the suggestion helper and migrator exclude one another. Unknown DB versions
are always refused. After DDL, recover **forward** with compatible verified
code, not an old API or an automatic live DB restore. For a bad compatible
release, revert on `main` and verify/sync/start the descendant normally. Never
manually change the route or marker. A drain timeout reports incomplete cleanup
without forcing an in-flight write to exit. If a post-switch worker/cleanup
step fails, the marker identifies the serving API; retry the same commit.

### Cooperative app maintenance windows

`deploy\Invoke-PhotoHostWindow.ps1` (PowerShell 7.5+) keeps the operator's
window history under `D:\PhotoHost\work\release-coordination\maintenance`,
not in the app database or Git. It records a plan, hold time, producer
statements, inspections, actual start/end, outcome and explicit release.
No command stops services, authorizes deletion, grants compaction permission
or proves deployment. The existing notice, boot hold, unfinished-start latch,
Start's own graceful drain and release confirmation remain necessary.

Main first runs `enroll` once, from clean `main`, while WSL is already
available **outside any maintenance window**. This explicitly reserves the
private directory via `work-dir.sh`, checks NTFS ownership/ACLs and reparse
points, and binds enrollment to the storage volume GUID and Windows user.
Only `enroll` can initialize. `status` is a Windows-only read of the last
atomically published snapshot; it never obtains a lease, starts WSL, creates
files or substitutes OPEN for an unavailable store. All record updates use
the owner's `Global\PhotoHost-maintenance-<SID>-photohost` mutex, not the
startup task mutex. Abandonment gives the next writer ownership, not a reset:
it validates the last snapshot; incomplete inspections remain pending.

```powershell
$tool = '.\deploy\Invoke-PhotoHostWindow.ps1'
$rev = (git rev-parse HEAD).Trim()
$w = & $tool plan -Release $rev -Data @{scope='app';owner='main';services=@('api','api-green','worker','sync');from='2026-12-01T10:00:00Z';until='2026-12-01T10:30:00Z'} | ConvertFrom-Json
$target = @{Window=$w.id;Release=$rev}
& $tool close @target
& $tool status
# Each producer, after checking actual in-flight work and its launch paths:
& $tool hold @target -Data @{producer='recognition';state='held';detail='Audit finished; no pending child or receipt. Holding future runs for this window.';evidence='D:\PhotoHost\work\recognition-improvement\<evidence>'}
```

Replace example dates, release, services and evidence with real values.
`plan` can extend the fixed producer roster with `additional_producers`, not
remove entries. Gate the **exact final release before `close`**. There is no
verify bypass for main: if the release changes, reconcile, cancel, reopen,
gate the new SHA and plan a new window. Start, Sync and Stop stay operator-only.
`close` denies new grants from the participating code below; it does not stop
in-flight transactions or arbitrary commands.
Use `state='unknown'` to report or revoke a hold when anything is unaccounted
for. The latest entry wins for that producer and window; previous entries are
retained. A new window or release cannot reuse them.

| Producer/entry point | Admission boundary; what its owner must account for |
|---|---|
| App optimization, recognition, mobile review, job health | Operator-held schedules, queued sessions, private experiments, descendants and future invocations outside the named wrappers. |
| Suggestion bridge | Refreshed poll: before HTTP attention through `wake`, native send and `wake_receipt`. Standalone pinned metadata tool: before its one-off through response. Router's independent runs, prepared dispatches, manual sends and late external callbacks still need the router's hold. |
| Incident bridge | Refreshed poll: before `pending` through `claim`, native send and `record-request`. Existing consumer claims, queued diagnoses and separate session work still need a hold; no change of remit. An accepted send is not execution. |
| `Test-PhotoHostTree.ps1`, `Invoke-PhotoHostFeedbackAudit.ps1` | Current wrappers (including `-CheckOnly`) from before the first WSL call through return. Inspect surviving raw Docker jobs, not just Windows PIDs. Fixture harnesses, direct shell builds and older checkouts remain operator-held. |
| Installed boot bundle | Owner inspects actual installed version/keepalive and reboot exposure. A checkout SHA, a task name, and a recent idle sample do not establish coverage. |
| Operators and other sessions | Start/Sync/Stop, maintenance notice, import, provision, release-record/harness, publish, network, storage/move, startup/task registration and direct Docker/WSL paths are operator-held. Obtain scoped holds for other users/worktrees; unknown owners block. |

`status` is a diagnostic snapshot, never admission. The Windows participant
and `close` serialize on the same global mutex. The participant opens the
enrollment file (`Open`, `Read`, share **Read only**: no write/delete/replace),
writes a flushed `job-<id>.json` on D: **before** its first effect, then releases
the mutex but keeps the handle through the last receipt. Status uses
`Read`/`ReadWrite|Delete`. Under closure the drain probe opens the same file
`ReadWrite`/`Read` without writing; a sharing violation means wait. Atomic
publication retries sharing violations only (four 40 ms waits). Busy, missing,
unreadable, malformed or wrong-volume state is not a grant. No WSL lookup,
fallback store, expiry-based clearance or independent maintenance poller.

The `jobs` in status list the holder PID, original caller PID/start time and
last recorded operation. Success retires the obligation; exit, timeout or lost
receipt does not. A poll with its previous job outstanding refuses another
poll (do **not** replay sends). If a handle disappears, identify the caller and
ensure its callback cannot resume. Inspect containers (`photohost-verify-<id>-*`
and `photohost-feedback-<id>` for current runners), processes, durable
claims, native queue and receipts with their owners. During `holding`,
`inspect @target -Data @{purpose='diagnostic'}` can collect runtime evidence
after handle drain but before every producer has checked in. It **cannot**
clear a window. With the responsible producer held and current clear inventory,
main can `reconcile-job @target -Data @{job=...;operation=...;inspection=...;
detail=...;evidence=...}`. Supply the exact operation (`$null` if none); this
archives the obligation and evidence, not an external receipt. Never remove the
file by hand. Uncertain external disposition or unknown future work stays held.

Bridge coverage is **not** activated by deploying a commit. Until the owner
approves refreshing each pinned resident, hold it as unverified. Check the
actual checkout's bridge and `deploy` admission files against the gated tree,
then compare each passive identity tool's `residentAdmission` protocol and
function fingerprint with that tree's offline `bridge-admission.test.mjs`
output. A branch, session ID or updated file alone does not identify loaded
code. Keep pins and opt-ins unchanged. Even a match does not prove a natural
end-to-end receipt.

After **every** producer has recorded a hold, main runs `inspect @target`.
This records an inspection ID *before* running its fixed read-only collector:
serving SHA, service container IDs, raw containers, state and mounts, container
and distro processes (no command arguments), and mount targets/types.
Unexpected active containers, changing inventory/marker or an incomplete
probe block the window. `inspect` does not take the deploy/schema locks and
does not stop API slots, sync or worker. Service containers and their extra
`exec` processes need review even when the probe exits zero. It is a point
observation, not a fence against new commands. Review the saved private log
and producer evidence for anything missed. Missing hold, unverified launcher
version, still-live producer, uncertain receipt or unknown future-launch
coverage means **do not begin**. For a lost inspection process, verify the
exact process/descendants have finished; `reconcile-inspection @target
-Data @{inspection=...;detail=...;evidence=...}` records failure, not success.
Run a new inspection. A later hold also invalidates the previous inspection.

`begin @target -Data @{inspection=...;detail=...;evidence=...}` records
main's actual start once the exact current inspection has been reviewed.
Main then runs the existing maintenance procedure. `end @target -Data
@{outcome='succeeded'|'failed'|'cancelled';detail=...;evidence=...}` records
what actually happened. A cancellation before work starts has no actual
start time. All outcomes leave the hold in place until main checks recovery
and runs `reopen @target -Data @{detail=...;evidence=...}`. Neither the
estimate nor a successful Start releases it automatically. If state is lost
or corrupt, retain it, restore the matching enrollment and snapshot from
trusted private evidence, and reconcile outstanding work; never create a new
OPEN replacement. Distro-off windows are unsupported.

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
permanently lose this app's data, unregister the `photohost` distro. If automatic
start was registered, run `.\deploy\Unregister-PhotoHostStartup.ps1` first. Remove
only its two portproxy entries and its named firewall rule; never reset all
proxies or the firewall.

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
The search applies as you type, shortly after you pause, and when you leave the
box; Return applies it at once. A mention applies once you choose its name from
the suggestions or close its quotes, so a half-typed `@Al` waits. The **×** in
the box clears the text and removes the search. One typing session is one
browser history entry, so Back leaves the search.
Recently labeled stays selected when you edit a search. It uses the newest
current assignment or tag for any selected person, or any visible person when
none is selected. Albums start in their saved order. Word searches start in
Best match order; choosing another sort orders the closest 300 matches across
pages, rather than turning a word search into a timeline of the entire library.
Choose Best match to browse the full ranking again.
Set a start date, an end date, or both on any photo grid. Leave both blank
to see all dates. Search within the current grid to
combine its person, place, category, album, or status filters with the query.
Use **Filters** on Timeline or Search to choose a state or region, then
optionally narrow to a city. Category, album, visibility, and original state
can be selected independently. On phones, Timeline keeps
**Dates**, the current sort order, and **Filters** together below the photo
count. When a date range is applied, it appears beside the count. Timeline and
Search links retain the applied filters and submitted query after reload or when
opened in a new tab.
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

Experiments and other agent-generated data go in `D:\PhotoHost\work`, not on the
distro disk (see AGENTS.md "Environment"). `deploy/work-dir.sh <name>` returns a
directory there and refuses when D: is not mounted. The folder inherits
`D:\PhotoHost`'s owner-only ACL; it can hold database snapshots, so protect it
like the originals.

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
The boot-time resume (`deploy/boot.sh`; see Automatic start after a Windows reboot)
calls the same `ensure_originals_storage` function with the path from
`Get-PhotoHostOriginalsPath`.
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
When the site owner has given recurring approval, the main coordinator publishes
after each healthy, confirmed deployment without asking again. An ordinary
service start does not publish. If publication fails, the release stays live;
report the public mirror as out of sync until the deployed tree is confirmed.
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

The daily GitHub intake thread reads open pull requests and accessible
Dependabot and CodeQL alerts. It compares proposed changes to local `main`
(the histories have different commit IDs), prepares applicable fixes in its own
worktree, and hands them to main like any other release. It does not merge or
close PRs, change alerts, deploy, or publish.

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
