#!/usr/bin/env python3
"""Focused: apply to Akamai external jobs via the registration-capable handler."""
import os, sys, time, logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
for noisy in ("urllib3", "selenium", "httpx", "httpcore"):
    logging.getLogger(noisy).setLevel(logging.WARNING)

import naukri_langgraph as A
from scrapers import naukri_scraper as nk
import db.store as store
import external_apply as ext

CV = os.getenv("CV_PATH", "")
IDS = [int(x) for x in sys.argv[1:]] or [958, 999, 1000]

nk._reset_run_state()
d = nk.build_driver(headless=False)
assert nk.login(d, os.getenv("NAUKRI_EMAIL",""), os.getenv("NAUKRI_PASSWORD","")), "login failed"
print("Naukri login OK")

for jid in IDS:
    det = A._job_detail(jid)
    if not det:
        print("no job", jid); continue
    print(f"\n=== #{jid}: {det['title']} @ {det['company']}")
    try:
        d.get(det["canonical_url"] or det["url"]); time.sleep(3)
    except Exception as e:
        print("  nav fail", e); continue
    status, conf, ev, url = ext.attempt_external_apply(d, det, CV, capture_evidence=nk._capture_evidence)
    print(f"  RESULT status={status} conf={conf!r}\n  url={url}\n  ev={ev}")
    if status == "SUBMITTED":
        store.record_application(jid, "naukri", "SUBMITTED", submitted_at=store.utcnow_iso(),
                                 evidence_path=ev, confirmation_text=conf)
        store.update_job_application_state(jid, application_status="SUBMITTED",
            application_submitted_at=store.utcnow_iso(), verification_status="VERIFIED")
        store.update_job_state(jid, "DONE")
    else:
        conn = store.get_conn()
        conn.execute("UPDATE jobs SET application_status='MANUAL_REVIEW', last_error=? WHERE id=?",
                     ((f"external attempted; apply at: {url}")[:250], jid))
        conn.commit(); conn.close()

print("\n--- leaving browser open 40s for inspection ---")
time.sleep(40)
d.quit()
print("done")
