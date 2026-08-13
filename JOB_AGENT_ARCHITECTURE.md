# JOB_AGENT_ARCHITECTURE.md — Post-Hardening Architecture

**Version:** hardened (2026-08-13)
**Runtime:** Python 3.9+, Selenium 4.x, SQLite (WAL), Streamlit
**Profile:** SDET, 5+ yrs — Python, pytest, PyATS, Selenium, networking, security/NDR, CI/CD, Docker, REST API

---

## 1. High-level flow

```
                         ┌──────────────────────────────┐
                         │           agent.py           │
                         │  run-lock · --dry-run/--audit │
                         └───────────────┬──────────────┘
                                         │  run_id (UUID)
        ┌────────────────────────────────┼────────────────────────────────┐
        ▼                                ▼                                 ▼
 indeed_scraper (SEARCH_ONLY)     linkedin_scraper (EASY_APPLY)     naukri_scraper (ONE_CLICK)
        │                                │                                 │
        │  requests+bs4                  │  Selenium + login verify         │  Selenium + login verify
        ▼                                ▼                                 ▼
     ┌──────────────────────── shared pipeline ────────────────────────────┐
     │ SEARCH → VIEW → EXTRACT → SCORE → ELIGIBILITY → DEDUP → APPLY → VERIFY│
     └──────────────────────────────────┬──────────────────────────────────┘
                                         ▼
                       ┌────────────── db/store.py ───────────────┐
                       │ jobs · applications(append-only) · runs   │
                       │ portal_health · daily_limits              │
                       └───────────────────┬───────────────────────┘
                                           ▼
                                     dashboard.py (5 pages)
```

Cross-cutting utilities: `utils/scorer.py` (explainable scoring),
`utils/dedup.py` (3-layer dedup), `utils/rate_limiter.py` (throttle/backoff).

---

## 2. The canonical pipeline (per portal)

| Stage | Implementation | Safety property |
|---|---|---|
| **SEARCH** | Portal URL with role + remote/experience filters; `RateLimiter.wait()` before each request | Randomized delay; session request cap; 429/403/bot-wall → `PortalBlocked` stops that portal only |
| **VIEW JOB** | `scrape_job_details` with explicit `WebDriverWait` | Bot-wall re-checked on timeout |
| **EXTRACT** | title, company, location, description, experience, remote_type, method | Missing title ⇒ skip |
| **SCORE** | `score_job()` → tier + 7 weighted dimensions, total 0–100 | Fully explainable; `match_reasons`, `skills`, `automation_fit`, `network_security_fit` persisted |
| **ELIGIBILITY** | `ELIGIBLE / REVIEW / LOW_SCORE / HARD_REJECT` + `decision` | Hard-reject gates block intern/fresher/unrelated/no-test-terms |
| **DEDUP** | `is_duplicate()` before detail scrape *and* before apply | `(portal,source_job_id)` UNIQUE + canonical URL + cross-portal hash |
| **APPLY** | Only `decision==AUTO_APPLY` **and** `score≥85` **and** portal-native method; daily/per-run caps; `already_applied()` guard | Indeed never applies; external applies never attempted |
| **VERIFY** | Confirmation text scan → `SUBMITTED`; else `UNKNOWN` | SUBMITTED requires verified text + screenshot evidence |
| **SAVE** | `record_application()` (append-only) + `update_job_application_state()` | UNKNOWN never auto-retried; history immutable |

---

## 3. Data model (`db/store.py`)

### `jobs` (one row per unique job)
`portal, source_job_id, canonical_url, company, title, location, remote_type,
experience_required, employment_type, salary_text, description, skills(JSON),
posted_at, discovered_at, application_method, job_hash, match_score,
automation_fit, network_security_fit,
match_reasons(JSON), rejection_reasons(JSON), eligibility_status,
application_status, application_attempted_at, application_submitted_at,
verification_status, last_error`
— **UNIQUE(portal, source_job_id)**; indexes on `job_hash`, `canonical_url`, `application_status`.

### `applications` (immutable, append-only)
`id, job_id, attempt_id(UUID), portal, status, attempted_at, submitted_at,
evidence_path, confirmation_text, error, run_id`
— never UPDATEd/DELETEd. Every attempt is a new row.

### `runs` (run-lock + reporting)
`run_id(UUID), started_at, ended_at, status(RUNNING/COMPLETED/PARTIAL/FAILED),
lock_acquired, linkedin_found/applied/errors, naukri_found/applied/errors,
indeed_found, total_rejected, total_duplicates_prevented`.

### `portal_health`
`portal, last_checked, login_status, error_count, throttled_until`.

### `daily_limits`
`date(PK), linkedin_applied, naukri_applied, total_applied`.

---

## 4. Enumerations (single source of truth)

- `remote_type` ∈ REMOTE / HYBRID / ONSITE / UNKNOWN
- `application_method` ∈ EASY_APPLY / ONE_CLICK / EXTERNAL / SEARCH_ONLY
- `eligibility_status` ∈ ELIGIBLE / LOW_SCORE / REVIEW / HARD_REJECT
- `application_status` ∈ NOT_STARTED / IN_PROGRESS / SUBMITTED / FAILED / UNKNOWN / MANUAL_REVIEW
- `verification_status` ∈ VERIFIED / UNVERIFIED / FAILED / NA
- `run.status` ∈ RUNNING / COMPLETED / PARTIAL / FAILED

`record_application()` rejects any status outside the allowed set.

---

## 5. Scoring (`utils/scorer.py`) — tier-aware, explainable

The scorer is tailored to the candidate's SDET / network-security-test profile.

**Step 1 — Tier classification** (`classify_tier`):

| Tier | Multiplier | Example titles | role_relevance |
|---|---|---|---|
| 1 | 1.00 | SDET, Software Engineer in Test, QA Automation, Network/Security Test Engineer | 25 |
| 2 | 0.90 | QA Engineer, System/Platform Test Engineer, Manual+Automation QA | 20 |
| 3 | 0.75 | API Test Engineer, Backend/Cloud/Infra QA, DevOps Test Engineer | 15 |
| 4 | 0.00 | Frontend/Java/.NET dev, BA, PM, Data Scientist, ML, pure manual QA | **HARD_REJECT** |

**Step 2 — Seven dimensions summing to 100:**

| Dimension | Max | Signal |
|---|---|---|
| role_relevance | 25 | tier (above) |
| automation_testing_fit | 25 | pytest/selenium/robot/automation (HIGH), regression/api/integration (MED), manual QA (LOW — never negative) |
| networking_security_fit | 15 | tcp/ip, ndr, stix, taxii, pcap, cisco, ios xr, security testing (HIGH) — the candidate's differentiator |
| python_api_linux_fit | 15 | python, pytest, rest api, linux, bash (HIGH); api/rest/docker/ci-cd (MED) |
| experience_seniority | 10 | 5+ yrs → 10; senior/lead → 8; junior/0-1 yr → HARD_REJECT |
| domain_env_fit | 5 | enterprise, security platform, networking, cloud, devops, agile |
| location_work_mode | 5 | remote 5 · hybrid/bengaluru 4 · india 3 |

Keyword pools use weighted hits with **presence floors** (a genuine HIGH signal
earns ≥82% of the dimension) and **tier floors** (a tier-1 role gets automation/
python credit even with sparse keywords). Manual testing is a LOW-value *positive*,
never a penalty — only a *"pure manual, no automation, no scripting, no technical"*
role is downgraded (to tier 4). Missing Java/.NET/mobile/frontend is **not** penalised.

**Normalisation & differentiator bonus:**
- Non-network test roles are scored against their achievable max (networking is
  N/A for them) and capped at 92, so a strong SDET role is not held back for
  lacking a dimension it doesn't need.
- Network/security roles receive a bonus (`min(15, net_score+2)`) so the
  candidate's differentiating background scores highest.
- A `-10` must-have penalty applies if 2+ of {python, testing, automation/API} are absent.

Returns the full contract: `{total, tier, tier_label, eligibility, apply_decision,
dimensions{score,max,matched}, matched_skills, missing_skills, transferable_skills,
why_fits, why_not_fits, rejection_reasons}` plus backwards-compat aliases
`{decision, skills, match_reasons, automation_fit, network_security_fit}` consumed
by the scrapers and persisted to `jobs.automation_fit` / `jobs.network_security_fit`.

**Hard reject** if: tier 4 (unrelated role); intern/fresher/trainee/graduate/0-1 yr;
or the description lacks any of test/qa/quality/automation/sdet/engineer-in-test.

**Decision thresholds:** ≥85 & eligible → AUTO_APPLY · 70–84 → REVIEW ·
60–69 → STORE · <60 or HARD_REJECT → REJECT.

**Calibration (the six spec examples):** A (SDET) → tier1 AUTO_APPLY(92) ·
B (QA + manual/api/python) → tier2 REVIEW(77) · C (Network Security QA) → tier1
AUTO_APPLY(92) · D (Junior QA Intern) → HARD_REJECT(0) · E (Java Backend Dev) →
tier4 HARD_REJECT(0) · F (Manual QA, no automation) → tier2 STORE(61).

---

## 6. Deduplication (`utils/dedup.py`)

1. **Primary** — `(portal, source_job_id)` UNIQUE in the DB.
2. **Secondary** — `canonical_url` after stripping tracking params (`utm_*`, `trk`,
   `refId`, `gclid`, …), lowercasing host, sorting query, dropping fragment.
3. **Tertiary** — `job_hash = SHA256(company+title)` (portal-agnostic) so the **same
   role on a different portal collides** → cross-portal duplicate prevention.

Plus `already_applied()` — any prior application with status ≠ FAILED blocks a new
attempt (URL change, param change, restart, or double-cron cannot cause re-apply).

> Design note: the spec described `job_hash` two different ways. We deliberately hash
> only `company+title` because the stronger safety requirement — *never apply twice
> because a job appeared on another portal* — requires a portal-agnostic hash. The
> portal-scoped identity is still enforced by the `(portal, source_job_id)` UNIQUE key.

---

## 7. Application safety state machine

```
NOT_STARTED ──► IN_PROGRESS ──► SUBMITTED   (verified confirmation text + screenshot)
                     │
                     ├────────► UNKNOWN     (submit attempted, no confirmation)  ⟶ never auto-retried
                     └────────► FAILED      (external apply / error)             ⟶ retry allowed
```

- **SUBMITTED** is written *only* after a confirmation phrase is found
  (LinkedIn: "application submitted"/"applied"; Naukri: "application submitted"/
  "successfully applied"/…). Evidence screenshot saved to
  `logs/evidence/{portal}_{source_id}_{timestamp}.png`.
- **UNKNOWN** blocks future automatic attempts (via `already_applied()`).
- CAPTCHA/OTP are **never bypassed** — the agent waits for a human or aborts.

---

## 8. Rate limiting (`utils/rate_limiter.py`)

- Per-portal randomized delay: LinkedIn 3–8 s, Naukri 2–5 s, Indeed 2–5 s.
- Per-session request cap: LinkedIn 100, Naukri 50, Indeed 40.
- `check_status_code(429/403)` and `check_response_text(bot-signs)` → `PortalBlocked`
  stops that portal, other portals continue.
- `retry_with_backoff()` — exponential backoff with jitter, **max 3 retries**,
  never infinite; `PortalBlocked` propagates immediately (never retried).

---

## 9. Orchestration (`agent.py`)

- **Run-lock**: refuses to start if a `RUNNING` run began < 2 h ago (blocks the two
  daily cron jobs + `--schedule` from overlapping). `atexit` marks a still-RUNNING
  run FAILED on crash; `mark_stale_runs_failed()` recovers orphans on next start.
- **`--dry-run`**: search + score + dedup run normally; the apply step is skipped and
  **nothing is written to `applications`**; prints the would-apply summary.
- **`--audit`**: scheduler, DB health/counts, last run, per-portal login-configured &
  health, daily limits, duplicate protection, 24 h errors, CV path — **never prints
  credentials**.
- **`--schedule`** / **`--stats`** / **`--headless`** retained.

---

## 10. Dashboard (`dashboard.py`) — 5 pages

1. **TODAY** — discovered / eligible / rejected / applied (VERIFIED SUBMITTED only) /
   unknown ⚠ / manual review.
2. **APPLICATIONS** — append-only history, colour-coded (SUBMITTED ✅ green,
   UNKNOWN ⚠ orange, FAILED ❌ red, MANUAL_REVIEW 📋 blue). **UNKNOWN never shown as ✅.**
3. **TOP MATCHES** — score ≥ 70, ordered desc, with three per-job progress bars:
   **Automation Fit** (/25), **Network/Security Fit** (/15), **Overall Score** (/100) —
   so a generic QA match is distinguishable at a glance from a high-value
   SDET / network-security match.
4. **PORTAL HEALTH** — login status, last-run found/applied/errors per portal.
5. **ERRORS** — recent runs + application errors.

---

## 11. Known real-world constraints

- **Indeed** blocks server-side scraping (observed HTTP 403) and prohibits automated
  applies → strictly SEARCH_ONLY / MANUAL_REVIEW.
- **LinkedIn/Naukri** challenge headless automation (CAPTCHA / "access denied"). The
  agent verifies login and **aborts the portal on failure** rather than proceeding
  logged-out — demonstrated in the dry-run.
- `run_agent.sh` should invoke the Python interpreter that actually has the deps.
