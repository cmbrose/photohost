# Frozen service interface

Read `plan.md` for the full storage and ownership contract. Services import
`connect(role, path=None)`, `transaction(db)`, `utcnow()`, `original_path(hash, ext,
root=None)`, and `thumbnail_path(hash, size, root=None)` from `contracts`.
Paths default to `PHOTOHOST_ROOT` (production `/srv/photohost`). Connections are in
autocommit mode; use `transaction` for every write batch. Rows are sqlite3.Row.
`python -m contracts.migrate` creates and seeds the schema. `connect("migrate")`
is for migrations and test fixtures only. Production services must use their role.

Entrypoints: `python -m sync`, `python -m worker`, `python -m api`.
Sync listens on port 8001, API on port 8000, worker runs a loop.
Each CLI should support `--once` where appropriate. Tests live under each service.
Only sync owns secrets. All services keep a heartbeat in their own service_status row.

The optional local `suggestion_agent` role is not a library worker and has no
`service_status` privilege. It writes only suggestion events, work and dispatch
metadata; the API owns original requests and explicit owner controls. Shared
event inserts are actor-guarded and append-only. See `api/suggestion-router.md`.

Public paths are prefixed `/photos`: SPA `/photos/`, JSON `/photos/api`,
media `/photos/media`. `/photos` redirects to `/photos/`. This intentionally
adapts the plan's root paths for the requested subpath hosting.
FastAPI `app.openapi()` is the canonical generated HTTP contract (not served
over HTTP); persist a snapshot to `api/openapi.json` after implementation.
Internal sync endpoints: POST `/internal/auth/device-code`, GET
`/internal/folders?parent=...` (or `?shared=true`), GET `/internal/shared-folder?url=...`. `PHOTOHOST_CLIENT_ID` configures Entra registration.
`PHOTOHOST_SYNC_URL` defaults to `http://sync:8001`.

Models: constants in contracts/constants.py. ViT-B-16-SigLIP/webli, 768 image
dimensions; YuNet/ArcFace, 512 face dimensions. Model downloads are explicit,
not silent runtime network dependencies. Missing models must be visible errors,
never fake semantic results. Stub models may be injected only in tests.
No GPU or remote network is required for default tests.
The shared checkpoint is `models/siglip.safetensors` (`IMAGE_CHECKPOINT_FILENAME`;
safetensors, never pickle); the verified YuNet and ArcFace weights are under
`models/faces` (`FACE_MODEL_DIRECTORY`). Provisioning pins model revisions and
SHA-256 digests in `worker/provision.py` and refuses mismatched downloads.

All three implementers work only in their assigned directory. Do not edit
shared contracts, fixtures, compose, dependencies or another service. Report any
needed contract/dependency changes to the parent.
