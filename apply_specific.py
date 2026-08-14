"""Apply to specific LinkedIn job IDs directly (the ones you highlighted)."""
import os, sys, time, re
from pathlib import Path
from dotenv import load_dotenv
load_dotenv(Path(__file__).parent / "config" / ".env")
from selenium.webdriver.common.by import By
from selenium.common.exceptions import StaleElementReferenceException, WebDriverException
from scrapers.linkedin_scraper import (build_driver, login, _fill_form_page,
                                       _confirmation_text, _capture_evidence, _safe_click)
from db import store
from db.store import get_conn

store.init_db()
CV_PATH = os.path.expanduser("~/Downloads/Bismoy_MaharanaSDET.pdf")
JOB_IDS = sys.argv[1:] or ["4449537450"]  # Check Point Automation & Test Engineer (QA)

driver = build_driver(headless=False)
login(driver, os.getenv("LINKEDIN_EMAIL"), os.getenv("LINKEDIN_PASSWORD"))
print("✅ Logged in\n")

def find_easy_apply():
    for btn in driver.find_elements(By.TAG_NAME, "button"):
        try:
            if btn.is_displayed() and (btn.get_attribute("aria-label") or "").startswith("Easy Apply to"):
                return btn, btn.get_attribute("aria-label")
        except StaleElementReferenceException:
            continue
    return None, ""

def step_form(sid):
    cv_uploaded = False
    for step in range(15):
        if not cv_uploaded and os.path.exists(CV_PATH):
            for fi in driver.find_elements(By.CSS_SELECTOR, "input[type='file']"):
                try: fi.send_keys(CV_PATH); cv_uploaded=True; time.sleep(1.5); break
                except (WebDriverException, StaleElementReferenceException): continue
        _fill_form_page(driver); time.sleep(0.4)
        sub = driver.find_elements(By.XPATH,
            "//button[contains(@aria-label,'Submit application') or normalize-space(.)='Submit application']")
        if sub:
            _safe_click(driver, sub[0]); time.sleep(3)
            conf = _confirmation_text(driver); _capture_evidence(driver, sid)
            if conf: print(f"  ✅ SUBMITTED — {conf[:70]}"); return "SUBMITTED"
            print("  ⚠️ UNKNOWN — submit clicked, no confirmation"); return "UNKNOWN"
        nxt = driver.find_elements(By.XPATH,
            "//button[contains(@aria-label,'Continue to next step') or "
            "contains(@aria-label,'Review your application') or normalize-space(.)='Next' or normalize-space(.)='Review']")
        if nxt: _safe_click(driver, nxt[0]); time.sleep(1.5); continue
        print(f"  step {step}: form needs manual answers → MANUAL_REVIEW"); return "MANUAL_REVIEW"
    return "UNKNOWN"

def load_job_panel(jid, keywords="Automation and Test Engineer"):
    """Load the job inside a keyword search so the side-panel Easy Apply button renders."""
    kw = keywords.replace(" ", "%20")
    driver.get(f"https://www.linkedin.com/jobs/search/?keywords={kw}&currentJobId={jid}&f_AL=true&sortBy=R")
    time.sleep(5)
    for attempt in range(3):
        btn, aria = find_easy_apply()
        if btn:
            return btn, aria
        # Click the matching card explicitly to force the panel to load
        links = driver.find_elements(By.XPATH, f"//a[contains(@href,'/jobs/view/{jid}')]")
        if links:
            _safe_click(driver, links[0]); time.sleep(4)
        else:
            time.sleep(2)
    return find_easy_apply()

for jid in JOB_IDS:
    btn, aria = load_job_panel(jid)
    if not btn:
        print(f"[{jid}] no Easy Apply button (likely external) — skipping"); continue
    m = re.match(r"Easy Apply to (.+?) at (.+)", aria)
    title = m.group(1) if m else "Unknown"; company = m.group(2) if m else "Unknown"
    print(f"[{jid}] ▶ APPLYING: {title} @ {company}")
    conn = get_conn()
    conn.execute("""INSERT OR IGNORE INTO jobs
        (portal,source_job_id,canonical_url,title,company,application_method,
         eligibility_status,application_status,job_hash,match_score)
        VALUES ('linkedin',?,?,?,?,'EASY_APPLY','ELIGIBLE','NOT_STARTED',?,?)""",
        (jid, f"https://www.linkedin.com/jobs/view/{jid}", title, company, f"li_{jid}", 60))
    conn.commit(); conn.close()
    job = store.find_job_by_source("linkedin", jid)
    if job and job.get("application_status") in ("SUBMITTED","APPLYING"):
        print("  already handled — skipping"); continue
    store.update_app_status(job["id"], "APPLYING")
    _safe_click(driver, btn); time.sleep(2.5)
    status = step_form(jid)
    store.update_app_status(job["id"], status)
    # close modal
    for x in driver.find_elements(By.XPATH,"//button[contains(@aria-label,'Dismiss')]"):
        try:
            if x.is_displayed(): x.click(); time.sleep(1); break
        except: pass
    for d in driver.find_elements(By.XPATH,"//button[normalize-space(.)='Discard']"):
        try:
            if d.is_displayed(): d.click(); break
        except: pass
    print()

driver.quit()
