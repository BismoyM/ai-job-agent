# LinkedIn / Naukri Graph — Module Audit & Failure Modes

Audit of the auto-apply pipeline, focused on why **0 applications** have ever
been submitted despite many runs.

## Module map

### `agent.py` — orchestrator
- **Responsibility:** run-lock, invoke every scraper, print summary.
- **Inputs:** env creds, `config/profile.json`, CLI flags (`--dry-run`, `--headless`, ...).
- **Outputs:** rows in `runs`, aggregated console summary.
- **Side effects:** creates a `runs` row (lock), `atexit` marks crashed runs FAILED.
- **Apply threshold:** `MIN_APPLY_SCORE=85` (env-overridable) gates AUTO_APPLY.

### `scrapers/linkedin_scraper.py`
- **Responsibility:** login, search (Easy Apply filter), score, upsert, Easy Apply.
- **Inputs:** creds, cv_path, caps, `run_id`, `dry_run`.
- **Outputs:** `jobs` rows (`application_method` EASY_APPLY/EXTERNAL), `applications` rows.
- **Side effects:** Selenium browser; screenshots to `logs/evidence/`.
- **Apply path:** `attempt_easy_apply()` → SUBMITTED only if confirmation text seen, else UNKNOWN/FAILED.

### `scrapers/naukri_scraper.py`
- **Responsibility:** login, API + detail-page search, score, upsert, 1-click apply.
- **Inputs:** creds, cv_path, caps, `run_id`, `dry_run`.
- **Outputs:** `jobs` rows (`application_method` ONE_CLICK/EXTERNAL/UNKNOWN), `applications` rows.
- **Side effects:** Selenium browser; screenshots.
- **Apply path:** pending-queue (DB) + live-search; `attempt_apply()` clicks `#apply-button`.

### `db/store.py`
- **Responsibility:** SQLite persistence, run-lock, daily limits, append-only `applications`.
- **Key rule:** `applications` is append-only; SUBMITTED written only after confirmation.

### `utils/scorer.py` (DO NOT TOUCH — 72 tests pass)
- Networking/security-first scorer → total, tier, eligibility, decision.

## Failure modes (why 0 apps submitted)

### A — UNKNOWN application_method never resolved  ⟵ primary cause
- 2 ELIGIBLE naukri jobs sit at `application_method=UNKNOWN, application_status=NOT_STARTED`.
- Naukri pending queue *does* pick up `('ONE_CLICK','UNKNOWN')` but passes
  `method="UNKNOWN"` straight into `attempt_apply()`. There the code hunts for
  `#apply-button`; if the page shows "Apply on company site" it returns
  `FAILED/external` and the job is marked INELIGIBLE+FAILED — instead of being
  **classified first** (ONE_CLICK / EXTERNAL / UNAVAILABLE) and only auto-applied
  when truly one-click. UNKNOWN was treated as "try it and see" rather than
  "resolve then decide".

### B — Cisco detail-page retry loop
- Two Cisco URLs (`consulting-engineer-security-cisco-*`) are Tier-1, so on every
  `JOB_TITLES` query the detail page is fetched, times out, and is **retried once**
  (`Tier-1 detail page failed, retrying`). With ~10 search terms this repeats
  dozens of times per run (46 occurrences in the last log), each burning ~15-30s
  → 5+ minutes wasted, starving the apply phase. No per-run URL failure cache.

### C — ELIGIBLE + UNKNOWN jobs cannot apply
- Same rows as (A). They are eligible and worth applying but the method is
  unresolved, so `can_apply` is effectively never satisfiable and they are
  skipped or mis-marked.

### D — Weak submission verification
- Both scrapers infer success from *presence of a confirmation phrase* but the
  Naukri path only waits ~a few short sleeps and does not explicitly look for an
  "Applied" badge or a confirmation-URL change with an 8s budget. Ambiguous
  outcomes should be UNKNOWN (they are), but the positive-signal detection is
  thin, so genuinely-successful applies can be mislabeled UNKNOWN.

### E — No state separation
- `application_status` was overloaded: processing progress (IN_PROGRESS) and the
  application transaction were mixed. There is no `job_state` (pipeline stage)
  column distinct from `application_status` (transaction state). This makes it
  impossible to express "job is ELIGIBLE/QUEUED but application NOT_STARTED"
  cleanly, and to gate `can_apply` on a real pipeline stage.

## Fix strategy (implemented in this branch)

1. Additive schema: `jobs.job_state` (DISCOVERED→ENRICHED→SCORED→ELIGIBLE→QUEUED→DONE)
   + `checkpoints` table. Backfill `job_state` from existing status columns.
2. `utils/state_machine.py`: `JobState` / `AppStatus` / `AppMethod` enums,
   `transition()`, `can_apply()`, `checkpoint()`. Invariants: UNKNOWN != FAILED,
   UNKNOWN != SUBMITTED, never auto-retry UNKNOWN, EXTERNAL = skip-but-keep.
3. `config/profile_answers.yaml`: safe auto-fill answers; risky fields (CTC, visa,
   etc.) forced to MANUAL_REVIEW.
4. Naukri: resolve method before apply; per-run `_failed_urls_this_run` cache
   (2 strikes → MANUAL_REVIEW, skip rest of run); 8s submission verification;
   APPLYING→SUBMITTED/FAILED/UNKNOWN with checkpoints.
5. LinkedIn: pre-apply state guard; APPLYING→terminal with checkpoints;
   "your application was sent" confirmation; window-crash recovery (already present).
6. `db/store.py`: `update_job_state`, `update_app_status`,
   `get_eligible_queued_jobs`, `write_checkpoint`, `get_last_checkpoint`.
