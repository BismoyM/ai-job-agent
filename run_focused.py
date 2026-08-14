"""
Focused run: LinkedIn + Naukri only. Skips all other scrapers.
Usage: python3 run_focused.py [--dry-run] [--headless]
"""
import os
import sys
import json
import atexit
import logging
import argparse
from pathlib import Path
from dotenv import load_dotenv

ROOT = Path(__file__).parent
load_dotenv(ROOT / "config" / ".env")

import db.store as store
import scrapers.linkedin_scraper as linkedin
import scrapers.naukri_scraper as naukri

log_dir = ROOT / "logs"
log_dir.mkdir(exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    handlers=[logging.StreamHandler(sys.stdout),
              logging.FileHandler(log_dir / "agent.log")],
)
logger = logging.getLogger("focused")

def _load_profile():
    try:
        with open(ROOT / "config" / "profile.json") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}

PROFILE = _load_profile()
CV_PATH = os.getenv("CV_PATH", str(Path.home() / "Downloads" / "Bismoy_MaharanaSDET.pdf"))
MAX_PER_DAY = int(PROFILE.get("schedule", {}).get("max_applications_per_day", 30))
MIN_APPLY_SCORE = float(os.getenv("MIN_APPLY_SCORE", "85"))

LINKEDIN_EMAIL = os.getenv("LINKEDIN_EMAIL", "")
LINKEDIN_PASSWORD = os.getenv("LINKEDIN_PASSWORD", "")
NAUKRI_EMAIL = os.getenv("NAUKRI_EMAIL", "")
NAUKRI_PASSWORD = os.getenv("NAUKRI_PASSWORD", "")

LINKEDIN_MAX = int(PROFILE.get("portals", {}).get("linkedin", {}).get("max_apply_per_run", 20))
NAUKRI_MAX = int(PROFILE.get("portals", {}).get("naukri", {}).get("max_apply_per_run", 10))

_RUN_ID = None

def _on_exit():
    if _RUN_ID:
        try:
            store.finish_run(_RUN_ID, "FAILED",
                             linkedin_found=0, linkedin_applied=0, linkedin_errors=1,
                             naukri_found=0, naukri_applied=0, naukri_errors=1,
                             total_duplicates_prevented=0, indeed_found=0)
        except Exception:
            pass

atexit.register(_on_exit)

def main():
    global _RUN_ID
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--headless", action="store_true")
    args = parser.parse_args()

    import uuid
    run_id = str(uuid.uuid4())
    store.create_run(run_id)
    _RUN_ID = run_id
    logger.info("=== FOCUSED RUN (LinkedIn + Naukri only) run_id=%s dry_run=%s ===",
                run_id, args.dry_run)

    li_f = li_a = li_e = 0
    nk_f = nk_a = nk_e = 0

    # --- LinkedIn ---
    if LINKEDIN_EMAIL and LINKEDIN_PASSWORD:
        logger.info("▶ LinkedIn (Easy Apply)...")
        try:
            li_f, li_a, li_e = linkedin.run(
                email=LINKEDIN_EMAIL, password=LINKEDIN_PASSWORD,
                cv_path=CV_PATH, max_apply=LINKEDIN_MAX, min_score=MIN_APPLY_SCORE,
                headless=args.headless, run_id=run_id, dry_run=args.dry_run,
                daily_portal_max=LINKEDIN_MAX, daily_total_max=MAX_PER_DAY,
            )
            logger.info("  LinkedIn: found=%d applied=%d errors=%d", li_f, li_a, li_e)
        except Exception as e:
            logger.error("LinkedIn failed: %s", e)
            li_e = 1
    else:
        logger.warning("LinkedIn credentials not set — skipping.")

    # --- Naukri ---
    if NAUKRI_EMAIL and NAUKRI_PASSWORD:
        logger.info("▶ Naukri (1-click Apply)...")
        try:
            nk_f, nk_a, nk_e = naukri.run(
                email=NAUKRI_EMAIL, password=NAUKRI_PASSWORD,
                cv_path=CV_PATH, max_apply=NAUKRI_MAX, min_score=MIN_APPLY_SCORE,
                headless=args.headless, run_id=run_id, dry_run=args.dry_run,
                daily_portal_max=NAUKRI_MAX, daily_total_max=MAX_PER_DAY,
            )
            logger.info("  Naukri: found=%d applied=%d errors=%d", nk_f, nk_a, nk_e)
        except Exception as e:
            logger.error("Naukri failed: %s", e)
            nk_e = 1
    else:
        logger.warning("Naukri credentials not set — skipping.")

    store.finish_run(run_id, "COMPLETED",
                     linkedin_found=li_f, linkedin_applied=li_a, linkedin_errors=li_e,
                     naukri_found=nk_f, naukri_applied=nk_a, naukri_errors=nk_e,
                     total_duplicates_prevented=0, indeed_found=0)
    _RUN_ID = None

    print(f"\n=== DONE ===")
    print(f"  LinkedIn : found={li_f} applied={li_a} errors={li_e}")
    print(f"  Naukri   : found={nk_f} applied={nk_a} errors={nk_e}")
    print(f"  Applied (SUBMITTED): {li_a + nk_a}")

if __name__ == "__main__":
    main()
