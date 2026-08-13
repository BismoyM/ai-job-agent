# JOB_AGENT_AUDIT.md — Phase 0 Audit (Brutally Honest)

**Audited at:** 2026-08-13
**Repo:** `/Users/bismoy.maharana/Documents/Personal/job_agent/`
**Runtime:** Python 3.9.6, Selenium 4.36, pytest 8.4.2
**Target profile:** SDET, 5+ yrs — Python, pytest, PyATS, Selenium, networking, security/NDR, CI/CD, Docker, REST API

This document audits the pre-hardening state of the agent. Every file was read in full.
The pipeline is mapped per portal:
`SEARCH → VIEW JOB → EXTRACT → SCORE → ELIGIBILITY → APPLY → VERIFY → SAVE`.

---

## 1. Executive summary

The agent is a **thin, optimistic happy-path prototype**. It *looks* complete but is
dangerous in production because it:

1. **Reports applications as successful without any verification** — the biggest defect.
   Both LinkedIn `attempt_easy_apply` and Naukri `attempt_apply` return `True` (or log
   "✅ Applied") on paths where nothing was actually submitted. Naukri **always** claims
   success. This will produce a database full of phantom "applied" records.
2. **Actively automates Indeed applications is avoided, but Indeed is still scored/stored
   with `easy_apply=0`** — acceptable, but there is no explicit `SEARCH_ONLY` marker or
   `MANUAL_REVIEW` state, so the dashboard cannot distinguish it.
3. **Has weak, bypassable deduplication.** Only `(job_id)` uniqueness. Cross-portal dupes,
   URL/param changes, and re-appearance are not handled. `is_already_applied` checks only
   the `applications` table by `job_id`, and `job_id` is derived from a fragile regex.
4. **Has no run lock.** Two cron entries (09:00 and 19:00) plus `--schedule` can trivially
   run concurrently and double-apply.
5. **LinkedIn login result is ignored.** `run()` calls `login(...)` but never checks the
   return value — it will happily "search and apply" while logged out, scraping garbage
   and mis-scoring.
6. **The scorer is a naive keyword counter** with no explainability, no dimension weights,
   and brittle hard-exclusions (e.g. `"junior junior"`).
7. **No daily limits, no rate limiting, no bot-detection handling, no evidence capture,
   no dry-run, no audit mode.**

Verdict: **Not safe to run unattended.** Below is the detailed per-portal mapping.

---

## 2. Per-portal pipeline mapping

Legend: ✅ present & adequate · ⚠️ present but flawed · ❌ missing/broken

### 2.1 LinkedIn (`scrapers/linkedin_scraper.py`)

| Stage | State | Findings |
|---|---|---|
| SEARCH | ⚠️ | Builds URL with `f_AL=true` (Easy Apply) + `f_WT=2` (Remote). But iterates locations `["Remote","India","Worldwide"]` while URL already forces remote — redundant/contradictory. `time.sleep(3)` fixed waits, no `WebDriverWait` on results. Card selectors likely stale. |
| VIEW JOB | ⚠️ | `scrape_job_details` opens each URL. Uses `WebDriverWait` for the title only, then fixed selectors. |
| EXTRACT | ⚠️ | Extracts title/company/location/description/easy_apply. `easy_apply` detection does a fragile double `find_element` that can raise. `posted_date`, `experience`, `employment_type`, `salary` **not extracted**. Description truncated to 3000 chars. |
| SCORE | ⚠️ | Calls naive `score_job`. |
| ELIGIBILITY | ❌ | Only `score < min_score` check (min_score=40). No hard-reject, no review tier, no eligibility status. |
| APPLY | ❌ | **`login()` return value ignored** — applies while possibly logged out. `attempt_easy_apply` walks max 6 steps, uploads CV to *any* file input, clicks Submit/Next/Review by text match. No handling of required questions/radio/dropdowns → will get stuck and silently fail. |
| VERIFY | ❌ | **No verification.** Returns `True` immediately after clicking Submit; never reads a confirmation modal. A click that opens a required-field error still returns success on the next loop's submit attempt. |
| SAVE | ⚠️ | `mark_applied` overwrites job status and appends to `applications`, but only on `success=True`, which is unreliable. No evidence, no attempt_id, no run_id. |

**Critical LinkedIn bugs**
- `run()`: `login(driver, email, password)` result discarded → violates "abort on login failure".
- `attempt_easy_apply` returns `True` before confirming submission.
- Uploading CV into every `input[type=file]` can attach the resume to the wrong field.
- No `daily_limits`, no rate limiting, `max_apply` counter resets each run.

### 2.2 Naukri (`scrapers/naukri_scraper.py`)

| Stage | State | Findings |
|---|---|---|
| SEARCH | ⚠️ | URL `/{slug}-jobs?jobAge=7&remote=1`. Fixed sleeps. `a.title` selector is dated. |
| VIEW JOB | ⚠️ | Opens each URL, waits for title only. |
| EXTRACT | ⚠️ | title/company/location/description. Hardcodes `easy_apply=1` for **every** Naukri job — false assumption. No experience/salary/posted_at. |
| SCORE | ⚠️ | naive scorer. |
| ELIGIBILITY | ❌ | Only `score < min_score`. |
| APPLY | ⚠️ | **Does** check `login()` return and aborts if false (good). But `attempt_apply` clicks any button containing "Apply"/"Submit" then unconditionally logs success. |
| VERIFY | ❌ | **`attempt_apply` always returns `True`.** No confirmation text check. This guarantees false "applied" records. |
| SAVE | ⚠️ | Same as LinkedIn. |

**Critical Naukri bugs**
- `attempt_apply` returns `True` unconditionally → every eligible Naukri job is falsely recorded as applied.
- `easy_apply=1` hardcoded; many Naukri jobs are external/company-site applies.

### 2.3 Indeed (`scrapers/indeed_scraper.py`)

| Stage | State | Findings |
|---|---|---|
| SEARCH | ⚠️ | Uses `requests` + BeautifulSoup against `in.indeed.com`/`www.indeed.com`. Indeed aggressively blocks server-side scraping (Cloudflare / 403 / bot wall) — this will usually return zero cards. |
| VIEW JOB | ❌ | No detail page fetch; only snippet from search card. |
| EXTRACT | ⚠️ | title/company/location/short snippet. Full description never fetched → scoring is starved. |
| SCORE | ⚠️ | naive scorer on snippet. |
| ELIGIBILITY | ❌ | Only `score < min_score`. |
| APPLY | ✅ | Correctly does **not** apply (good). But there is **no explicit `SEARCH_ONLY`/`MANUAL_REVIEW` marker** — stored with `easy_apply=0`, `status='new'`, indistinguishable from an un-applied automatable job. |
| VERIFY | n/a | — |
| SAVE | ⚠️ | Stored like any other job. |

---

## 3. Cross-cutting defects

### 3.1 Data model (`db/store.py`)
- `jobs` table is minimal: `job_id,title,company,location,remote,portal,url,description,relevance_score,easy_apply,discovered_at,status`.
- **Missing** almost everything the task requires: `source_job_id`, `canonical_url`,
  `remote_type`, `experience_required`, `employment_type`, `salary_text`, `skills`,
  `posted_at`, `application_method`, `job_hash`, `match_reasons`, `rejection_reasons`,
  `eligibility_status`, `application_status` (proper states), timestamps for attempt/submit,
  `verification_status`, `last_error`.
- `applications` table is **not immutable/append-only in spirit** — `mark_applied` both
  UPDATEs `jobs.status` and INSERTs; no `attempt_id`, `run_id`, `evidence_path`,
  `confirmation_text`, `submitted_at`.
- No `runs`, `portal_health`, `daily_limits` tables.
- `insert_job` uses `conn.total_changes` to detect inserts — this is **process-wide**, not
  per-statement, so on a fresh connection it works by luck but is fragile.
- Timestamps use `datetime.utcnow().isoformat()` (naive) — inconsistent, and deprecated in
  newer Pythons.

### 3.2 Scoring (`utils/scorer.py`)
- Flat keyword bucket counts; no per-dimension weights, no transparency, no `match_reasons`.
- Hard-exclusion list includes nonsense (`"junior junior"`) and can false-positive
  (`"entry level"` appearing in "entry-level friendly team welcomes seniors" etc.).
- No role-family relevance gate; a "Sales Engineer" mentioning "Python" and "test our
  product" could score > 40.
- `extract_job_id` regex is portal-guessy and collides across portals in the fallback hash.

### 3.3 Orchestration (`agent.py`)
- No run lock, no `--dry-run`, no `--audit`. `--schedule` is a naked `while True` sleep loop.
- Credentials pulled from env and passed positionally; log lines are fine but there is no
  guard against accidentally logging them.
- `MIN_SCORE=40` used as the apply gate → will auto-apply to weak matches.
- LinkedIn `max_apply=20`, Naukri `max_apply=10`, but **no daily cap** across runs; two cron
  runs/day ⇒ up to 60 applications/day with zero verification.

### 3.4 Dedup / safety
- `is_already_applied(job_id)` only; no `job_hash`, no canonical URL, no cross-portal dedup.
- Nothing prevents re-application after: URL param change, portal change, agent restart, or
  the two cron jobs overlapping.

### 3.5 Dashboard (`dashboard.py`)
- Shows `applications` joined to `jobs` and calls them all "Applied ✅" — because the DB has
  no honest state, the dashboard will **display unverified/phantom applies as successes**.
- No Unknown/Manual-review/Portal-health/Errors views.

### 3.6 Ops
- `run_agent.sh` uses `/usr/bin/python3` (system Python) which may **not** have the deps that
  the dev environment has — silent cron failures likely.
- Two cron entries with no locking (see 3.3).
- `logs/evidence/` does not exist; no screenshots ever captured.

---

## 4. Unsafe assumptions (explicit list)

1. "A click on Submit == a submitted application." (Both scrapers.) **False.**
2. "Every Naukri job is 1-click applyable." (`easy_apply=1` hardcoded.) **False.**
3. "Login always succeeds / doesn't matter." (LinkedIn ignores login result.) **Dangerous.**
4. "`job_id` is globally unique and stable." (Regex-derived.) **False across portals.**
5. "One process at a time." (No lock; 2 cron + schedule.) **False.**
6. "Indeed can be scraped server-side with a UA header." **Usually blocked.**
7. "min_score 40 is safe to auto-apply." **Way too low.**
8. "System python3 has the dependencies." (`run_agent.sh`.) **Unverified.**

---

## 5. Remediation plan (implemented in this hardening pass)

| Phase | Fix |
|---|---|
| 1 | Normalized `jobs` schema + `applications` (append-only), `runs`, `portal_health`, `daily_limits`. |
| 2 | Explainable tier-aware scorer: job tier (1–4) × 7 weighted dimensions (total 100), hard-reject rules, eligibility tiers, network/security differentiator boost, manual-QA-not-penalised rule. |
| 3 | `utils/dedup.py`: `(portal,source_job_id)` UNIQUE, canonical-URL normalization, SHA256 `job_hash`, cross-portal + prior-attempt checks. |
| 4 | Strict application state machine; SUBMITTED requires verified confirmation text; UNKNOWN never auto-retried; evidence screenshots to `logs/evidence/`. |
| 5 | LinkedIn rewrite: login verification (abort on fail), session reuse, dedup-before-detail, verified submit, evidence, limits, rate limiting. |
| 6 | Naukri rewrite: login verification/abort, verified confirmation, no blanket success. |
| 7 | Indeed: `application_method=SEARCH_ONLY`, `application_status=MANUAL_REVIEW`, never apply. |
| 8 | `utils/rate_limiter.py`: per-portal delays, session caps, 429/bot handling, backoff w/ jitter, max 3 retries. |
| 9 | Run lock in `agent.py` via `runs` table + stale-run detection + atexit failure marking. |
| 10 | `--dry-run` (no writes to `applications`, prints would-apply summary). |
| 11 | `--audit` (scheduler, DB health, last run, per-portal config, daily limits, CV path). |
| 12 | 5-page Streamlit dashboard that never shows UNKNOWN as ✅. |
| 13 | pytest suite covering scorer, dedup, db, application states, rate limiter. |
| 14 | Updated `requirements.txt`. |

See `JOB_AGENT_ARCHITECTURE.md` for the post-hardening design and
`JOB_AGENT_TEST_REPORT.md` for test results.
