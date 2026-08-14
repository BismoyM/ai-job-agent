"""Bulk Naukri apply — target verified applications at >=50% match."""
import logging
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent / "config" / ".env")

from scrapers import naukri_scraper
from db import store
from utils.dedup import normalize_url, compute_job_hash, already_applied
from utils.rate_limiter import RateLimiter, PortalBlocked, RateLimitExceeded
from utils.state_machine import AppStatus, AppMethod, JobState

LOG_DIR = Path(__file__).parent / "logs"
LOG_DIR.mkdir(exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[
        logging.FileHandler(LOG_DIR / "nk_bulk.log"),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger("naukri_bulk")

PROMISING_SQL = """
SELECT id, source_job_id, canonical_url, title, company, match_score, application_method
FROM jobs
WHERE portal='naukri'
  AND application_status='NOT_STARTED'
  AND application_method IN ('ONE_CLICK','UNKNOWN')
  AND (
    lower(COALESCE(title,'')) LIKE '%network%'
    OR lower(COALESCE(title,'')) LIKE '%protocol%'
    OR lower(COALESCE(title,'')) LIKE '%security%'
    OR lower(COALESCE(title,'')) LIKE '%firewall%'
    OR lower(COALESCE(title,'')) LIKE '%sdet%'
    OR lower(COALESCE(title,'')) LIKE '%automation%'
    OR lower(COALESCE(title,'')) LIKE '%test%'
    OR lower(COALESCE(description,'')) LIKE '%network%'
    OR lower(COALESCE(description,'')) LIKE '%protocol%'
    OR lower(COALESCE(description,'')) LIKE '%security%'
    OR lower(COALESCE(description,'')) LIKE '%firewall%'
  )
ORDER BY
  CASE WHEN length(COALESCE(description,'')) = 0 THEN 0 ELSE 1 END,
  CASE
    WHEN lower(COALESCE(title,'')) LIKE '%network%' THEN 0
    WHEN lower(COALESCE(title,'')) LIKE '%protocol%' THEN 1
    WHEN lower(COALESCE(title,'')) LIKE '%security%' THEN 2
    WHEN lower(COALESCE(title,'')) LIKE '%sdet%' THEN 3
    ELSE 4
  END,
  COALESCE(match_score,0) DESC,
  id ASC
LIMIT 120
"""


def _record_attempt(job_id, run_id, status, conf, evidence, reason=None):
    if status == "SUBMITTED":
        store.record_application(
            job_id, "naukri", "SUBMITTED", run_id=run_id,
            submitted_at=store.utcnow_iso(), evidence_path=evidence,
            confirmation_text=conf,
        )
        store.update_job_application_state(
            job_id, application_status="SUBMITTED",
            application_submitted_at=store.utcnow_iso(),
            verification_status="VERIFIED",
        )
        store.update_job_state(job_id, JobState.DONE.value)
        store.write_checkpoint(run_id, job_id, AppStatus.SUBMITTED.value)
        store.increment_daily("naukri")
        return
    store.record_application(
        job_id, "naukri", status, run_id=run_id, evidence_path=evidence,
        error=None if status == "UNKNOWN" else (reason or "apply failed"),
    )
    store.update_job_application_state(
        job_id, application_status=status,
        verification_status="UNVERIFIED" if status == "UNKNOWN" else "FAILED",
        last_error=None if status == "UNKNOWN" else (reason or "apply failed"),
    )
    store.update_job_state(job_id, JobState.DONE.value)
    store.write_checkpoint(run_id, job_id, status)


def refresh_and_apply_existing(email, password, max_apply, min_score, headless=False,
                               daily_portal_max=30, daily_total_max=60):
    conn = store.get_conn()
    rows = conn.execute(PROMISING_SQL).fetchall()
    conn.close()
    logger.info("Focused Naukri DB pass: %d stale/promising candidate(s)", len(rows))
    if not rows or max_apply <= 0:
        return 0, 0, 0

    driver = naukri_scraper.build_driver(headless=headless)
    limiter = RateLimiter("naukri")
    refreshed = applied = errors = external = low = unknown_method = 0
    browser_recoveries = 0
    run_id = f"naukri-focused-{store.utcnow_iso()}"
    try:
        if not naukri_scraper.login(driver, email, password):
            logger.error("Focused Naukri DB pass: login failed")
            return 0, 0, 1

        for row in rows:
            if applied >= max_apply:
                break
            if store.daily_limit_reached("naukri", daily_portal_max, daily_total_max):
                logger.info("Focused Naukri DB pass: daily limit reached")
                break
            job_id = row["id"]
            if already_applied(store, job_id):
                continue
            url = row["canonical_url"]
            if not url:
                continue
            try:
                detail = naukri_scraper.scrape_job_details(driver, url, limiter)
            except (PortalBlocked, RateLimitExceeded) as exc:
                logger.warning("Focused Naukri DB pass stopped: %s", exc)
                break
            except Exception as exc:  # noqa: BLE001
                if naukri_scraper._is_dead_session(exc) and browser_recoveries < 2:
                    browser_recoveries += 1
                    logger.warning(
                        "Focused Naukri DB pass: browser died; rebuilding (%d/2)",
                        browser_recoveries,
                    )
                    driver = naukri_scraper._rebuild_driver(driver, headless)
                    if not naukri_scraper.login(driver, email, password):
                        logger.error("Focused Naukri DB pass: re-login failed")
                        break
                    continue
                errors += 1
                logger.warning("Focused Naukri DB pass detail error for %s: %s", url, exc)
                continue
            if not detail or not detail.get("title"):
                errors += 1
                continue

            source_id = row["source_job_id"]
            canonical = normalize_url(url)
            job_hash = compute_job_hash("naukri", detail["company"], detail["title"])
            job_id, result = naukri_scraper._upsert_scored_naukri_job(
                detail, source_id, canonical, job_hash, "NOT_STARTED"
            )
            refreshed += 1
            logger.info(
                "Focused refresh: score=%s %s/%s method=%s %s @ %s",
                result["total"], result["eligibility"], result["decision"],
                detail.get("method"), detail["title"], detail["company"],
            )

            if result["total"] < min_score or result["decision"] != "AUTO_APPLY":
                low += 1
                continue
            if detail.get("method") == AppMethod.EXTERNAL.value:
                external += 1
                conn = store.get_conn()
                conn.execute(
                    "UPDATE jobs SET application_method='EXTERNAL', "
                    "application_status='MANUAL_REVIEW', "
                    "last_error='external apply (company site)' WHERE id=?",
                    (job_id,),
                )
                conn.commit(); conn.close()
                continue
            if detail.get("method") != AppMethod.ONE_CLICK.value:
                unknown_method += 1
                continue

            detail["source_job_id"] = source_id
            detail["canonical_url"] = canonical
            store.update_job_state(job_id, JobState.QUEUED.value)
            store.update_job_application_state(
                job_id, application_status=AppStatus.APPLYING.value,
                application_attempted_at=store.utcnow_iso(),
            )
            store.write_checkpoint(run_id, job_id, AppStatus.APPLYING.value)
            status, conf, evidence, reason = naukri_scraper.attempt_apply(driver, detail)
            if status == "FAILED" and reason == "external":
                external += 1
                conn = store.get_conn()
                conn.execute(
                    "UPDATE jobs SET application_method='EXTERNAL', "
                    "application_status='MANUAL_REVIEW', "
                    "last_error='external apply (company site)' WHERE id=?",
                    (job_id,),
                )
                conn.commit(); conn.close()
                continue
            _record_attempt(job_id, run_id, status, conf, evidence, reason)
            if status == "SUBMITTED":
                applied += 1
    finally:
        try:
            driver.quit()
        except Exception:
            pass
        logger.info(
            "Focused Naukri DB pass done: refreshed=%d submitted=%d external=%d "
            "low=%d unknown_method=%d errors=%d",
            refreshed, applied, external, low, unknown_method, errors,
        )
    return refreshed, applied, errors


def main():
    store.init_db()
    email = os.getenv("NAUKRI_EMAIL")
    password = os.getenv("NAUKRI_PASSWORD")
    cv = os.path.expanduser("~/Downloads/Bismoy_MaharanaSDET.pdf")
    min_score = float(os.getenv("MIN_APPLY_SCORE", "50"))
    target = 20

    print(f"▶ Naukri bulk apply: target {target}, min_score={min_score}")
    pre_found, pre_applied, pre_errors = refresh_and_apply_existing(
        email, password, target, min_score, headless=False,
        daily_portal_max=30, daily_total_max=60,
    )
    remaining = max(0, target - pre_applied)
    found, applied, errors = naukri_scraper.run(
        email, password, cv,
        max_apply=remaining, min_score=min_score, headless=False,
        daily_portal_max=30, daily_total_max=60,
    )
    found += pre_found
    applied += pre_applied
    errors += pre_errors
    print(f"\n{'='*50}\nNAUKRI: found={found} applied={applied} errors={errors}\n{'='*50}")


if __name__ == "__main__":
    main()
