#!/usr/bin/env python3
"""Targeted LinkedIn Easy Apply for specific eligible jobs that were
misclassified EXTERNAL by the fragile detail-page detector. Validates the
easy_apply-preservation fix. Records SUBMITTED only on LinkedIn's confirmation."""
import os, sys, uuid, logging
from pathlib import Path
from dotenv import load_dotenv

ROOT = Path(__file__).parent
load_dotenv(ROOT / "config" / ".env")

logging.basicConfig(level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    handlers=[logging.StreamHandler(sys.stdout),
              logging.FileHandler(ROOT / "logs" / "targeted_li.log")])
log = logging.getLogger("li-targeted")
for n in ("urllib3", "selenium", "httpx", "httpcore"):
    logging.getLogger(n).setLevel(logging.WARNING)

import db.store as store
import scrapers.linkedin_scraper as L

CV_PATH = os.getenv("CV_PATH", str(Path.home() / "Downloads" / "Bismoy_MaharanaSDET.pdf"))
EMAIL = os.getenv("LINKEDIN_EMAIL", "")
PASSWORD = os.getenv("LINKEDIN_PASSWORD", "")
PORTAL = "linkedin"

def eligible_jobs():
    c = store.get_conn()
    rows = c.execute(
        "SELECT id, source_job_id, canonical_url, title, company, location, description "
        "FROM jobs WHERE portal='linkedin' AND eligibility_status='ELIGIBLE' "
        "AND application_status IN ('NOT_STARTED','FAILED') ORDER BY match_score DESC"
    ).fetchall()
    c.close()
    return rows

def main():
    run_id = str(uuid.uuid4()); store.create_run(run_id)
    jobs = eligible_jobs()
    log.info("=== Targeted LinkedIn apply: %d eligible jobs ===", len(jobs))
    if not jobs:
        log.info("Nothing eligible."); return
    driver = L.build_driver(headless=False)
    submitted = 0
    try:
        if not L.login(driver, EMAIL, PASSWORD):
            log.error("login failed"); return
        for r in jobs:
            jid = r["id"]
            detail = {
                "source_job_id": r["source_job_id"],
                "canonical_url": r["canonical_url"],
                "url": r["canonical_url"],
                "title": r["title"], "company": r["company"] or "",
                "location": r["location"] or "", "description": r["description"] or "",
                "easy_apply": True,
            }
            log.info("→ Applying: %s @ %s", detail["title"][:50], detail["company"][:24])
            store.update_job_application_state(
                jid, application_status="APPLYING",
                application_attempted_at=store.utcnow_iso())
            try:
                status, conf, evidence = L.attempt_easy_apply(driver, detail, CV_PATH)
            except Exception as e:
                log.warning("  error: %s", e); status, conf, evidence = "FAILED", "", None
            if status == "SUBMITTED":
                store.record_application(jid, PORTAL, "SUBMITTED", run_id=run_id,
                    submitted_at=store.utcnow_iso(), evidence_path=evidence,
                    confirmation_text=conf)
                store.update_job_application_state(jid, application_status="SUBMITTED",
                    application_submitted_at=store.utcnow_iso(), verification_status="VERIFIED")
                store.increment_daily(PORTAL)
                submitted += 1
                log.info("  ✅ SUBMITTED (%s)", (conf or "")[:60])
            else:
                store.update_job_application_state(jid, application_status=status)
                log.info("  ✗ %s", status)
    finally:
        try: driver.quit()
        except Exception: pass
    log.info("🏁 Targeted done: %d SUBMITTED / %d attempted", submitted, len(jobs))

if __name__ == "__main__":
    main()
