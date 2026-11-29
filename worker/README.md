# Worker

Run migrations first, then `python -m worker --once` for a bounded stage-first pass
or `python -m worker` for continuous processing. `--retry-failed` resets the
three-attempt retry budget; `--batch-size` limits each stage's batch.
`PHOTOHOST_ROOT`, `--root`, `--db` and `--device cpu|cuda` select storage and compute.
Only one process per store is allowed. `--once` exits nonzero when a stage fails.

Cycle/governor status heartbeats retry only SQLite `BUSY`/`LOCKED` errors, at most
three attempts with 0.1s and 0.2s backoffs. Each attempt retains the existing 5s
database busy timeout (about 15.3s total if every lock wait expires). Exhausted
contention is logged and the status update deferred in continuous mode; the next
heartbeat writes the current status rather than replaying old state or stage work.
`--once` still fails on exhausted heartbeat contention, and other heartbeat errors
still propagate in either mode. Stage transactions, failure counts and retry
budgets are unchanged; this does not retry stage writes or identify a lock holder.
The separate 15s pulse thread continues to log heartbeat failures independently.

The base dependencies and native **libvips with WebP support** are required
for images. HEIC is decoded and oriented by pillow-heif before libvips resampling
and WebP encoding; portable libvips wheels omit HEVC decoders for licensing.
Install `.[ml]` for actual inference. Provision deliberately, before
starting the worker (these commands access the network; under Compose use
`docker compose run --rm provision [python -m worker.provision <component>]`,
since the worker's own network is internal-only):

```
python -m worker.provision siglip
python -m worker.provision faces
python -m worker.provision geonames
```

SigLIP uses `models/siglip.safetensors` (`IMAGE_CHECKPOINT_FILENAME`) and
`models/siglip/tokenizer/`; the API can use the same normalized 768-dimensional
image/text space. Face detection and recognition use YuNet and ArcFace under
`models/faces/`; provisioning verifies their SHA-256 hashes.
GeoNames uses `models/geonames/cities500.txt`, `admin1CodesASCII.txt` and
`countryInfo.txt`. Model selection is frozen by shared constants. Native/model
dependencies missing at runtime produce visible stage errors, not substitute
embeddings. Runtime inference is offline. Provisioning downloads SigLIP from a
pinned Hugging Face commit and the YuNet/ArcFace weights from pinned upstream
commits, verifying every file against SHA-256 digests in `worker/provision.py`;
a mismatch aborts without installing anything. GeoNames changes daily, so it is
size-capped rather than pinned. YuNet weights are
[MIT-licensed](https://github.com/opencv/opencv_zoo/tree/main/models/face_detection_yunet);
ArcFace weights are [Apache 2.0-licensed](https://github.com/onnx/models/tree/main/validated/vision/body_analysis/arcface).
GeoNames data is [CC BY 4.0](https://www.geonames.org/about.html).
Geocoding uses the nearest populated place, resolving GeoNames neighborhood
records to a nearby city in the same county or region. District of Columbia
neighborhoods are grouped under Washington. This remains an approximation, not
a municipal-boundary lookup; the geocoding version refreshes existing results.
Previously geocoded photos can be refreshed from their saved GPS coordinates
even when their original files are unavailable.

With `PHOTOHOST_REQUIRE_ORIGINALS_MARKER=1` the worker exits at startup if
`originals/.photohost-originals` is missing, and a stage that would be skipped for
a missing original first re-checks it: a detached originals store leaves the stage
`running` (eligible again after restart) instead of recording a skip.

Stages compute without an open write transaction, then atomically commit outputs
and stage completion. Thumbnail files are atomically replaced before committing.
Retries use 1-minute, 10-minute and 1-hour deadlines (third failure is exhausted).
On startup, interrupted running stages are eligible again. Labels, thresholds,
model/code/data versions invalidate only dependent stages. User decisions and
face overrides are never modified. Face IDs and existing face-cluster identities
are preserved; changed face detections require an explicit migration.

`stage_runs` keeps only each photo's latest state, so a later success erases an
earlier failure. `stage_outcome_counts` keeps that history as hourly
(`hour`, UTC) counts of terminal attempts per `stage`, `version`, `outcome`
(`done`/`skipped`/`failed`) and failure `category`. For **failed** attempts,
`version` is the first two colon-separated fields (e.g. `group:4`), excluding
model/configuration/dependency suffixes and `:continuation`. Different exact
versions in that family share a failure bucket. **Done and skipped** counts
retain their exact versions; `stage_runs` versions and eligibility are unchanged.
The category is the exception class, with
`IntegrityError:foreign_key|unique|not_null|check`, `OperationalError:locked`,
or `Interrupted` for a running stage failed by startup recovery (using that
row's original version family, not the newly configured version). It stores no
photo IDs or error text. Counts are written in the same transaction as the
`stage_runs` change. For attempts within the recorded, retained window, new
failure increments reconcile with failed attempts grouped by stage/family/category.
They equal current failed rows only before retries overwrite those rows:
repeated failures count again, and later successes never subtract failures.
These are attempt counts, not distinct-photo or cleared-failure counts.
A `group` continuation counts each pass. Hours older than 90 days are pruned.
Migration 020 sums existing failure buckets by family without changing other
outcomes. Recording began with migration 019's worker rollout; earlier failure
history cannot be reconstructed or backfilled from current `stage_runs`.

Categories are scored independently against generic background captions, so a
photo can match multiple categories. An enabled category without a junk reason
matching at the category browsing threshold (0.2) suppresses category-only junk
suggestions, including automatic screenshot junk. Blur and duplicate reasons
still apply. Changing category prompts, enabled state, or junk reason automatically
invalidates classification; existing triage items update as the running worker
reclassifies them using saved image embeddings. No manual keep decision is needed,
and explicit keep/junk decisions remain unchanged.

The photo details category editor creates missing categories with a zero-shot
`a photo of <name>` prompt. The next worker refresh invalidates classification
for existing photos and scores the new category from saved image embeddings;
no model download or training is needed. Human additions/removals are stored
separately and take precedence in category browsing even after reclassification.
The worker retains raw prediction history, not synthetic human confirmations.
See `v_category_training` in [the schema notes](../db-schema.md) for positive and
negative review provenance. Category reviews do not alter keep/junk decisions.

Face grouping matches new faces against named people first. Every face currently labeled
as a named, visible person is an exemplar, including faces moved by individual
corrections, so labeling more varied faces (ages, angles, lighting) improves
recognition of incoming photos. A new face joins that person when its best
exemplar matches above `group.face_similarity` (default .6), beats every other
named person by `group.face_margin` (default .05), and is not closer to a face the
user removed from that person. Ambiguous faces stay unnamed. People that exist only
through split corrections have no cluster to receive new faces. Otherwise, a face
joins the unnamed cluster whose members it matches best on average, if that mean
cosine is at least `group.face_cluster_similarity` (default .35; ArcFace same-person
pairs average about .5, different people stay below about .43). Remaining faces in
the batch are grouped by average linkage at the same threshold. Unnamed clusters
touched by a run are then merged with neighbouring unnamed clusters whose mean
cross-similarity reaches the threshold. Clusters that are named, merged or marked
unknown (any `cluster_person` row), or have suggestion reviews or undo history,
are never merged or reassigned.
`python -m worker.regroup` releases every face in an unowned cluster that has no
per-face correction or suggestion review or undo history, so the running worker
regroups them with current settings.

Independently of photo stages, the worker revisits **existing** unnamed groups
for the People page's **Is this &lt;name&gt;?** dialog. It never writes a label,
changes membership, or creates study assignments. One governed CPU pass visits
at most 32 cluster IDs and one owner's gallery, yielding between groups after
250 ms. A 750 ms SQLite progress-handler budget on the gallery read defers an
over-budget group without publishing partial evidence or advancing past it.
A persisted high-water mark, cursor and 30-second page interval
survive restarts; a completed sweep starts again after one hour. Rechecking old
IDs lets new members and new owner-confirmed references change the ranking.

The pilot uses current explicit picker decisions, explicitly selected faces
and the exact named group preview; it excludes undocumented, study-origin,
undone and imputed group evidence. Every member must agree: the second-best
independent capture family for the same person must reach cosine .35 and
beat the strongest other person or individual verified Unknown by .05. At
least one such rival is required. Capture days linked by duplicates form one
family; group members' own families and undated references cannot supply
positive support. Missing, oversized, mixed, hidden, previously reviewed or
individually edited groups abstain. No partial gallery or group is scored:
the caps are 4,096 current references, 32,768 dated duplicate members per owner
and 16 faces per group. These are review heuristics, not calibrated accuracy.
Set `review.group_replay_v1` to `false` through the settings API to pause both
scoring and presentation, without changing ordinary visual matches or labels.

With `feedback.face_v1` enabled, schema 31 retains each validated replay **answer**,
its algorithm version, group score, offered face, input token and linked undo record.
The browser reports whether it answered from the usual or additional list and
whether it had a decoded crop. An older client can leave the list unknown.
GETs, unused suggestions and visibility are not reviews; a group No is not an
individual stranger label. The private audit reports answered and undone counts
by version, reported list, decision and crop attestation, not a population hit rate.

`python -m worker.train_faces` trains an **experimental**, class-balanced ridge
identity adapter on the existing ArcFace embeddings, not the live matcher. Only
documented individual choices and exact positively named previews can enter its
gallery or evaluation. An inherited group can contribute at most one quarter of
one direct example's raw weight to fitting, only for a person with a direct training
anchor and never against a directly reviewed held-out member of that group.
This conservative weight is an experimental policy, not a measured probability.
Unattributed overrides and known blind/proposal study families are excluded.
Private historical reservations outside the database still must be applied before
an independent evaluation. New report fingerprints include the supervision policy;
old fits and predictions do not change retroactively. Photo details
offers a face picker: tap a face, then a recent person or Unknown to save immediately.
These corrections affect just that face, record a verified label and retain the prior
identity as a rejection (`face_label_rejections`). Choosing that identity again clears
its rejection. Unknowns train all-zero identity targets, never a shared "unknown person";
held-out unknowns measure stranger rejection. Explicit rejected-identity acceptance
is reported with its held-out sample count and must not regress for promotion.
Promotion is blocked when the test split contains no explicitly rejected identities.
Training does not rerun detection, change any labels, regroup faces or
activate a model. Training runs locally with NumPy; no photos or labels leave the
host. Run it inside the dedicated distro's worker container. Artifacts and the
evaluation report stay under `models/face-adapter/<dataset fingerprint>/`.
These files contain private learned identity information; do not commit them.

With schema 10 and `feedback.face_v1` enabled (default), new named matches and
individual face-picker decisions retain separate prediction and correction histories.
No backfill, additional inference, adapter activation or gallery change occurs.
Cosine is similarity, not calibrated confidence; no runner-up exists for a
one-person gallery. A save without the picker's prior-ID context still changes
the effective override, but cannot create a verified label or rejection.
Looking up an old score, opening the picker, an unnamed
match or silence does not count as a review. To collect feedback, open a photo,
tap one face, then select the correct person or Unknown. On a stale-choice error,
reopen the photo first. The offline audit counts picker responses separately
from unspecified clients and counts distinct reviewed faces; these self-selected
edits are not a population test. Group suggestions are a separate feedback path.

To pause collection through the existing settings API, set `feedback.face_v1`
to `false`; set it to `true` to resume. Both writers check it at commit time.
Do not roll the schema backwards or delete evidence. Existing decisions, model
thresholds and stored history remain intact while paused.

Schema 11 adds the **Face check** study (`face_check_v1`) to measure the deployed
baseline's wrong-person rate and collect explicit rejections and Unknown labels.
The eligible population is named faces in active photos whose identity comes only
from automatic cluster membership: no override, verified label, rejection, prior
answer or skip. Faces are ordered by `sha256("face_check_v1:<owner>:<face>")`, a
stable uniform random rank, and the next 10 are assigned. To take part, open
People, choose **Check face matches** (or **Check faces** on the invitation), and
answer from the face crop and photo, shown side by side on phones: **Yes**, **No, someone else** (pick the
person), **No, not anyone named**, **Can't tell**, or **Skip**. Yes and No save a
verified label (plus a rejection of the automatic identity for No), recorded as
`face_check_v1` corrections. Can't tell and Skip leave the label unchanged.
Keyboard users can select a different person, save, then tab from the next
question to its first answer. After any answer, including Skip, that face is
excluded from later checks. A stale or
already-decided face is refused, so the study never overwrites a human decision.
`face_check_events` separately records assignment, page and banner exposure,
banner start and dismissal, responses, skips and batch completion. The People
invitation is dismissible and appears at most once per 20 hours and three times
per 7 days, stays hidden for 14 days after dismissal or 7 days after completing a
batch, and never appears when nothing is eligible. The study changes no model,
threshold, cluster or gallery. Its answers estimate the wrong-person rate only for
the eligible population at the time of sampling. Skips and Can't tell are
reported as non-response, not correct matches. Pause the study by setting
`feedback.face_check_v1` to `false` through the settings API (`true` resumes);
paused, nothing is assigned or answered and recorded evidence is kept.
Failed invitation or page-event recording shows a nonblocking warning; checking
faces remains available, but missing events must not be treated as recorded.

The app's **Help improve** page ranks outstanding work: junk conflicts first to
protect photos, then automatic face-name checks, junk triage and ready duplicate
comparisons. When the latest 50 Face check assignments were routine confirmations within
24 hours and triage is waiting, triage moves ahead of ordinary face checks. This read-only
hint uses a bounded recent event window. Up to ten trailing unanswered routine
assignments do not count as answers or erase an already completed streak.
An interrupted streak, a correction, skip, targeted or stale assignment keeps
the default order. No review queue, sampling rule or answer changes.
Empty tasks disappear, and paused Face check is not recommended.
There is no category-labeling quota: correct categories in photo details when
you notice a mistake. Both face-review modes stop after at most ten faces by
default. **Keep going** prepares at most one more batch when five or fewer
faces remain; uncheck it to stop at the next checkpoint or choose **Finish**
to leave immediately. The queue excludes the current tab's still-held assignments
or offers without marking them answered. Preparation records assignments/offers,
not exposures, labels or completions. A conflicting write rolls back speculative
selection; an unanswered assignment remains eligible on the next visit.
The People invitation retains its existing dismissal
and frequency limits. Duplicate comparisons default to evaluated, unreviewed
pairs, with technical shadow diagnostics collapsed; pending/error evaluations
are not a useful human-review queue. Feedback-only buttons never change junk
decisions; keeping B remains a separate explicit action.

Junk conflicts open a decision-first session of at most ten resolutions, not
another duplicate-labeling queue. Choose **Keep B** to protect the photo or
**Leave B as junk** only when it is unwanted for another reason; the latter
records an explicit junk decision linked to the latest Keep-both review.
It retires that conflict without changing the negative duplicate label or
allowing a duplicate proposal. An unlinked junk decision does not acknowledge
the conflict, and newer Keep-both feedback reopens it. Stale conflict resolutions
are refused instead of overwriting another decision. Completion stops the
session; reviewing more requires an explicit choice.

Duplicate review consumes its loaded queue after each successful answer rather
than refreshing page zero. Repeated Keep-both labels on an unresolved junk conflict
are refused with instructions to use the explicit Keep/Leave-as-junk workflow;
labels alone never resolve a junk decision. The next two pairs' originals are
preloaded into bounded, temporary browser memory (12 MiB per original), released
when they leave the queue or the page closes; originals remain `no-store`.
Phones default to single-image comparison with flip and decision buttons together
in a sticky action bar. Technical summaries load only when expanded.
Schema 16 keeps duplicate keeper lookups group-local and indexes latest junk
decisions; it changes no feedback or photo decisions.

For prospective duplicate studies, schema 24 records the keeper, pair-input digest and keeper
visibility on eligible nonkeeper decisions, before the whole batch changes anything. Match
these fields to a **previously frozen** prediction and the current unreversed decision.
NULL/changed context is not confirmation; the log is neither visual exposure nor approval to
auto-junk. The feedback audit reports recorded context by keeper visibility and decision.

`GET /photos/api/contributions` is an owner-scoped, read-only snapshot of task
counts and rolling seven-day contributions. It creates no study assignments or
exposures. Counts use saved explicit evidence, deduplicated by face, photo,
photo/category or ordered duplicate pair, not clicks or automatic predictions.
Verified labels must still match the current identity; skips, unsure answers
and unspecified-client corrections do not count as checked/corrected faces.
The categories overlap and must not be summed into a total or called accuracy.
`worker.audit_feedback` also records these counts for rolling one- and seven-day
windows plus the previous audit timestamp. Checkpoint/overlap deltas remain the
source for new events since the previous run; rolling totals are not deltas.
Each daily improvement run should reconcile pending work, reassess independent
evaluation readiness and advance training/evaluation when justified. If collection
stalls, diagnose discovery, exposure, abandonment or coverage and improve the
smallest useful in-app path rather than merely requesting more labels. Retire
superseded invitations/queues without deleting evidence; pause completed Face
check collection with its existing flag. Label counts alone never qualify a
model for activation.

The audit report's `daily_progress` makes this policy mechanical. It compares
cumulative, item-deduplicated human evidence with the previous audit
(`since_previous`), reports the Face check step funnel over that window, and
checks predeclared readiness gates (`GATES`): enough decisive answers per Face
check arm for the post-stratified estimate, and enough wrong-identity faces
after `adapter_independent_since` (context; the last exposed adapter holdout)
to warrant checking an isolated adapter split. Audit v6 reports this time filter as
`wrong_identity_faces_since_cutoff`. It cannot verify owner, family or prior-holdout
independence: `independent_wrong_identity_faces` stays unknown and
`independence_verified` is false until a separate split evaluation establishes support.
Without that cutoff the count gate is never met. `verdict` is `baseline`, `progressing`, `too_soon`
(under 20 hours) or `stalled`; `bottleneck` diagnoses `pending_deployment`,
`coverage_nothing_to_ask`, `no_exposure_or_discovery`, `abandonment`,
`invitation_not_acted_on` or `unmeasured_help_improve_usage`.
`required_action.kind` is `advance_evaluation` when a gate is met,
`improve_collection` when stalled, otherwise `continue_collection`. After
acting, record the outcome so the next audit can check follow-through
(`previous_action_unrecorded`):

    python -m worker.audit_feedback --private-root /private --record-outcome RUN_ID \
      --status handed_off|evaluated|blocked|no_safe_change --summary ... --next-action ...

Schema 13 splits new Face check assignments into two arms, alternating toward
the arm with fewer assignments. `uniform` takes the next faces in rank order.
`low_margin` takes the next ranked faces whose margin is below 0: the
cosine to the closest verified exemplar of their automatic person minus the
closest verified exemplar of any other named person. Faces whose automatic person
has no exemplars count as low margin. Each assignment records its arm, margin and
selector (`margin:1`). The UI is unaware of the arm. Because the low-margin arm
drains its stratum first, the uniform arm is no longer uniform over the whole
population. Estimate the overall wrong-person rate by post-stratification:
the low-margin rate weights the low-margin stratum, and uniform-arm answers
with margin at or above 0 weight the remainder, using population stratum sizes
computed offline from a snapshot. Use the margin recorded at assignment, since
margins change as exemplars grow. Set `feedback.face_check_targeted_v1` to
`false` to assign only uniform faces (`true` resumes); this changes no labels.

Selector `margin:2` (2026-11-22) spends more review time where mistakes are:
under `margin:1`, low-margin picks were wrong 18 of 56 times (9 of 16 below
−0.1) and uniform picks 0 of 56. The low-margin arm now takes its stratum
lowest margin first (faces with no exemplar last), and the arms aim for four
low-margin assignments per uniform one, counted over all assignments. Because
margin:2 picks within the stratum are ordered, not random, estimate the stratum
rate by weighting recorded-margin bands by their snapshot sizes, and keep
margin:1 and margin:2 answers apart by `selector`.

Starting with schema 27, ordinary Face check assignments retain the best rival's verified-gallery
cosine and, for a unique winner, its person ID. Neither is sent to the browser. The private audit's
`face_check_winning_rival_outcomes` columns are arm, decisive comparisons, wrong names the rival
would fix, correct names it would spoil, and wrong names it would leave wrong. It compares only
a negative assignment-time margin and a unique rival with a subsequent decisive answer for the
same owner, face and displayed name. Old NULLs, ties, priority picks, skips and uncertainty are not
evidence. These are counts on sampled reviews, not population accuracy or automatic-label authority.

Schema 28 separates label-producing batch **actions** from the **faces** they affected.
`face_batch_label_writes` reports action kind, distinct requests, face writes, distinct faces,
and distinct confirmation requests subsequently undone. These are historical writes, not current
truth, independent labels or new progress to add to `faces_verified`. A group label and an
explicit selection of several faces have different provenance. The existing `feedback.face_v1`
setting gates these receipts, not the underlying user action; no new setting or backfill is needed.

Schema 29 marks the exact decoded crop positively named on a People or suggestion card
with `preview_confirmed=1` on its batch receipt. Other members, automatic bulk selection,
old clients and pre-migration rows have no direct preview attestation. This is not a
blind answer. A suggestion later undone is not current supervision.

Schema 33 records unchanged faces confirmed by editing another face on the
same photo. Each photo edit has one key even when several automatic names or
Unknowns were left unchanged. These are not individual picker clicks, study
answers, or explicit rejections. An explicit edit to a companion supersedes
its photo-context record in the same transaction, even within the same second.
The experimental adapter can use current photo-context labels as training-only:
one photo contributes at most 0.25 raw weight across its selected companions.
Named examples supplement directly supported training identities; contextual
Unknowns supplement directly reviewed background examples, not a shared
identity. Neither supplies validation/test truth or an independent gallery
example. No model is activated by a photo edit.

Schema 14 adds `photos.thumbs_ready_at`, set by the first successful `thumbs`
run and never cleared. The API hides photos without it everywhere, so photos
still being processed never appear. The `faces` stage also waits for `thumbs`.

Schema 15 adds explicit duplicate review labels: exact copy, redundant
near-duplicate, or keep both with a meaningful difference. The labels remain
separate from junk decisions; a deliberate Keep or Junk action is linked to the
duplicate review that prompted it.

Capture days and duplicate groups are kept together across train/validation/test
partitions. A subset of people is excluded entirely from training and the gallery
to measure stranger rejection; the subset expands as needed to provide at least
10 stranger faces in both validation and test. A stricter predeclared support gate
can use `--minimum-holdout-faces 100` (or
`experiment(rows, minimum_holdout_faces=100)` for an isolated dataset).
The allocator expands the same deterministic whole-identity holdout until training
and both known/stranger evaluation populations meet that minimum, or refuses to
fit. The report records the requested minimum. This does not relax separate
rejected-identity or prior-holdout provenance gates; evaluate those before fitting,
and never choose the allocation by recognition results. Hyperparameters and recognition
thresholds are selected on validation only; the selected model is then compared
with the baseline on held-out test photos. The report includes pair recall at a validation-calibrated
0.1% impostor-pair false-match target, wrong-person assignments and stranger
acceptances. A candidate must improve correct recognition without regressing
any safety count or pair metrics to pass the offline gate; passing still does
not activate it. The API verifies faces in previously unowned clusters when they
are named or merged, and individually split faces. Existing owned or hidden
clusters are not treated as verified because they may include automatic assignments.
Historical timestamp-based inferences are retained but excluded from training.
A label stops counting once the face's current person differs. Holdouts
cannot eliminate every correlated photo, so the report is not a guarantee
of future precision. Evaluation currently supports one labeled owner and up to
12,000 faces, with training capped at 200 faces per person and 200 background
unknown faces to limit imbalance.

Optional unnamed-face proposals are evaluated separately from ordinary Face checks. The audit's
`face_proposals_by_model_and_step` separates offers and exposures from human outcomes. Only an
explicitly chosen identity (or verified Unknown) enters `face_labels`; rejecting just the proposed
person contributes a negative, not a stranger label. Keep frozen prediction memberships private
and report this suggestion-conditioned sample separately from blind or random evaluation.

For a **blind paired comparison**, freeze a private frame with exactly one row per eligible face:
`face_id`, `state_sha256` (the fingerprint of the ordered `api.blind_faces.SUBJECTS` columns),
`family`, `provenance`, `baseline`, and `candidates` (`primary` plus any prespecified secondary).
Use a named roster ID or null for each prediction. Supply `owner_id`, `study`, `roster_ids`,
`roster_sha256`, `baseline_model` and `models` at frame level. Score the same crops using matched,
family-disjoint galleries; record snapshot/weight fingerprints and provenance limitations privately.
`python -m worker.evaluate_blind_faces freeze --frame FRAME --output NEW_DIR --seed SEED` samples
disagreements and agreement controls with recorded inclusion probabilities, shuffles presentation,
and separates the prediction-free service manifest from `sealed.json`. Pin the seed before scoring.
`score --study-dir DIR --snapshot CONSISTENT_BACKUP` reports coverage only; `--final` writes the
single paired result after completion (or after expiry with explicit missing-data bounds). Use
only an immutable consistent SQLite backup for scoring, never a live WAL file. Report raw yields,
weights, nonresponse and family limitations; the scorer never promotes a model or writes labels.
When the reviewer explicitly saves a name, the API also verifies that individual face for the library.
Non-name answers never relabel. Neither library receipts nor later library edits are comparison truth.
An owner-requested redo is different: coverage excludes disputed answers while open. After **all**
requested redos close, `score --corrected --study-dir DIR --snapshot CONSISTENT_BACKUP` writes a
separate `corrected-<history SHA256>.json` with effective answers, original report and seal hashes,
and revision counts. “Keep original answer” retains the prior truth; withdrawn or unsure answers
are nonresponses. The original `final.json` is never overwritten. This is a correction to the same
sample and predictions, not independent evidence. Keep its subjects and related families out of fitting.

On the People page, `Is this [name]?` offers visually similar unassigned face
groups for manual review. Confirming assigns the group and records verified
labels; rejecting it hides that group from suggestions for that person.

Duplicate grouping requires
all of pHash distance <=6, cosine >=.96, and local capture dates within 120 seconds.
Duplicate detection does not wait for face detection: missing or failing face
models do not block duplicate bundles in triage. Faces detected later are picked
up by the grouping backlog.

## Same-capture shadow evaluation

The worker independently evaluates at most four existing nonkeeper/actual-keeper
pairs per cycle, respecting the CPU governor. It never uses transitive group
membership, embeddings or face identity as proof of expression equivalence, and
never changes a photo's tier, decision, visibility or purge eligibility.
The existing duplicate grouping and classification are unchanged.

`same-capture:1` compares oriented, full-resolution decoded RGB pixels.
Identical pixels may pass without face inference. Other copies require current,
successful face detection on both images, equal dimensions, matched confident
face boxes (at least 32 pixels), and a bounded global per-channel gain/offset.
Full-resolution residuals, worst 16x16 tile error, peak error and gradient error
must pass strict limits, with tighter face-region limits. No resizing, local
alignment or smoothing can explain away motion or expression changes.
Different profiles, transparency, multiple frames, clipping, oversized originals
(over 24 MP), missing inference or uncertain detail abstain. These intentionally
conservative experimental cutoffs are not calibrated probabilities.

Append-only `duplicate_evaluations` checkpoints include detector version,
face-stage inputs, metrics and reasons. New face-stage results, keeper changes,
or an explicit retry invalidate only the relevant comparison. Interrupted batches
resume without repeating completed pairs. Decode errors remain visible in the
preview and worker heartbeat; **Retry evaluation** queues another attempt without
discarding evidence or feedback. The API's review page is linked from Triage.

## Offline duplicate feedback evaluation

For repeatable provenance triage run `.\deploy\Invoke-PhotoHostFeedbackAudit.ps1`
from Windows under the PhotoHost owner's account. `-CheckOnly` exercises the
same native ACL and offline container mount checks without mounting the live DB
or taking a snapshot. A bare snapshot CLI invocation has no host-issued receipt
and cannot fall back to the old output path. No storage migration is performed.

The existing 0700 `/srv/photohost/run/recognition-improvement` remains the
authority for `run.lock`, `ledger.sqlite`, `context-current.json` and the small
latest scorecard; outcome recording still uses this state mounted at `/private`.
The audit itself takes the lock nonblocking (do not hold it in a second shell).
Each new intent, consistent SQLite snapshot and run report goes under
`D:\PhotoHost\work\recognition-improvement\<run_id>`. Earlier runs stay in place.
The snapshot reads the live DB in one read transaction, so commits during the
copy cannot restart it; on D: it takes about a minute per 500 MB, within a
ten-minute budget. Writers are not blocked, but the WAL is not checkpointed past
that read until the copy ends.
The host verifies the pinned volume, rejects reparse points, and checks the
owner and native DACL (including inherited grants) on the private path, new
directory and a new file inside it. Only the owner, SYSTEM and local Administrators
may be granted access. The writer checks a separate protected, read-only host
receipt, the actual D: mount and directory identity, and the fresh Windows
probe. DrvFS's displayed 0777 mode is not used as evidence of privacy. The
container has no network or writable root, reads the production DB directory
read-only, and never mounts originals or model weights. Never commit audit
outputs. Inspect the prior holdout use, pending work and evaluation gates in
the context and ledger before starting another experiment.

Append-only feedback uses ID checkpoints plus a ten-minute timestamp overlap and
content-hash deduplication. Mutable face state is rescanned and deduplicated, but
changes/deletions between snapshots cannot be recovered; observed states are not
an append-only human action history. Predictions and API requests are never human
truth. Missing tables and provenance gaps are explicit; inventory counts are not
accuracy and cannot qualify a model for promotion. Inspect bounded service logs
separately, retain only sanitized aggregates privately, and record rotation/gaps.
Failed runs retain their intent/snapshot for diagnosis; no artifacts are deleted.

`python -m worker.evaluate_duplicates --db <snapshot.sqlite> --manifest <snapshot.json> --output <evaluation-dir>`
verifies the snapshot SHA-256 from the manifest, opens SQLite read-only, reduces
reviews to the latest decision for each ordered candidate/keeper pair, and emits
Markdown/JSON reports plus an evaluation-only candidate artifact. Keep the
snapshot and report under `/srv/photohost/run/<evaluation>/`; do not use the live
database or production model paths.

Duplicate reviews distinguish **Exact copy**, **Redundant near-duplicate**, and
**Keep both; meaningful difference**. Exact and near-duplicate labels are both
positive examples for the offline duplicate-vs-not-duplicate candidate; their
subtype counts remain separate in the report. Historical binary feedback remains
usable for the binary fit but is reported as an unclassified legacy label, never
reinterpreted as exact versus near.

The duplicate label is feedback only and never changes junk status. A separate
explicit **Keep B** or **Mark B as junk** action records the ordinary human junk
decision; its `junk_decision_log.duplicate_feedback_id` links it to the duplicate
label that prompted the action. The existing grace period and Keep/undo behavior
remain in force.

The report separates detector passes, abstentions, errors and pending reviews.
Its optional ridge-logistic candidate predicts the saved human duplicate label
from the detector class, abstention reason and measured evidence. It chooses
regularization and a conservative threshold on validation only, then reports
held-out confusion and false-positive pair IDs. This is a review-ranking fit,
not an automatic-junk candidate. Capture/duplicate
families connected through either photo, keeper, or existing duplicate group
stay in one deterministic train/validation/test partition. Small or
single-class family splits skip fitting rather than weakening the split.
This supervised feature fit is not neural fine-tuning, does not calibrate the
detector's proposal threshold, is not calibrated confidence, and never
activates or modifies production behavior.
Suggested keepers prefer sharpness, resolution, then capture date. These defaults
are adjustable with `group.*` settings; grouping is owner-isolated.
Each group run assigns at most 128 faces (configurable downward through
`group.face_batch_size`) and changes at most 96 duplicate memberships.
Including new clusters, classification invalidations, and stage bookkeeping,
the write batches remain below 500 rows, plus faces moved by unnamed-cluster merges. Continuations keep the stage version
stale until the backlog is drained. Current group rows also discover unassigned
faces, so an already-current library cannot strand a global face backlog.

CPU and GPU duty cycles default to .8 and .5. The worker samples load between
batches, yields above CPU .7 or GPU .3, and rechecks paused work in one minute.
Unknown GPU utilization yields conservatively. GPU use caps process VRAM and
loads only one inference model at a time. `limits.full_speed_hours` can be a
`"22-06"` local-time window or `{ "start": 22, "end": 6 }`. Local time is the
container's `TZ`, which `deploy\Start-PhotoHost.ps1` sets from the Windows time
zone (`PHOTOHOST_TZ` in `/srv/photohost/app/.env`); without it the worker uses UTC.
The heartbeat remains live during inference via a separate short-lived writer.
Heartbeat-only database failures are logged explicitly with their exceptions.
The CLI defaults to CPU; pass `--device cuda` or set `PHOTOHOST_DEVICE=cuda` for
GPU processing. YuNet detection runs on CPU; a CUDA face stage requires
`CUDAExecutionProvider` for ArcFace recognition. Missing CUDA/cuDNN libraries
are errors, not silent CPU fallback.

Tests generate their own CPU-only local images and inject models only in tests:
`python -m pytest worker/tests`.
For portable Windows validation, install `pyvips-binary` into the app's Python
environment (for example `uv pip install --python .venv\Scripts\python.exe
pyvips-binary`). Its bundled libvips supports WebP; pillow-heif supplies HEVC.
Integration tests
exercise both generated HEIC and oriented JPEG thumbnails, and skip only those
native integration cases when libvips is unavailable. Production Linux uses the
system libvips packages instead.
