#!/usr/bin/env python3
"""Standalone Naukri 1-click apply run."""
import os, sys, uuid, logging
from pathlib import Path
from dotenv import load_dotenv

ROOT = Path(__file__).parent
load_dotenv(ROOT / "config" / ".env")

logging.basicConfig(level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    handlers=[logging.StreamHandler(sys.stdout),
              logging.FileHandler(ROOT / "logs" / "naukri_only.log")])
log = logging.getLogger("nk-only")
for n in ("urllib3", "selenium", "httpx", "httpcore"):
    logging.getLogger(n).setLevel(logging.WARNING)

import db.store as store
import scrapers.naukri_scraper as naukri

CV_PATH = os.getenv("CV_PATH", str(Path.home() / "Downloads" / "Bismoy_MaharanaSDET.pdf"))
EMAIL = os.getenv("NAUKRI_EMAIL", "")
PASSWORD = os.getenv("NAUKRI_PASSWORD", "")
MIN_SCORE = float(os.getenv("MIN_APPLY_SCORE", "50"))
MAX_APPLY = int(sys.argv[1]) if len(sys.argv) > 1 else 25
HEADLESS = "--headless" in sys.argv

def main():
    if not (EMAIL and PASSWORD):
        log.error("Naukri credentials missing"); return
    run_id = str(uuid.uuid4()); store.create_run(run_id)
    log.info("=== Naukri run (max=%d) ===", MAX_APPLY)
    f, a, e = naukri.run(
        email=EMAIL, password=PASSWORD, cv_path=CV_PATH,
        max_apply=MAX_APPLY, min_score=MIN_SCORE, headless=HEADLESS,
        run_id=run_id, dry_run=False,
        daily_portal_max=MAX_APPLY, daily_total_max=MAX_APPLY + 40)
    log.info("🏁 Naukri done: found=%d applied=%d errors=%d", f, a, e)
    tot = store.get_conn().execute(
        "SELECT COUNT(*) FROM jobs WHERE portal='naukri' AND application_status='SUBMITTED'"
    ).fetchone()[0]
    log.info("Naukri SUBMITTED total now: %d", tot)

if __name__ == "__main__":
    main()
