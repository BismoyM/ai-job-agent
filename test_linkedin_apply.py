"""
Targeted LinkedIn Easy Apply test.
Picks the forced-ELIGIBLE job from DB and runs the full apply pipeline.
Usage: python3 test_linkedin_apply.py
"""
import os, sys, logging
from pathlib import Path
from dotenv import load_dotenv
load_dotenv(Path(__file__).parent / "config" / ".env")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s — %(message)s")

sys.path.insert(0, os.path.dirname(__file__))

from db import store
from scrapers.linkedin_scraper import build_driver, login, scrape_job_details, attempt_easy_apply, _capture_evidence, _confirmation_text
from utils.rate_limiter import RateLimiter
from utils.state_machine import AppStatus, JobState

LINKEDIN_EMAIL    = os.getenv("LINKEDIN_EMAIL", "")
LINKEDIN_PASSWORD = os.getenv("LINKEDIN_PASSWORD", "")
CV_PATH = os.path.expanduser("~/Downloads/Bismoy_MaharanaSDET.pdf")

store.init_db()

# Pick the test job
job = store.find_job_by_source("linkedin", "4453533056")
if not job:
    print("❌ Job not found in DB. Run the agent first.")
    sys.exit(1)

print(f"\n🎯 Test job: {job['title']} @ {job['company']}")
print(f"   Score: {job['match_score']} | Method: {job['application_method']}")
print(f"   Status: {job['eligibility_status']} / {job['application_status']}")
print(f"   URL: {job['canonical_url']}\n")

if not LINKEDIN_EMAIL or not LINKEDIN_PASSWORD:
    print("❌ Set LINKEDIN_EMAIL and LINKEDIN_PASSWORD env vars.")
    sys.exit(1)

limiter = RateLimiter("linkedin")
driver = build_driver(headless=False)

try:
    print("🔐 Logging in to LinkedIn...")
    if not login(driver, LINKEDIN_EMAIL, LINKEDIN_PASSWORD):
        print("❌ LinkedIn login failed.")
        sys.exit(1)
    print("✅ Logged in.\n")

    print(f"📄 Loading job details from: {job['canonical_url']}")
    detail = scrape_job_details(driver, job["canonical_url"], limiter)
    if not detail:
        print("❌ Could not load job detail page.")
        sys.exit(1)
    print(f"   Title: {detail.get('title')}")
    print(f"   Easy Apply: {detail.get('easy_apply')}")
    print(f"   Description length: {len(detail.get('description',''))} chars\n")

    if not detail.get("easy_apply"):
        print("⚠️  Job no longer shows Easy Apply button — may have changed.")
        sys.exit(1)

    # Mark APPLYING
    job_id = job["id"]
    run_id = "linkedin-apply-test"
    store.update_app_status(job_id, AppStatus.APPLYING.value)
    store.write_checkpoint(run_id, job_id, AppStatus.APPLYING.value)
    print("▶️  Starting Easy Apply flow...\n")

    detail["cv_path"] = CV_PATH
    result = attempt_easy_apply(driver, detail, CV_PATH)
    if len(result) == 4:
        status, conf_text, evidence_path, err = result
    else:
        status, conf_text, evidence_path = result
        err = None

    print(f"\n{'='*50}")
    print(f"RESULT:    {status}")
    print(f"CONFIRM:   {conf_text[:120] if conf_text else '(none)'}")
    print(f"EVIDENCE:  {evidence_path}")
    print(f"ERROR:     {err}")
    print(f"{'='*50}\n")

    # Record result
    store.update_app_status(job_id, status, error=err)
    store.update_job_state(job_id, JobState.DONE.value)
    store.write_checkpoint(run_id, job_id, status, error=err)

    if status == "SUBMITTED":
        print("✅ APPLICATION SUBMITTED AND VERIFIED")
    elif status == "UNKNOWN":
        print("⚠️  Result UNKNOWN — did not re-submit. Check LinkedIn manually.")
    else:
        print(f"❌ Application {status}: {err}")

finally:
    input("\nPress Enter to close browser...")
    driver.quit()
