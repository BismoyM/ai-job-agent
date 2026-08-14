# Job Agent — Graph Workflow Baseline

Captured **before** any changes for the `feature/job-agent-linkedin-naukri-graph` work.
Date: 2026-08-14 (session start)

## Git state

- Base branch: `main` (up to date with `origin/main`)
- HEAD: `e61a833 fix(scorer): evidence-based domain scoring + negation stripping`
- Working branch created from HEAD: `feature/job-agent-linkedin-naukri-graph`
- Pre-existing uncommitted changes (preserved, NOT stashed) carried onto the branch:
  - modified: `agent.py`, `db/store.py`, `scrapers/linkedin_scraper.py`,
    `scrapers/naukri_scraper.py`, `utils/rate_limiter.py`, `utils/scorer.py`
  - untracked helper/debug scripts and docs (unrelated: `debug_naukri_*.py`,
    `HANDOVER.md`, `OPERATOR_PROMPT.md`, `run_focused.py`, `setup_naukri_login.py`,
    `scrapers/dice_scraper.py`, `scrapers/jobicy_scraper.py`, `scrapers/wellfound_scraper.py`)

## Test state

`python3 -m pytest tests/ -q`
- **71 passed, 1 failed** (1 warning)
- Pre-existing failure (NOT a regression, out of scope):
  `tests/test_rate_limiter.py::test_per_portal_limits_configured`
  (expects naukri max_requests == 50 but config is 150)

## Database state (`db/jobs.db`)

Tables: `jobs`, `applications`, `runs`, `portal_health`, `daily_limits`.

`jobs` grouped by portal / eligibility / application_status / method:

| portal | eligibility | app_status | method | count |
|--------|-------------|------------|--------|-------|
| naukri | LOW_SCORE | NOT_STARTED | ONE_CLICK | 100 |
| naukri | LOW_SCORE | NOT_STARTED | UNKNOWN | 60 |
| naukri | HARD_REJECT | NOT_STARTED | ONE_CLICK | 38 |
| naukri | HARD_REJECT | NOT_STARTED | UNKNOWN | 7 |
| naukri | ELIGIBLE | NOT_STARTED | UNKNOWN | 2 |
| naukri | INELIGIBLE | FAILED | EXTERNAL | 1 |
| jobicy | HARD_REJECT | NOT_STARTED | EXTERNAL | 8 |
| arista | HARD_REJECT | MANUAL_REVIEW | EXTERNAL | 3 |
| remoteok | LOW_SCORE | MANUAL_REVIEW | EXTERNAL | 2 |
| weworkremotely | LOW_SCORE | MANUAL_REVIEW | EXTERNAL | 2 |
| juniper | HARD_REJECT | MANUAL_REVIEW | EXTERNAL | 1 |

Key finding: the **2 ELIGIBLE naukri jobs (ids 538, 586) have `application_method=UNKNOWN`**
so the pending queue could never resolve them to a real apply.

`applications` table: 2 rows, both `status=FAILED`.

`runs`: last 8 runs all show `linkedin_applied=0` and `naukri_applied=0`.
**Zero successful applications ever submitted.**

## Schema (jobs — relevant columns, before)

- `application_method TEXT DEFAULT 'EXTERNAL'`  — values seen: EASY_APPLY/ONE_CLICK/EXTERNAL/SEARCH_ONLY/UNKNOWN
- `eligibility_status TEXT DEFAULT 'REVIEW'`
- `application_status TEXT DEFAULT 'NOT_STARTED'`
- No `job_state` column (added in this work).
- No `checkpoints` table (added in this work).
