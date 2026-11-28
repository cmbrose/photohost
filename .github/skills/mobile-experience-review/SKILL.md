# Mobile experience review

Use this skill when changing a user-facing screen or reviewing a UI handoff.
Evaluate whether a person can complete the intended task on a phone, not just
whether the page renders or its API is fast.

## Review the real task

1. Read the applicable repository instructions and identify the changed screen,
   its user task, entry point, decision controls, and every legitimate outcome.
2. Prefer an isolated local preview with fixtures and the existing browser
   tooling. Use a 390px-wide phone viewport. Do not write to the live library,
   change real labels, or use production data as test fixtures.
3. Perform the task as a person would, including loading, empty, populated,
   error, and alternate-mode states that apply. Check both the initial view and
   what happens after each answer.
4. For a review queue, enumerate the legitimate answers before testing. Verify
   each is visible and reachable; each must retire the item from the queue or
   be refused with a clear explanation. Answer several items and confirm
   completed items do not reappear.
5. At 390px, confirm the relevant content and primary controls are reachable
   together without unintended horizontal scrolling. For photo review, the
   image and decision controls must both be reachable without scrolling.
   Check overlays, sticky controls, keyboard focus, touch targets, text
   wrapping, and browser safe areas where relevant.
6. Use automated tests as supporting evidence, not a substitute for attempting
   the complete task. If a browser or isolated preview is unavailable, state
   that the mobile interaction was not verified; do not infer success from
   source inspection or a desktop test.

## Report and hand off

Report the tested route/task, viewport, build or commit, states and outcomes
covered, test command/results, and any reproducible issue with concise steps.
Include only local, non-sensitive screenshots or evidence. Never include photos,
face identities, embeddings, credentials, raw logs, or library data.

Separate task-blocking defects from optional polish. Do not make code changes,
open issues, commit, deploy, or modify live data as part of a review-only pass.
Route actionable findings to the current implementation owner. A handoff is not
mobile-reviewed until the person receiving it can see what was exercised and
what remains unverified.
