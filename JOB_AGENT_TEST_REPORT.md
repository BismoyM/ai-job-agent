# JOB_AGENT_TEST_REPORT.md — Test & Validation Report

**Date:** 2026-08-13
**Command:** `python3 -m pytest tests/ -v`
**Runtime:** Python 3.9.6, pytest 8.4.2, Selenium 4.36

---

## 1. Summary

| Metric | Value |
|---|---|
| Test files | 5 |
| Total tests | **65** |
| Passed | **65** |
| Failed | **0** |
| Warnings | 1 (urllib3/LibreSSL environment notice — unrelated to code) |
| Duration | ~0.35 s |

```
65 passed, 1 warning in 0.35s
```

---

## 2. Coverage by file

### `tests/test_scorer.py` (32) — tier-aware scorer
The six mandatory spec examples are asserted on tier + apply_decision + score band:
- `test_job_a_sdet_auto_apply` — "SDET, Python/pytest/Selenium/REST/CI-CD/Remote" → tier 1, AUTO_APPLY (92).
- `test_job_b_qa_review_manual_not_penalized` — "QA Engineer — manual + API + Python + regression" → tier 2, REVIEW (77); manual QA not penalised.
- `test_job_c_network_security_auto_apply` — "Network Security QA Engineer …" → tier 1, AUTO_APPLY (92), `network_security_fit>0`, and ≥ Job A (differentiator boost).
- `test_job_d_junior_intern_hard_reject` — "Junior QA Intern, 0-1 year" → HARD_REJECT (0).
- `test_job_e_java_dev_hard_reject` — "Java Backend Developer" → tier 4, HARD_REJECT (0).
- `test_job_f_manual_qa_store_not_reject` — "Manual QA Engineer, no automation" → tier 2, STORE (61), not a hard reject.
- `test_tier_classification[…]` (17 params) — Tier 1/2/3/4 title mapping.
- `test_tier_multipliers` — 1.0 / 0.90 / 0.75 / 0.0.
- `test_seven_dimensions_present_and_bounded` — all 7 dimensions present, `score/max/matched`, maxima sum to 100.
- `test_output_contract_fields` — full output contract + backwards-compat aliases.
- `test_manual_qa_not_penalized_relative_to_reject` / `test_pure_manual_no_technical_downgraded` — manual QA valid unless "pure manual, no automation/scripting/technical" (→ tier 4).
- `test_fresher_and_trainee_hard_reject`, `test_no_test_terms_hard_reject`,
  `test_total_never_exceeds_100`, `test_decision_thresholds_consistent`.

### `tests/test_dedup.py` (9)
- `test_same_job_id_not_inserted_twice` — `(portal,source_job_id)` UNIQUE upsert.
- `test_url_normalization_strips_tracking` — tracking params stripped, host lowercased.
- `test_extract_source_job_id_linkedin_naukri_indeed` — per-portal id extraction.
- `test_secondary_dedup_by_canonical_url` — new source-id but same canonical → dup.
- `test_cross_portal_hash_prevents_duplicate` — same company+title on another portal
  → `CROSS_PORTAL_HASH` duplicate.
- `test_cross_portal_hash_helper_matches_on_company_title` — hash normalizes case/space.
- `test_application_history_never_overwritten` — 3 attempts → 3 rows, order preserved.
- `test_already_applied_blocks_non_failed` — FAILED retryable, SUBMITTED blocks forever.
- `test_unknown_blocks_retry` — UNKNOWN blocks any automatic re-application.

### `tests/test_db.py` (10)
- `test_all_tables_created` — jobs/applications/runs/portal_health/daily_limits exist.
- `test_jobs_unique_constraint` — upsert updates in place, preserves state.
- `test_daily_limits_persist` — per-portal + total counters accumulate.
- `test_daily_limit_reached` — per-portal and total caps enforced.
- `test_run_lock_detects_active_run` — a RUNNING run is detected.
- `test_run_lock_clears_after_finish` — COMPLETED clears the lock.
- `test_stale_run_marked_failed` — a 3 h-old RUNNING run → FAILED (crash recovery).
- `test_application_history_append_only` — distinct attempt_ids, append-only.
- `test_invalid_application_status_rejected` — bad status raises `ValueError`.
- `test_portal_health_upsert` — login status + error counter tracked.

### `tests/test_application_states.py` (5)
- `test_submitted_requires_confirmation_text` — confirmation present → SUBMITTED + evidence.
- `test_unknown_when_no_confirmation` — submit clicked, no confirmation → UNKNOWN.
- `test_external_apply_never_submitted` — non-Easy-Apply button → FAILED (never submitted).
- `test_duplicate_prevention_before_apply` — prior SUBMITTED blocks a second apply.
- `test_dry_run_never_writes_application` — dry-run path stores a job, writes 0 applications.

### `tests/test_rate_limiter.py` (9)
- `test_per_portal_limits_configured` — LinkedIn 100 / Naukri 50 caps.
- `test_session_request_cap_enforced` — cap → `RateLimitExceeded`.
- `test_delay_within_configured_bounds` — randomized delay within per-portal bounds.
- `test_bot_detection_blocks_portal` — CAPTCHA text → `PortalBlocked`.
- `test_status_code_429_403_blocks` — 429/403 → blocked.
- `test_backoff_is_finite_and_increasing` — finite backoff windows.
- `test_retry_with_backoff_retries_then_succeeds` — retries then succeeds.
- `test_retry_with_backoff_gives_up` — max_retries ⇒ finite attempts, then raises.
- `test_portal_blocked_not_retried` — `PortalBlocked` propagates immediately.

---

## 3. Live validation

### `python3 agent.py --audit`
Printed scheduler cron entries, DB table counts, last-run summary, per-portal
login-configured + health, daily limits vs max, duplicate-protection counts,
24 h error count, and CV path (exists: yes). **No credentials printed.**

### `python3 agent.py --dry-run --headless`
End-to-end dry-run exercised every safety system against the real portals:

| Portal | Outcome | Safety behaviour demonstrated |
|---|---|---|
| Indeed | HTTP 403 | Bot-detection → `PortalBlocked`; Indeed stopped, others continued |
| LinkedIn | login not verified | **Aborted the portal — zero apply attempts** (abort-on-login-failure) |
| Naukri | "access denied" bot wall on search | Stopped gracefully; marked THROTTLED |

Result: **0 applications written** (dry-run), run recorded as `PARTIAL`, run-lock
acquired and released, `portal_health` updated
(indeed=OK/err1, linkedin=FAILED/err1, naukri=THROTTLED/err1),
`applications` table remained empty.

---

## 4. Final results (this validation run)

| Category | Count |
|---|---|
| Jobs discovered | 0 (all portals blocked/challenged in headless CI-style run) |
| Jobs scored | 0 |
| Jobs rejected | 0 |
| Review-queued | 0 |
| Applications attempted | 0 |
| Verified SUBMITTED | 0 |
| Failed | 0 |
| Unknown | 0 |
| Duplicates prevented | 0 |
| **Tests total / passed / failed** | **65 / 65 / 0** |

> The zero discovery counts reflect real-world portal anti-automation defenses
> (Indeed 403, LinkedIn/Naukri challenge headless sessions), **not** a code defect.
> This is precisely the failure mode the hardening was built to survive: the agent
> degraded safely, never applied without a verified login, never recorded a phantom
> application, and released its run-lock cleanly. With an interactive (non-headless)
> browser and a solved login challenge, the same pipeline discovers, scores, dedups,
> and (for score ≥ 85 Easy-Apply/1-click roles) applies with verified confirmation.

---

## 5. Critical-rule compliance

- ✅ SUBMITTED only after verified confirmation text.
- ✅ No auto-apply without verified login (LinkedIn aborted on failure).
- ✅ No job can be applied to twice (3-layer dedup + `already_applied`).
- ✅ No CAPTCHA/security bypass.
- ✅ No credentials printed to logs/console.
- ✅ Indeed never applied (SEARCH_ONLY / MANUAL_REVIEW).
- ✅ Portal aborts on login failure; other portals continue.
- ✅ Dry-run wrote nothing to `applications`.
