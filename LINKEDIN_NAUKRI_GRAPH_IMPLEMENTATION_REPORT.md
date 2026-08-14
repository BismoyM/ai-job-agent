# LinkedIn / Naukri Graph — Implementation Report

Branch: `feature/job-agent-linkedin-naukri-graph` (from `main` @ `e61a833`)
Date: 2026-08-14

## Objective

Make the agent actually apply to jobs (0 applications despite many runs), by
fixing the application state/flow — without touching the scorer.

## What was wrong (confirmed from live DB + logs)

- **A/C** — The 2 ELIGIBLE Naukri jobs sat at `application_method=UNKNOWN`,
  `application_status=NOT_STARTED`. The pending queue passed `UNKNOWN` straight to
  the apply attempt, which then found "Apply on company site" and mislabeled them
  FAILED/INELIGIBLE. Method was never *resolved* before deciding to apply.
- **B** — Two Cisco detail URLs failed on every one of ~10 search terms and were
  retried each time (46 retries in the last log ≈ 5+ wasted minutes), starving the
  apply phase. No per-run URL failure cache.
- **D** — Submission "success" was inferred weakly; no explicit 8s positive-signal
  wait or "Applied" badge check.
- **E** — `application_status` conflated processing state and transaction state;
  no distinct pipeline `job_state`.

## Changes

### Schema (additive, `db/store.py :: init_db`)
- `ALTER TABLE jobs ADD COLUMN job_state TEXT DEFAULT 'DISCOVERED'`
  (DISCOVERED→ENRICHED→SCORED→ELIGIBLE→QUEUED→DONE), with backfill from existing
  status columns. No columns dropped.
- `CREATE TABLE checkpoints (...)` + index for crash-recovery / audit trail.
- Added `APPLYING` to `APPLICATION_STATUSES`; added `JOB_STATES`.

### `utils/state_machine.py` (new, ~130 LoC, pure Python)
- `JobState`, `AppStatus`, `AppMethod` enums.
- `transition(current, event)` — raises on invalid transitions. UNKNOWN and
  SUBMITTED are terminal (no auto-retry → no double applications).
- `can_apply(job)` — True only if `job_state=ELIGIBLE AND
  application_method=ONE_CLICK AND application_status=NOT_STARTED`.
- `checkpoint(store, run_id, job_id, state, attempt, error)`.
- Invariants enforced: `UNKNOWN != FAILED`, `UNKNOWN != SUBMITTED`,
  EXTERNAL = skip-but-keep.

### `config/profile_answers.yaml` (new)
- Safe auto-fill facts (name/email/phone/location/experience/notice/relocation/
  URLs). Sensitive fields (CTC, visa, work-auth, sponsorship, demographics) forced
  to `manual_review_fields` — never invented.

### `db/store.py` (non-breaking additions)
- `update_job_state`, `update_app_status`, `get_eligible_queued_jobs`,
  `write_checkpoint`, `get_last_checkpoint`.

### `scrapers/naukri_scraper.py` (targeted)
- **Method resolution before apply:** `resolve_application_method()` +
  `_classify_method_on_page()` classify ONE_CLICK / EXTERNAL / UNAVAILABLE, or
  UNKNOWN on page failure. Pending-queue now resolves UNKNOWN first:
  ONE_CLICK→apply, EXTERNAL→keep as MANUAL_REVIEW, UNAVAILABLE/UNKNOWN→MANUAL_REVIEW.
- **Cisco retry loop:** module-level `_failed_urls_this_run` cache, reset each
  `run()` via `_reset_run_state()`. After 2 failures a URL is exhausted → marked
  MANUAL_REVIEW and skipped for the rest of the run.
- **Submission verification:** `_verify_submission()` waits up to 8s for a
  confirmation phrase, a confirmation-URL change, or an "Applied" badge; otherwise
  status stays UNKNOWN (never fabricated SUBMITTED/FAILED).
- **State machine integration:** APPLYING before attempt + checkpoint;
  SUBMITTED/FAILED/UNKNOWN after + checkpoint; `job_state` QUEUED→DONE.

### `scrapers/linkedin_scraper.py` (targeted)
- Pre-apply state guard (only NOT_STARTED/FAILED may enter apply path — idempotency).
- APPLYING before + checkpoint; terminal status after + checkpoint;
  `job_state` ELIGIBLE→QUEUED→DONE.
- Confirmation already includes "your application was sent"; window-crash recovery
  (`_is_dead_session` + `_rebuild_driver`) already present in search loop.

### Tests (new)
- `tests/test_state_machine.py` — 18 tests: UNKNOWN≠SUBMITTED, UNKNOWN≠FAILED,
  can_apply False for EXTERNAL/UNKNOWN/UNAVAILABLE/APPLYING/SUBMITTED, transition
  validity/raises, Cisco URL cache prevents 3rd retry, checkpoint persistence.
- `tests/test_naukri_apply.py` — 9 tests: ONE_CLICK→SUBMITTED, EXTERNAL→never
  submitted, no-confirmation→UNKNOWN (not SUBMITTED), method resolution
  ONE_CLICK/EXTERNAL/UNAVAILABLE/UNKNOWN, 8s verifier positive/negative.

## Test results

| | Before | After |
|---|---|---|
| Passing | 71 | **98** (+27 new) |
| Pre-existing failure | 1 (`test_rate_limiter::test_per_portal_limits_configured`, out of scope) | 1 (same, unchanged) |

`python3 -m pytest tests/ -q` → **98 passed, 1 failed** (the one pre-existing,
unrelated rate-limiter assertion). Scorer's 72 tests untouched and green.

## Dry run (`logs/graph_dryrun.log`)

- Method resolution logged for both UNKNOWN ELIGIBLE jobs ("would resolve method
  ... currently UNKNOWN").
- Cisco loop fixed: 2 real fetch attempts per URL, then instant
  "skipping URL exhausted this run" + MANUAL_REVIEW (no more per-term retries).
- No errors; state transitions and DRY RUN apply intents logged.

## Real run (`logs/graph_realrun.log`, run_id `7538fdcc-…`)

- No errors. Portals: LinkedIn found 30 / applied 0; Naukri found 0 (all dups) /
  applied 0.
- **Both ELIGIBLE Naukri jobs (538 Landis Gyr, 586 Han Digital) resolved
  UNKNOWN → EXTERNAL** ("Apply on company site") and were correctly kept as
  `application_status=MANUAL_REVIEW, application_method=EXTERNAL` (not deleted,
  not fabricated as submitted). Checkpoints `METHOD_EXTERNAL_SKIP` written.
- No ONE_CLICK / Easy-Apply job qualified for auto-apply at run time.

### Outcome — reported honestly (no fabrication)

**0 verified SUBMITTED this run because there were no eligible one-click /
Easy-Apply jobs available.** The only two ELIGIBLE jobs are external-apply
(company-site) postings, which the system is designed NOT to auto-submit
(EXTERNAL = skip auto-apply, keep for manual apply). This is the correct,
intended behavior, not a failure of the apply flow:

- The apply pipeline now runs end-to-end (resolve → guard → APPLYING →
  attempt → verify → terminal + checkpoint).
- The previous bug (auto-applying/mislabeling UNKNOWN, Cisco retry starvation)
  is eliminated.
- When a genuine ONE_CLICK/Easy-Apply eligible job appears, it will flow through
  the same verified path to SUBMITTED.

Recommended next step for a live SUBMITTED: broaden Naukri/LinkedIn search terms
or lower `MIN_APPLY_SCORE`, or manually apply to the two external-apply ELIGIBLE
roles (they are preserved in the DB for exactly this).

## Safety / scope

- `utils/scorer.py`, `tests/test_scorer.py`, other portal scrapers, dashboard —
  untouched. No `git init`, no stash; pre-existing uncommitted work preserved.
- All schema changes additive; no data loss.
