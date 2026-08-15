#!/usr/bin/env python3
"""Re-verify Naukri UNKNOWN applications against Naukri's own 'Applied' state.

For every job left at application_status='UNKNOWN' (apply was clicked but no
confirmation was captured in-flight), reload the job page and read Naukri's
persistent 'Applied' badge. If Naukri itself shows the job as Applied, that is
authoritative confirmation → mark SUBMITTED/VERIFIED. Otherwise leave UNKNOWN.

This never fabricates a submission: it only trusts Naukri's own Applied badge.
"""
import os
import time
import logging

_ENV = os.path.join(os.path.dirname(__file__), "config", ".env")
if os.path.exists(_ENV):
    for _l in open(_ENV):
        _l = _l.strip()
        if _l and not _l.startswith("#") and "=" in _l:
            k, v = _l.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())

import db.store as store
import scrapers.naukri_scraper as nk
from utils.state_machine import JobState

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("naukri_reverify")
PORTAL = "naukri"


def _unknown_rows():
    c = store.get_conn()
    rows = c.execute(
        "SELECT id, source_job_id, canonical_url, title, company FROM jobs "
        "WHERE portal=? AND application_status='UNKNOWN' ORDER BY id", (PORTAL,)
    ).fetchall()
    c.close()
    return rows


def run(headless: bool = False):
    driver = nk.build_driver(headless=headless)
    if not nk.login(driver, os.getenv("NAUKRI_EMAIL", ""), os.getenv("NAUKRI_PASSWORD", "")):
        logger.error("login not verified — aborting")
        driver.quit()
        return 0, 0
    rows = _unknown_rows()
    logger.info("Re-verifying %d UNKNOWN Naukri jobs against Applied badge...", len(rows))
    confirmed, still_unknown = 0, 0
    for jid, sid, url, title, company in rows:
        target = url or f"https://www.naukri.com/job-listings-{sid}"
        try:
            driver.get(target)
            time.sleep(2.5)
            applied = nk._applied_badge_present(driver)
        except Exception as e:  # noqa: BLE001
            logger.warning("  reload failed for #%s: %s", jid, e)
            still_unknown += 1
            continue
        if applied:
            evidence = nk._capture_evidence(driver, sid)
            store.record_application(jid, PORTAL, "SUBMITTED",
                                     submitted_at=store.utcnow_iso(),
                                     evidence_path=evidence,
                                     confirmation_text="applied (verified via Applied badge)")
            store.update_job_application_state(
                jid, application_status="SUBMITTED",
                application_submitted_at=store.utcnow_iso(),
                verification_status="VERIFIED")
            store.update_job_state(jid, JobState.DONE.value)
            confirmed += 1
            logger.info("  ✅ CONFIRMED applied: %s @ %s", title, company)
        else:
            still_unknown += 1
            logger.info("  … still no Applied badge: %s @ %s", title, company)
    logger.info("🏁 re-verify done: confirmed=%d still_unknown=%d", confirmed, still_unknown)
    driver.quit()
    return confirmed, still_unknown


if __name__ == "__main__":
    run()
