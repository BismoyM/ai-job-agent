"""
FINAL Easy Apply — card-click flow (the CORRECT approach).
Easy Apply button only exists in the search-results side panel, not on
the standalone /jobs/view/ page. So: search -> click card -> panel ->
click Easy Apply -> step through modal -> submit -> verify.
"""
import os, time, re
from pathlib import Path
from dotenv import load_dotenv
load_dotenv(Path(__file__).parent / "config" / ".env")

from selenium.webdriver.common.by import By
from selenium.common.exceptions import (StaleElementReferenceException,
                                         WebDriverException, TimeoutException)
from scrapers.linkedin_scraper import (build_driver, login, _fill_form_page,
                                       _confirmation_text, _capture_evidence)
from utils.scorer import score_job
try:
    from utils import llm
except Exception:
    llm = None
from db import store
from db.store import get_conn

store.init_db()
CV_PATH = os.path.expanduser("~/Downloads/Bismoy_MaharanaSDET.pdf")
MIN_SCORE = int(os.getenv("MIN_APPLY_SCORE", "30"))
MAX_APPLY = int(os.getenv("MAX_APPLY", "3"))

driver = build_driver(headless=False)
login(driver, os.getenv("LINKEDIN_EMAIL"), os.getenv("LINKEDIN_PASSWORD"))
print("✅ Logged in to LinkedIn\n")

def new_driver():
    """Rebuild the browser + re-login after Chrome/chromedriver dies (e.g. killed
    by concurrent cleanup). Lets the run resume instead of aborting."""
    global driver
    try:
        driver.quit()
    except Exception:
        pass
    time.sleep(3)
    driver = build_driver(headless=False)
    login(driver, os.getenv("LINKEDIN_EMAIL"), os.getenv("LINKEDIN_PASSWORD"))
    print("🔄 Rebuilt driver + re-logged in to LinkedIn")
    return driver

SEARCHES = [
    "network test engineer", "network security engineer",
    "network automation engineer", "security test engineer",
    "network QA engineer", "test automation engineer",
    "SDET", "network validation engineer",
    "QA automation engineer", "software test engineer",
    "automation test engineer", "security engineer",
    "test engineer", "quality assurance engineer",
    "python automation engineer", "cybersecurity engineer",
]

# LinkedIn's own curated collections ("best for me"). Premium surfaces the
# strongest matches + "top applicant" jobs here — we apply to these on the
# strength of LinkedIn's match signal, not just our own scorer.
COLLECTIONS = [
    ("recommended",   "https://www.linkedin.com/jobs/collections/recommended/?start={start}"),
    ("top-applicant", "https://www.linkedin.com/jobs/collections/top-applicant/?start={start}"),
]
SOURCES = COLLECTIONS + [
    (q, "https://www.linkedin.com/jobs/search/?keywords=" + q.replace(" ", "%20")
        + "&f_AL=true&sortBy=DD&start={start}")
    for q in SEARCHES
]

def find_easy_apply_button():
    """Return the visible 'Easy Apply to ...' button in the panel, or None."""
    for btn in driver.find_elements(By.TAG_NAME, "button"):
        try:
            if not btn.is_displayed():
                continue
            aria = (btn.get_attribute("aria-label") or "")
            if aria.startswith("Easy Apply to"):
                return btn, aria
        except StaleElementReferenceException:
            continue
    return None, ""

def panel_description():
    """Extract the FULL job description from the side panel.
    Clicks 'see more' to expand the truncated preview first — otherwise the
    scorer only sees a short blurb and good matches score too low."""
    # Expand the truncated description
    for b in driver.find_elements(By.XPATH,
            "//button[contains(@aria-label,'see more') or "
            "contains(normalize-space(.),'see more') or "
            "contains(normalize-space(.),'Show more')]"):
        try:
            if b.is_displayed():
                driver.execute_script("arguments[0].click();", b)
                time.sleep(0.5)
        except (StaleElementReferenceException, WebDriverException):
            continue
    best = ""
    for el in driver.find_elements(By.XPATH,
            "//div[contains(@class,'jobs-description')] | "
            "//div[contains(@class,'jobs-box__html-content')] | "
            "//article | //div[@id='job-details']"):
        try:
            t = el.text.strip()
            if len(t) > len(best):
                best = t
        except StaleElementReferenceException:
            continue
    if len(best) < 300:  # fallback: largest text block that isn't nav
        for el in sorted(driver.find_elements(By.XPATH,
                "//div[string-length(normalize-space(.))>300]"),
                key=lambda e: len(e.text), reverse=True)[:3]:
            t = el.text.strip()
            if "My Network" not in t[:100] and len(t) > len(best):
                best = t; break
    return best[:8000]

def linkedin_match_level():
    """Read LinkedIn Premium's own 'Job match is high/medium/low' + top-applicant
    signal from the job panel. Returns 'high' | 'medium' | 'top' | 'low' | None."""
    try:
        body = driver.find_element(By.TAG_NAME, "body").text.lower()
    except Exception:
        return None
    if ("job match is high" in body
            or "matches the required qualifications well" in body):
        return "high"
    if "you'd be a top applicant" in body or "top applicant" in body:
        return "top"
    if ("job match is medium" in body
            or "matches several of the required qualifications" in body
            or "may be considered based on your background" in body):
        return "medium"
    if "job match is low" in body:
        return "low"
    return None

def safe_click(el):
    """Click that survives overlay interception (autocomplete dropdowns etc.).
    Never sends ESC — that closes the Easy Apply modal."""
    try:
        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", el)
        time.sleep(0.25)
    except Exception:
        pass
    try:
        el.click()
    except Exception:
        # Overlay intercepted the native click — fire it directly via JS
        try:
            driver.execute_script("arguments[0].click();", el)
        except Exception:
            pass

def step_through_form(sid):
    """Walk the Easy Apply modal: upload CV, fill fields, submit. Returns status."""
    cv_uploaded = False
    for step in range(15):
        # Upload CV
        if not cv_uploaded and os.path.exists(CV_PATH):
            for fi in driver.find_elements(By.CSS_SELECTOR, "input[type='file']"):
                try:
                    fi.send_keys(CV_PATH); cv_uploaded = True; time.sleep(1.5); break
                except (WebDriverException, StaleElementReferenceException):
                    continue
        _fill_form_page(driver)
        time.sleep(0.4)
        # Submit?
        submit = driver.find_elements(By.XPATH,
            "//button[contains(@aria-label,'Submit application') or "
            "normalize-space(.)='Submit application']")
        if submit:
            safe_click(submit[0]); time.sleep(3)
            conf = _confirmation_text(driver)
            _capture_evidence(driver, sid)
            if conf:
                print(f"  ✅ SUBMITTED — {conf[:70]}")
                return "SUBMITTED"
            print("  ⚠️  UNKNOWN — submit clicked, no confirmation")
            return "UNKNOWN"
        # Next / Review
        nxt = driver.find_elements(By.XPATH,
            "//button[contains(@aria-label,'Continue to next step') or "
            "contains(@aria-label,'Review your application') or "
            "normalize-space(.)='Next' or normalize-space(.)='Review']")
        if nxt:
            safe_click(nxt[0]); time.sleep(1.5); continue
        print(f"  step {step}: no submit/next found — form needs manual input, saving MANUAL_REVIEW")
        return "MANUAL_REVIEW"
    return "UNKNOWN"

applied = 0
seen_sids = set()
si = 0
restarts = 0
while si < len(SOURCES) and applied < MAX_APPLY:
    q, url_tpl = SOURCES[si]
    try:
        for start in (0, 25, 50):  # paginate to reach more jobs
            if applied >= MAX_APPLY:
                break
            driver.get(url_tpl.format(start=start))
            time.sleep(4)
            cards = driver.find_elements(By.XPATH, "//a[contains(@href,'/jobs/view/')]")
            n = len(cards)
            print(f"[{q} @{start}] {n} cards  (submitted={applied})")
            if n == 0:
                break

            for idx in range(n):
                if applied >= MAX_APPLY:
                    break
                # Re-fetch cards each iteration (DOM changes)
                cards = driver.find_elements(By.XPATH, "//a[contains(@href,'/jobs/view/')]")
                if idx >= len(cards):
                    break
                card = cards[idx]
                href = card.get_attribute("href") or ""
                m = re.search(r"/jobs/view/(\d+)", href)
                if not m:
                    continue
                sid = m.group(1)
                if sid in seen_sids:
                    continue
                seen_sids.add(sid)

                existing = store.find_job_by_source("linkedin", sid)
                if existing and existing.get("application_status") in ("SUBMITTED","UNKNOWN","APPLYING"):
                    continue

                try:
                    driver.execute_script("arguments[0].scrollIntoView(true);", card)
                    driver.execute_script("arguments[0].click();", card)
                except WebDriverException:
                    raise
                except Exception:
                    continue
                time.sleep(3)

                btn, aria = find_easy_apply_button()
                if not btn:
                    continue  # external / no easy apply

                # Parse "Easy Apply to <TITLE> at <COMPANY>"
                mt = re.match(r"Easy Apply to (.+?) at (.+)", aria)
                title = mt.group(1) if mt else "Unknown"
                company = mt.group(2) if mt else "Unknown"
                desc = panel_description()
                score = score_job(title, desc, "")["total"]
                match = linkedin_match_level()
                # Apply if EITHER our scorer clears the bar OR LinkedIn itself says
                # this is a strong match ("Job match is high/medium" / top applicant).
                apply_ok = score >= MIN_SCORE or match in ("high", "medium", "top")
                # For borderline rejects, ask the LLM for a semantic fit score —
                # rescues good matches the keyword scorer underrates.
                llm_score = None
                if not apply_ok and llm and llm.available():
                    r = llm.score_match(title, desc)
                    if r:
                        llm_score, _reason = r
                        if llm_score >= MIN_SCORE:
                            apply_ok = True
                shown = max(score, llm_score or 0)
                mtag = f"LI:{match}" if match else "     "
                ltag = f"AI:{llm_score}" if llm_score is not None else ""
                flag = "✅" if apply_ok else "  "
                print(f"  {flag} {shown:3d} {mtag:9s}{ltag:7s}| {len(desc):4d}ch | {title[:34]} @ {company[:18]}")

                if not apply_ok:
                    continue

                print(f"\n  ▶ APPLYING: {title} @ {company} (score {score}, ai {llm_score}, match {match})")
                conn = get_conn()
                conn.execute("""INSERT OR IGNORE INTO jobs
                    (portal,source_job_id,canonical_url,title,company,application_method,
                     eligibility_status,application_status,job_hash,match_score)
                    VALUES ('linkedin',?,?,?,?,'EASY_APPLY','ELIGIBLE','NOT_STARTED',?,?)""",
                    (sid, href.split("?")[0], title, company, f"li_{sid}", shown))
                conn.commit(); conn.close()
                job = store.find_job_by_source("linkedin", sid)
                store.update_app_status(job["id"], "APPLYING")

                try:
                    btn.click()
                except Exception as e:
                    print(f"  click failed: {e}")
                    store.update_app_status(job["id"], "FAILED", error=str(e))
                    continue
                time.sleep(2.5)

                try:
                    status = step_through_form(sid)
                except WebDriverException:
                    store.update_app_status(job["id"], "UNKNOWN")
                    raise
                except Exception as e:
                    print(f"  form error: {e}")
                    status = "UNKNOWN"
                store.update_app_status(job["id"], status)
                if status == "SUBMITTED":
                    applied += 1
                # Close modal if still open
                for x in driver.find_elements(By.XPATH, "//button[contains(@aria-label,'Dismiss')]"):
                    try:
                        if x.is_displayed(): x.click(); time.sleep(1); break
                    except: pass
                for d in driver.find_elements(By.XPATH,
                        "//button[normalize-space(.)='Discard']"):
                    try:
                        if d.is_displayed(): d.click(); break
                    except: pass
                print()
        si += 1
    except Exception as e:
        restarts += 1
        print(f"⚠️ driver died on [{q}] ({str(e)[:90]}) — restart #{restarts}")
        if restarts > 15:
            print("too many restarts, stopping"); break
        try:
            new_driver()
        except Exception as e2:
            print(f"  re-login failed: {str(e2)[:80]}; waiting 20s")
            time.sleep(20)
        # do NOT advance si — retry the same source after rebuilding

print(f"\n{'='*50}\nTOTAL SUBMITTED: {applied}\n{'='*50}")
try:
    driver.quit()
except Exception:
    pass
