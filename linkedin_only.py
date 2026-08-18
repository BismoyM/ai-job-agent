#!/usr/bin/env python3
"""LinkedIn-only Easy Apply run — apply to as many eligible jobs as available."""
import os, sys, uuid, logging
from pathlib import Path
from dotenv import load_dotenv

ROOT = Path(__file__).parent
load_dotenv(ROOT / "config" / ".env")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    handlers=[logging.StreamHandler(sys.stdout),
              logging.FileHandler(ROOT / "logs" / "linkedin_only.log")],
)
log = logging.getLogger("li-only")
for n in ("urllib3", "selenium", "httpx", "httpcore"):
    logging.getLogger(n).setLevel(logging.WARNING)

import db.store as store
import scrapers.linkedin_scraper as linkedin

CV_PATH = os.getenv("CV_PATH", str(Path.home() / "Downloads" / "Bismoy_MaharanaSDET.pdf"))
EMAIL = os.getenv("LINKEDIN_EMAIL", "")
PASSWORD = os.getenv("LINKEDIN_PASSWORD", "")
MIN_SCORE = float(os.getenv("MIN_APPLY_SCORE", "85"))

MAX_APPLY = int(sys.argv[1]) if len(sys.argv) > 1 else 60
HEADLESS = "--headless" in sys.argv

def main():
    if not (EMAIL and PASSWORD):
        log.error("LinkedIn credentials missing in config/.env"); return
    run_id = str(uuid.uuid4())
    store.create_run(run_id)
    log.info("=== LinkedIn Easy Apply run (max=%d, min_score=%.0f) ===", MAX_APPLY, MIN_SCORE)
    f, a, e = linkedin.run(
        email=EMAIL, password=PASSWORD, cv_path=CV_PATH,
        max_apply=MAX_APPLY, min_score=MIN_SCORE, headless=HEADLESS,
        run_id=run_id, dry_run=False,
        daily_portal_max=MAX_APPLY, daily_total_max=MAX_APPLY + 40,
    )
    log.info("🏁 LinkedIn done: found=%d applied=%d errors=%d", f, a, e)
    tot = store.get_conn().execute(
        "SELECT COUNT(*) FROM jobs WHERE portal='linkedin' AND application_status='SUBMITTED'"
    ).fetchone()[0]
    log.info("LinkedIn SUBMITTED total now: %d", tot)

if __name__ == "__main__":
    main()
