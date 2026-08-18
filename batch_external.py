#!/usr/bin/env python3
"""Batch external-apply runner: process eligible EXTERNAL (company-site) jobs.

Logs into Naukri once, iterates the eligible external queue (excluding Akamai /
skip-list), follows each 'Apply on company site' link, and best-effort applies.
Records SUBMITTED only on the external site's own confirmation; otherwise saves
the resolved apply URL to jobs.last_error for one-click manual finishing.
"""
import os, sys, time, logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
for n in ("urllib3", "selenium", "httpx", "httpcore"):
    logging.getLogger(n).setLevel(logging.WARNING)
log = logging.getLogger("extbatch")

import naukri_langgraph as A
from scrapers import naukri_scraper as nk
import db.store as store
import external_apply as ext

CV = os.getenv("CV_PATH", "")
LIMIT = int(os.getenv("EXT_LIMIT", "0")) or (int(sys.argv[1]) if len(sys.argv) > 1 else 25)


def queue():
    c = store.get_conn()
    rows = c.execute(
        "SELECT id FROM jobs WHERE portal='naukri' AND application_method='EXTERNAL' "
        "AND application_status IN ('NOT_STARTED','MANUAL_REVIEW') "
        "AND eligibility_status='ELIGIBLE' "
        "AND lower(company) NOT LIKE '%akamai%' "
        "AND COALESCE(last_error,'') NOT LIKE 'external attempted%' "
        "ORDER BY match_score DESC").fetchall()
    c.close()
    return [r[0] for r in rows][:LIMIT]


def main():
    ids = queue()
    log.info("external batch: %d jobs to process (CV=%s)", len(ids), bool(CV))
    nk._reset_run_state()
    d = nk.build_driver(headless=False)
    assert nk.login(d, os.getenv("NAUKRI_EMAIL", ""), os.getenv("NAUKRI_PASSWORD", "")), "login failed"
    log.info("Naukri login OK")

    submitted = 0
    for i, jid in enumerate(ids, 1):
        det = A._job_detail(jid)
        if not det:
            continue
        log.info("[%d/%d] #%s %s @ %s", i, len(ids), jid, det["title"][:40], det["company"][:24])
        try:
            d.get(det["canonical_url"] or det["url"]); time.sleep(2.5)
        except Exception as e:
            log.info("  nav fail: %s", e); continue
        try:
            status, conf, ev, url = ext.attempt_external_apply(
                d, det, CV, capture_evidence=nk._capture_evidence)
        except Exception as e:
            log.info("  handler crash: %s", e)
            status, conf, ev, url = "MANUAL_REVIEW", "", None, ""
        if status == "SUBMITTED":
            store.record_application(jid, "naukri", "SUBMITTED", submitted_at=store.utcnow_iso(),
                                     evidence_path=ev, confirmation_text=conf)
            store.update_job_application_state(jid, application_status="SUBMITTED",
                application_submitted_at=store.utcnow_iso(), verification_status="VERIFIED")
            store.update_job_state(jid, "DONE")
            submitted += 1
            log.info("  ✅ SUBMITTED (%d total): %s", submitted, det["title"][:40])
        else:
            note = (f"external attempted; apply at: {url}" if url else "external attempted")[:250]
            c = store.get_conn()
            c.execute("UPDATE jobs SET application_status='MANUAL_REVIEW', last_error=? WHERE id=?",
                      (note, jid))
            c.commit(); c.close()
            log.info("  → MANUAL_REVIEW (%s)", (url or "")[:60])
        # brief pause between sites to be polite / avoid rate limits
        time.sleep(3)

    log.info("🏁 external batch done: %d SUBMITTED / %d processed", submitted, len(ids))
    try:
        d.quit()
    except Exception:
        pass


if __name__ == "__main__":
    main()
