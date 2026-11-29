# Photo Hosting Site: Database Schema

Entity-relationship diagram of the shared SQLite schema: 22 tables. Each table's writing service is shown by colour and by the suffix on its name. In `photos` and `sources`, ownership is per column and is noted beside each column.

sync: OneDrive facts and original files worker: computed from image content api: user decisions and configuration owned by column each service writes its own row

100%

```

```

## Reading the diagram

- `PK` primary key, `FK` foreign key, `UK` unique.
- A line ending in a crow's foot is the "many" side. A circle means the row is optional.
- `settings` and `service_status` have no foreign keys.
- In `photos`, the columns marked `generated` are computed by the database and written by no service.
- `vec_photos` and `vec_faces` are sqlite-vec virtual tables keyed by photo and face.

## Combined state is computed, never written

- `photos.visibility`: generated from `decision` and `junk_tier`.
- `photos.library_updated_at` (migration 032) is trigger-owned browsing metadata. Ingest establishes its starting point. Changes to displayed photo metadata, original state or junk tier, keep/junk/clear and category decisions, face assignments, manual person tags and album membership advance it. Routine worker retries, unchanged metadata writes and album reordering do not. Existing photos use the latest recorded import, purge, tier, decision (including clears), review or tag/face timestamp; past album edits, deleted tags and undated edits have no invented history.
- `v_face_person`: person per face from `face_overrides`, then `cluster_person`.
- `face_label_times` (trigger-maintained, migration 012): browsing-only time of the latest face assignment or confirmation, independent of verification/training evidence and feedback experiment switches. Triggers cover worker assignment, cluster naming/merging, overrides and explicit confirmations (including Face check); person-photo sorting uses the latest current face time or manual `photo_people.added_at`. Known historical label/prediction times are retained; unknown historical times remain undated rather than being backfilled as new. Only the named triggers may write this table from service connections.
- `face_labels` (api, migrations 002–003, 005): verified faces and retained historical inferences; face training uses only verified labels that still match the current person, with separate provenance. A verified NULL is an Unknown, not a common identity; it can be individually selected or confirmed in photo context.
- `face_label_rejections` (api, migration 005): previous identities rejected by per-face corrections; reversing a correction clears that identity's rejection. Training uses these negatives in held-out safety checks.
- `photo_face_confirmations` (API, migration 033, no backfill): opt-in prospective provenance for otherwise automatic faces left unchanged during a face edit in the photo viewer. An edit key groups the face writes; the edited face is not its own companion. The named or NULL identity and cluster are historical. The new label and override must match the face and the edited photo. Updating or deleting the label supersedes its active receipt, without turning it into an individual review. Stale photo context never certifies a new sibling.
- `face_named_predictions` / `face_correction_events` (worker / API, migration 010): append-only, prospective evidence. A named-exemplar match records its face model, matcher version, winning and runner-up cosines, thresholds and time. A per-face save records the effective prior identity and its basis, new decision (including explicit Unknown), source, timestamp and a matching prediction when available. Cluster inheritance alone is **not** evidence of an automatic assignment. The picker sends its displayed prior ID; a stale selection is rejected before mutation. Clients that omit it have `unspecified` event provenance. Source is client-reported, not user authentication. Person/cluster IDs in history describe the decision at that time, not live joins after a merge. Per-face event order retains reversals; returning to an earlier identity is not proof of an undo gesture.
- `face_check_events` (API, migration 011): append-only steps of the randomized Face check study (`face_check_v1`). Page `assigned`/`exposed`/`response`/`skipped` rows carry the face, its stable sample rank and the automatic prior identity; `response` rows carry `yes`, `no_other` (with the new person), `no_unknown` or `unsure`. Banner `exposed`/`started`/`dismissed` and page `completed` rows carry no face. Only `response` rows other than `unsure` are human decisions; those also write `face_correction_events` with source `face_check_v1` (migration 011 rebuilds that table to allow the source, preserving rows and append-only triggers). Assignment and exposure are not reviews. Migration 013 adds `arm` (`uniform` or `low_margin`), `margin` and `selector` to `assigned` rows only (a trigger rejects them elsewhere); NULL marks pre-013 assignments.
- `face_suggestion_reviews` (api, migration 004): per-person accept/reject decisions for suggested unknown face groups.
- `photo_people` (api, migration 007): people the user explicitly tagged on a photo, including when a face was not detected. Kept separately from face labels, remains removable if a face is later identified, and is not used for face training.
- `v_photo_person` (migration 007): the unified person-per-photo relation from `v_face_person` plus `photo_people`; used by people filters and `v_people` counts.
- `v_people`, `v_purge_due`, `v_restore_due`.

## Suggestion box (migration 021)

Four separate tables retain owner requests independently of photo labels:
`suggestions` (API-owned identity, generation, owner disposition and read
cursor), `suggestion_events` (append-only owner/agent conversation with
role-guarded actors and immutable request digests), `suggestion_work`
(suggestion-agent-owned assignment/state/next-check/evidence), and
`suggestion_dispatches` (durable external-effect intents, receipts and fenced
router lease). No worker, sync, or browser request may manufacture agent
completion. The new agent role has no library or `service_status` writes.

`v_suggestions` derives effective state. Explicit owner closure/withdrawal wins;
a new generation without work is received; answering a pending question or
adding context to a blocker immediately retires that owner-action queue while
awaiting router processing. Unread compares the latest non-owner event against
the owner's monotonic read cursor. GETs never advance it. Event/assignment
references are generation-checked; duplicate links are validated as same-owner.
Session identities are kept in a private operational registry, not HTTP
responses. No age-based deletion is introduced. See `api/suggestion-router.md`.

## Worker outcome history (migrations 019-020)

`stage_runs` is mutable latest state per photo/stage. The worker writes
`stage_outcome_counts` in the same transaction as each terminal state change,
keyed by `(hour, stage, version, outcome, category)` with an incrementing `count`.
For failures, `version` is the leading two colon-separated fields (for example
`group:4`), not a configuration or dependency digest. Successful and skipped
attempts retain exact versions. Recovery records interrupted attempts under
their original family. Migration 020 coalesces existing failure counts only.
The table contains no photo IDs or raw errors, retains 90 days of UTC hours,
and counts attempts, not distinct photos or resolved failures. It cannot
recover history from before recording started. See [worker outcome semantics](worker/README.md).

## Category review and training provenance (migration 006)

Migration 018 adds `face_check_events.priority` (default 0). A priority assignment
uses 1 with NULL `arm`, `margin` and `selector`; the trigger refuses the flag on
any other event or a study-arm assignment. These privately targeted reviews are
not uniform or low-margin samples. Existing rows and all queue exits are retained.

`photo_labels` remains the worker's current raw model scores. The append-only
`photo_label_predictions` stores each new score with its complete classification
version (classifier, image encoder, prompts and settings digest), label name,
prompt snapshot and prediction time. Pre-migration scores have unknown provenance;
no model version or human confirmation is inferred for them.

The API appends explicit `added` (positive, including confirmation of a suggestion)
or `removed` (negative) events to `photo_label_reviews`, with owner, review time,
label/prompt snapshot, observed score and the prediction ID if available.
`v_photo_labels` applies the latest human decision before the model threshold,
so worker reruns cannot restore removed categories or erase manual additions.
Browsing, photo details and category counts all use this view.

For fine-tuning, `SELECT * FROM v_category_training` yields only the latest
explicit human decision per photo/category, with `target` 1 or 0 and the linked
prediction context. Missing categories are **unreviewed**, not negatives.
Full review and prediction history remains available in the event tables.
Keep photo identities/correlated captures together when creating training and
evaluation partitions; these views do not train or activate a new model.

## Duplicate shadow provenance (migration 008)

`duplicate_evaluations` (worker) is append-only evidence keyed by candidate,
actual keeper, detector version and input revision. It stores outcomes
(`propose`, `abstain`, `error`), reasons, metrics and limits, never junk state.
`v_duplicate_pairs` selects owner-isolated, present-original nonkeeper/keeper
pairs with exactly one current keeper. Face-stage revisions and API-owned
`duplicate_retries` invalidate stale evidence without deleting history.
Migration 016 preserves these pairs but pins keeper lookup after its indexed
group-member lookup, avoiding an owner-wide photo scan per candidate. It also
indexes `junk_decision_log(photo_id,id DESC)` for the latest explicit decision.
It changes no decisions, labels or visibility rules.

`duplicate_feedback` (API) appends reviews tied to the exact evaluation and
owner. Migration 015 adds the distinct `exact_duplicate`,
`redundant_near_duplicate` and `keep_both` labels; the stored binary decision
continues to map the first two to `correct` and `keep_both` to
`false_positive` for detector evaluation. Historical binary-only feedback stays
unclassified as exact versus near. Latest feedback drives current precision;
a negative on a prior evaluation of the same ordered pair continues to veto
proposals until superseded by a newer review of that pair. Neither table participates in
photo visibility, existing junk decisions, duplicate triage or purge views.
Migration 013 adds `candidate_decision` and `keeper_decision` (`junk`, `keep` or
`undecided`), the photos' decisions at review time; NULL marks legacy rows whose
decision context was not recorded. A latest `false_positive` review whose
candidate is still junk is a Keep-both conflict, surfaced for an explicit Keep
but never resolved automatically.
The duplicate label itself never changes photo junk state. A separate explicit
Keep or Junk action is written to `junk_decision_log`; migration 015's
`duplicate_feedback_id` links that human junk decision to its corresponding
duplicate review without conflating the two kinds of feedback.

## Feedback provenance (migration 017)

`junk_decision_log` adds `prior_decision` (`keep`, `junk` or `undecided`, the
photo's decision just before the action) and `score_model_version`, the
classifier version of the photo's latest category predictions, which the
worker writes in the same transaction as the junk score. `reason` still shows
when a near-duplicate or blur rule set the score. `face_suggestion_undo` adds
`created_at` and `undone_at`. NULL marks rows written before migration 017.

## Individual name proposals (migration 022)

`face_proposal_events` is append-only. An `offered` or `exposed` row is not a label.
At most one terminal event per owner and face records the proposed person and model, offer key,
decision, and any chosen person at review time. `yes`, `no_other` and `no_unknown` write a verified
per-face label/override in the same transaction. `not_this_person` writes only an explicit negative;
`unsure` and `skipped` write no identity evidence. These are targeted reviews of previously unnamed faces,
not part of the automatic-name Face check study or an estimate of population accuracy.

`face_blind_events` (migration 023) is the separate append-only comparison record of an
owner/study/opaque item and face. `offered` and `exposed` are not answers. `named` stores the
chosen identity as it existed at review time; `none` is an explicit off-roster answer, and
`not_face` identifies a bad crop/detection. `unsure` and `skipped` are nonresponses. A unique
terminal decision per owner/face prevents repeat reviews across studies. No model predictions
or library identity changes are stored in this table.

Migration 024 records optional duplicate context on a `junk_decision_log` row: the unique
same-owner keeper of that nonkeeper, SHA-256 of the UTF-8 `v_duplicate_pairs.inputs` string
(face-stage versions/states/times and retry watermark), and the keeper's visibility **before**
the whole decision batch. A retry or subsequent keeper change cannot rewrite that evidence.
All three fields are NULL for older rows or where no valid pair existed; no backfill is performed.
This identifies library state, **not** which photos a person saw, why they kept/junked one,
or whether they approved a duplicate match. Only a separate linked pair review establishes that.

Migration 025 adds `face_blind_name_applications`, one immutable receipt per **named** blind answer.
`answer` records an explicit per-face label saved atomically with the new answer; `earlier_names`
records a later owner-requested application of a historical comparison-only answer. Both keep the
prior effective identity for provenance. Neither rewrites the study event or cluster; other blind
outcomes never write a library label. No historical names are applied by the migration.

Migration 026 adds `face_blind_redo_events`. It links one append-only reopen/offer/exposure/exit
history to each eligible original `none` or `unsure` answer. A unique exit retires the correction
even if the reviewer again chooses nobody or is unsure. In this table `skipped` explicitly keeps
the original answer; `invalidated` means the binding no longer holds and the disputed answer is
not scored as truth. No original event, receipt, library label or cluster is changed.

Migration 027 records `rival_cosine` and `rival_person_id` on ordinary Face check assignments:
the highest similarity to verified examples of a different visible person at review selection.
An exact tie across people retains the score but no ID. Pre-migration rows, priority picks and
missing rival evidence retain NULLs. This is not the original group assignment, a displayed
suggestion, or a label. No old scores or identities are reconstructed.

Migration 031 adds `group_replay_answers`, an optional immutable replay-specific
receipt keyed by the original suggestion undo ID. The worker cache may change;
the receipt does not. Undo status comes from the linked review, not a new answer.
No historical answers or exposures are inferred.

Migration 029 adds `preview_confirmed` to batch receipts: at most one explicitly
named preview per group per action. Zero means no attestation, including legacy clients.
There is no historical inference or relabeling during migration.

Migration 030 adds `group_replay_suggestions` (one disposable worker ranking per
cluster) and `group_replay_cursor` (the bounded sweep's last ID, high-water mark
and next deadline). They are not human decisions or training inputs. The API
only reads them, rechecking the version, complete group and owner-scoped gallery
before offering or accepting a replay suggestion. Cached IDs never prevent
person merges or member changes. No backfill or write to existing labels occurs.

Migration 028 adds `face_batch_label_events`: one immutable receipt per verified face label
written by a group-name, group-merge, suggestion-confirmation or explicit face-selection action
while `feedback.face_v1` is enabled. A shared `batch_key` identifies one request, not one
individual review per face. The receipt captures the face, owner, group, chosen person and label
timestamp as written, in the same transaction. Confirmation receipts link to the existing
`face_suggestion_undo` record; undo restores the old state without erasing the original receipt
or creating another confirmation. Historical IDs are not live person/cluster references.
Renaming an already owned group, remapping an existing identity and ordinary individual saves
do not create batch receipts. The migration changes no settings, labels or earlier evidence.