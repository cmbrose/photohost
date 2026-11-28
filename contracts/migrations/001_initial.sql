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

CREATE VIEW v_face_person AS
SELECT f.id AS face_id, f.photo_id, f.cluster_id,
       CASE WHEN o.face_id IS NOT NULL THEN o.person_id ELSE cp.person_id END AS person_id,
       CASE WHEN o.face_id IS NOT NULL THEN NULL
            WHEN cp.person_id IS NULL THEN f.cluster_id END AS unnamed_cluster_id
FROM faces f
LEFT JOIN face_overrides o ON o.face_id = f.id
LEFT JOIN cluster_person cp ON cp.cluster_id = f.cluster_id;

CREATE VIEW v_people AS
SELECT p.id AS person_id, p.owner_id, p.name, p.cover_face_id, p.hidden,
       NULL AS cluster_id, count(DISTINCT fp.photo_id) AS photo_count
FROM people p LEFT JOIN v_face_person fp ON fp.person_id = p.id
GROUP BY p.id
UNION ALL
SELECT NULL, ph.owner_id, NULL, min(f.id), 0, f.cluster_id,
       count(DISTINCT f.photo_id)
FROM faces f JOIN photos ph ON ph.id = f.photo_id
JOIN v_face_person fp ON fp.face_id = f.id
WHERE fp.unnamed_cluster_id IS NOT NULL
GROUP BY ph.owner_id, f.cluster_id;

CREATE TRIGGER guard_photo_insert BEFORE INSERT ON photos
WHEN photohost_role() = 'sync' AND (
  NEW.width IS NOT NULL OR NEW.height IS NOT NULL OR NEW.orientation IS NOT NULL
  OR NEW.taken_at_local IS NOT NULL OR NEW.taken_at_utc IS NOT NULL
  OR NEW.taken_at_source IS NOT NULL OR NEW.lat IS NOT NULL OR NEW.lon IS NOT NULL
  OR NEW.country IS NOT NULL OR NEW.region IS NOT NULL OR NEW.city IS NOT NULL
  OR NEW.camera_make IS NOT NULL OR NEW.camera_model IS NOT NULL
  OR NEW.phash IS NOT NULL OR NEW.sharpness IS NOT NULL OR NEW.junk_score IS NOT NULL
  OR NEW.junk_reason IS NOT NULL OR NEW.junk_tier IS NOT NULL OR NEW.junk_tiered_at IS NOT NULL
  OR NEW.decision IS NOT NULL OR NEW.decided_at IS NOT NULL)
BEGIN SELECT RAISE(ABORT, 'sync insert contains foreign-owned columns'); END;

CREATE TRIGGER guard_source_insert BEFORE INSERT ON sources
WHEN photohost_role() = 'api' AND (
  NEW.phase IS NOT NULL OR NEW.delta_token IS NOT NULL OR NEW.items_seen <> 0
  OR NEW.last_synced_at IS NOT NULL OR NEW.consecutive_failures <> 0 OR NEW.last_error IS NOT NULL)
BEGIN SELECT RAISE(ABORT, 'api insert contains foreign-owned columns'); END;

CREATE TRIGGER guard_status_insert BEFORE INSERT ON service_status
WHEN photohost_role() <> 'migrate' AND NEW.service <> photohost_role()
BEGIN SELECT RAISE(ABORT, 'foreign service heartbeat'); END;
CREATE TRIGGER guard_status_update BEFORE UPDATE ON service_status
WHEN photohost_role() <> 'migrate' AND (OLD.service <> photohost_role() OR NEW.service <> photohost_role())
BEGIN SELECT RAISE(ABORT, 'foreign service heartbeat'); END;
CREATE TRIGGER guard_status_delete BEFORE DELETE ON service_status
WHEN photohost_role() <> 'migrate' AND OLD.service <> photohost_role()
BEGIN SELECT RAISE(ABORT, 'foreign service heartbeat'); END;

CREATE TRIGGER guard_photo_delete BEFORE DELETE ON photos
WHEN photohost_role() <> 'migrate'
BEGIN SELECT RAISE(ABORT, 'photo identities are permanent'); END;
CREATE TRIGGER guard_source_delete BEFORE DELETE ON sources
WHEN photohost_role() <> 'migrate'
BEGIN SELECT RAISE(ABORT, 'source identities are permanent'); END;
