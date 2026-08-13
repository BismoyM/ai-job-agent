"""
Naukri.com scraper + apply automation (hardened).

Safety guarantees mirror the LinkedIn scraper:
  * Login verified; run ABORTS if login fails (never searches/applies logged-out).
  * Dedup checked before detail scrape and before apply.
  * SUBMITTED only after confirmation text is verified; else UNKNOWN.
  * Evidence screenshot + confirmation text captured for SUBMITTED.
  * Daily limits, per-run cap, rate limiting respected.
"""

import os
import time
import random
import logging
from datetime import datetime, timezone

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.chrome.options import Options
from selenium.common.exceptions import (
    TimeoutException, NoSuchElementException, StaleElementReferenceException,
    WebDriverException,
)

from utils.scorer import score_job, AUTO_APPLY_MIN
from utils.dedup import (
    normalize_url, compute_job_hash, extract_source_job_id, is_duplicate,
    already_applied,
)
from utils.rate_limiter import RateLimiter, PortalBlocked, RateLimitExceeded
import db.store as store

logger = logging.getLogger(__name__)

PORTAL = "naukri"
BASE_URL = "https://www.naukri.com"
EVIDENCE_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "logs", "evidence")

JOB_TITLES = [
    "Network Test Engineer",
    "Network QA Engineer",
    "Network Automation Engineer",
    "Network Security Test Engineer",
    "Network Validation Engineer",
    "Security Test Engineer",
    "Security QA Engineer",
    "Network Protocol Test Engineer",
    "SDET networking",
    "Network Infrastructure Test Engineer",
]

CONFIRM_PHRASES = [
    "application submitted", "successfully applied", "you have applied",
    "applied to", "application sent",
]


def build_driver(headless: bool = False):
    opts = Options()
    # Persistent profile so Naukri session survives between runs
    profile_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "chrome_profiles", "naukri")
    os.makedirs(profile_dir, exist_ok=True)
    opts.add_argument(f"--user-data-dir={profile_dir}")
    if headless:
        opts.add_argument("--headless=new")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--window-size=1400,900")
    opts.add_argument("--disable-blink-features=AutomationControlled")
    opts.add_experimental_option("excludeSwitches", ["enable-automation"])
    opts.add_experimental_option("useAutomationExtension", False)
    return webdriver.Chrome(options=opts)


def _is_logged_in(driver) -> bool:
    url = driver.current_url
    if "mnjuser" in url or "/dashboard" in url:
        return True
    # Naukri redirects to login page if not logged in
    if "nlogin/login" in url:
        return False
    # Check for user nav elements (class names change frequently — use multiple fallbacks)
    els = driver.find_elements(By.CSS_SELECTOR,
        ".nI-gNb-info, .nI-gNb-drawer__icon, .view-profile-wrapper, "
        "[class*='nI-gNb'], [class*='userInfo'], [data-ga-track*='profile']"
    )
    return bool(els)


def login(driver, email: str, password: str) -> bool:
    """Verify session or log in. Returns True only if session verified."""
    logger.info("Naukri: checking session...")
    driver.get(f"{BASE_URL}/mnjuser/homepage")
    time.sleep(2)
    if _is_logged_in(driver):
        logger.info("✅ Naukri: existing session reused.")
        return True

    logger.info("Naukri: logging in...")
    driver.get(f"{BASE_URL}/nlogin/login")
    wait = WebDriverWait(driver, 15)
    try:
        # Use stable IDs confirmed from page inspection
        email_field = wait.until(EC.visibility_of_element_located(
            (By.ID, "usernameField")
        ))
        email_field.click()
        time.sleep(0.3)
        email_field.clear()
        for ch in email:
            email_field.send_keys(ch)
            time.sleep(0.04)

        pwd_field = wait.until(EC.visibility_of_element_located(
            (By.ID, "passwordField")
        ))
        pwd_field.click()
        time.sleep(0.3)
        pwd_field.clear()
        for ch in password:
            pwd_field.send_keys(ch)
            time.sleep(0.04)

        # Click "Login" button (not "Use OTP to Login")
        for btn in driver.find_elements(By.XPATH, "//button[@type='submit' or contains(text(),'Login')]"):
            if btn.is_displayed() and "OTP" not in btn.text:
                btn.click()
                break
        time.sleep(5)
    except (TimeoutException, NoSuchElementException) as e:
        driver.save_screenshot("logs/naukri_login_fail.png")
        logger.error("❌ Naukri: login form error: %s — screenshot at logs/naukri_login_fail.png", e)
        return False

    # Do not bypass any OTP/CAPTCHA challenge.
    if _is_logged_in(driver):
        logger.info("✅ Naukri: login successful.")
        return True
    logger.error("❌ Naukri: login could not be verified.")
    return False


def search_jobs(driver, title: str, limiter: RateLimiter) -> list:
    keyword = title.replace(" ", "%20")
    url = f"{BASE_URL}/jobs-in-india?k={keyword}&experience=5&remote=1"
    limiter.wait()
    driver.get(url)
    try:
        WebDriverWait(driver, 12).until(EC.presence_of_element_located(
            (By.CSS_SELECTOR, "a.title, a.jobTitle, div.srp-jobtuple-wrapper a")
        ))
    except TimeoutException:
        if limiter.check_response_text(driver.page_source[:5000]):
            raise PortalBlocked("Naukri bot wall on search")
        logger.info("  Naukri: no cards for '%s'", title)
        return []

    for _ in range(3):
        driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
        time.sleep(1.2)

    links = []
    cards = driver.find_elements(
        By.CSS_SELECTOR, "a.title, a.jobTitle, div.srp-jobtuple-wrapper a.title"
    )
    for card in cards:
        try:
            href = card.get_attribute("href")
        except StaleElementReferenceException:
            continue
        if href and "naukri.com" in href and "job-listings" in href:
            links.append(href.split("?")[0])
    return list(dict.fromkeys(links))


def _safe_text(driver, selector: str) -> str:
    try:
        return driver.find_element(By.CSS_SELECTOR, selector).text.strip()
    except (NoSuchElementException, StaleElementReferenceException):
        return ""


def scrape_job_details(driver, url: str, limiter: RateLimiter):
    try:
        limiter.wait()
        driver.get(url)
        WebDriverWait(driver, 25).until(EC.presence_of_element_located(
            (By.CSS_SELECTOR, "h1, section.job-desc, div#job_description, "
             "div.jd-desc, div[class*='job-desc'], div[class*='jd-desc'], "
             "div[class*='description'], section[class*='description']")
        ))
    except TimeoutException:
        if limiter.check_response_text(driver.page_source[:5000]):
            raise PortalBlocked("Naukri bot wall on detail")
        logger.warning("  Naukri: detail timeout %s", url)
        return None
    except WebDriverException as e:
        logger.warning("  Naukri: detail error %s: %s", url, e)
        return None

    title = _safe_text(driver, "h1.jd-header-title") or _safe_text(driver, "h1")
    company = (_safe_text(driver, "a.jd-header-comp-name")
               or _safe_text(driver, "div.jd-header-comp-name")
               or _safe_text(driver, ".comp-name")
               or _safe_text(driver, "a[class*='comp-name']")
               or _safe_text(driver, "div[class*='comp-name']"))
    location = (_safe_text(driver, ".location-and-reloc")
                or _safe_text(driver, ".loc")
                or _safe_text(driver, "span.location")
                or _safe_text(driver, "span[class*='location']")
                or _safe_text(driver, "div[class*='location']"))
    experience = _safe_text(driver, ".exp") or _safe_text(driver, "span.exp")

    # Try multiple description selectors — Naukri changes class names frequently
    description = ""
    for sel in [
        ".job-desc", "section.job-desc", "#job_description",
        "div[class*='job-desc']", "div[class*='jd-desc']",
        "div[class*='description']", "section[class*='description']",
        "div[class*='dang-inner-html']", "div[class*='detail-about-company']",
        "div.styles_job-desc-container__txpYf", "div[class*='job-desc-container']",
    ]:
        text = _safe_text(driver, sel)
        if text and len(text) > 50:
            description = text
            break

    # Last resort: grab all visible text from the main content area
    if not description:
        try:
            main = driver.find_element(By.CSS_SELECTOR, "main, article, div#root, div.container")
            description = main.text[:3000]
        except Exception:
            pass

    method = "EXTERNAL"
    if driver.find_elements(By.ID, "apply-button") or driver.find_elements(
            By.XPATH, "//button[normalize-space(.)='Apply']"):
        method = "ONE_CLICK"
    if driver.find_elements(By.XPATH, "//button[contains(.,'Apply on company site')]"):
        method = "EXTERNAL"

    remote_type = "REMOTE" if "remote" in (location + " " + description[:400]).lower() else "UNKNOWN"
    return {
        "url": url,
        "title": title,
        "company": company,
        "location": location,
        "experience": experience,
        "description": description,
        "remote_type": remote_type,
        "method": method,
    }


def _capture_evidence(driver, source_id: str) -> str:
    os.makedirs(EVIDENCE_DIR, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    path = os.path.join(EVIDENCE_DIR, f"{PORTAL}_{source_id}_{ts}.png")
    try:
        driver.save_screenshot(path)
        return path
    except WebDriverException:
        return ""


def _confirmation_text(driver) -> str:
    selectors = [
        ".apply-message", ".styles_apply-message__H_x_v", "#apply-message",
        ".apply-status-header", ".green-text", ".styles_success__",
    ]
    for sel in selectors:
        for el in driver.find_elements(By.CSS_SELECTOR, sel):
            try:
                txt = el.text.strip()
            except StaleElementReferenceException:
                continue
            if any(p in txt.lower() for p in CONFIRM_PHRASES):
                return txt
    try:
        body = driver.find_element(By.TAG_NAME, "body").text.lower()
        for p in CONFIRM_PHRASES:
            if p in body:
                return p
    except (NoSuchElementException, StaleElementReferenceException):
        pass
    return ""


def attempt_apply(driver, job_detail: dict):
    """Return (status, confirmation_text, evidence_path).

    status in SUBMITTED / UNKNOWN / FAILED. SUBMITTED requires verified text.
    Only ONE_CLICK jobs are attempted; EXTERNAL are never auto-applied.
    """
    source_id = job_detail["source_job_id"]
    if job_detail.get("method") == "EXTERNAL":
        return "FAILED", "", None
    try:
        driver.get(job_detail["canonical_url"] or job_detail["url"])
        wait = WebDriverWait(driver, 12)
        try:
            apply_btn = wait.until(EC.element_to_be_clickable((By.ID, "apply-button")))
        except TimeoutException:
            btns = driver.find_elements(By.XPATH, "//button[normalize-space(.)='Apply']")
            if not btns:
                return "FAILED", "", None
            apply_btn = btns[0]

        if "company site" in apply_btn.text.lower():
            return "FAILED", "", None

        apply_btn.click()
        time.sleep(2.5)

        # Fill any additional questions that appear after clicking Apply
        _fill_naukri_form(driver)
        time.sleep(1)

        # Confirm / submit if a chatbot or multi-step form appeared
        for _ in range(4):
            # Try to find and click any "Apply" / "Submit" / "Confirm" button
            for xpath in [
                "//button[normalize-space(.)='Apply']",
                "//button[normalize-space(.)='Submit']",
                "//button[normalize-space(.)='Confirm']",
                "//button[contains(@class,'apply')]",
            ]:
                btns = driver.find_elements(By.XPATH, xpath)
                for btn in btns:
                    if btn.is_displayed() and btn.is_enabled():
                        _fill_naukri_form(driver)
                        time.sleep(0.5)
                        btn.click()
                        time.sleep(2)
                        break

            conf = _confirmation_text(driver)
            if conf:
                evidence = _capture_evidence(driver, source_id)
                logger.info("✅ Naukri submitted: %s @ %s",
                            job_detail["title"], job_detail["company"])
                return "SUBMITTED", conf, evidence
            time.sleep(1)

        conf = _confirmation_text(driver)
        evidence = _capture_evidence(driver, source_id)
        if conf:
            return "SUBMITTED", conf, evidence
        logger.warning("⚠️ Naukri: applied clicked but no confirmation -> UNKNOWN")
        return "UNKNOWN", "", evidence

    except PortalBlocked:
        raise
    except Exception as e:  # noqa: BLE001
        logger.warning("Naukri apply error for %s: %s", job_detail.get("url"), e)
        return "FAILED", "", None


def run(email: str, password: str, cv_path: str, max_apply: int = 10,
        min_score: float = AUTO_APPLY_MIN, headless: bool = False,
        run_id: str = None, dry_run: bool = False,
        daily_portal_max: int = 15, daily_total_max: int = 30):
    """Main Naukri run. Returns (found, applied, errors)."""
    driver = build_driver(headless=headless)
    limiter = RateLimiter(PORTAL)
    found, applied, errors, duplicates = 0, 0, 0, 0

    try:
        if not login(driver, email, password):
            store.update_portal_health(PORTAL, login_status="FAILED", inc_error=1)
            logger.error("❌ Naukri: aborting — login not verified. Never search logged-out.")
            return 0, 0, 1
        store.update_portal_health(PORTAL, login_status="OK")

        for title in JOB_TITLES:
            try:
                urls = search_jobs(driver, title, limiter)
            except (PortalBlocked, RateLimitExceeded) as e:
                logger.warning("Naukri stopping (%s)", e)
                store.update_portal_health(PORTAL, login_status="THROTTLED", inc_error=1)
                break
            logger.info("  Naukri: %d listings for '%s'", len(urls), title)

            for url in urls:
                source_id = extract_source_job_id(url, PORTAL)
                canonical = normalize_url(url)

                if store.job_exists(PORTAL, source_id) or store.find_job_by_canonical(canonical):
                    duplicates += 1
                    continue

                try:
                    detail = scrape_job_details(driver, url, limiter)
                except (PortalBlocked, RateLimitExceeded) as e:
                    logger.warning("Naukri stopping (%s)", e)
                    break
                if not detail or not detail["title"]:
                    continue

                job_hash = compute_job_hash(PORTAL, detail["company"], detail["title"])
                dup, reason, existing = is_duplicate(
                    store, PORTAL, source_id, canonical, job_hash
                )
                if dup:
                    duplicates += 1
                    continue

                result = score_job(detail["title"], detail["description"],
                                   detail["location"], detail["experience"])
                job_id = store.upsert_job({
                    "portal": PORTAL,
                    "source_job_id": source_id,
                    "canonical_url": canonical,
                    "company": detail["company"],
                    "title": detail["title"],
                    "location": detail["location"],
                    "remote_type": detail["remote_type"],
                    "experience_required": detail["experience"],
                    "description": detail["description"][:5000],
                    "skills": result["skills"],
                    "job_hash": job_hash,
                    "application_method": detail["method"],
                    "match_score": result["total"],
                    "automation_fit": result["automation_fit"],
                    "network_security_fit": result["network_security_fit"],
                    "match_reasons": result["match_reasons"],
                    "rejection_reasons": result["rejection_reasons"],
                    "eligibility_status": result["eligibility"],
                    "application_status": "NOT_STARTED",
                })
                found += 1

                if (result["decision"] != "AUTO_APPLY" or result["total"] < min_score
                        or detail["method"] != "ONE_CLICK"):
                    continue

                if already_applied(store, job_id):
                    duplicates += 1
                    continue

                if applied >= max_apply:
                    logger.info("Naukri: per-run cap reached.")
                    break
                if store.daily_limit_reached(PORTAL, daily_portal_max, daily_total_max):
                    logger.info("Naukri: daily limit reached.")
                    break

                if dry_run:
                    logger.info("DRY RUN: would apply to %s @ %s (score %d)",
                                detail["title"], detail["company"], result["total"])
                    applied += 1
                    continue

                detail["source_job_id"] = source_id
                detail["canonical_url"] = canonical
                store.update_job_application_state(
                    job_id, application_status="IN_PROGRESS",
                    application_attempted_at=store.utcnow_iso(),
                )
                status, conf, evidence = attempt_apply(driver, detail)

                if status == "SUBMITTED":
                    store.record_application(
                        job_id, PORTAL, "SUBMITTED", run_id=run_id,
                        submitted_at=store.utcnow_iso(), evidence_path=evidence,
                        confirmation_text=conf,
                    )
                    store.update_job_application_state(
                        job_id, application_status="SUBMITTED",
                        application_submitted_at=store.utcnow_iso(),
                        verification_status="VERIFIED",
                    )
                    store.increment_daily(PORTAL)
                    applied += 1
                else:
                    store.record_application(
                        job_id, PORTAL, status, run_id=run_id,
                        evidence_path=evidence,
                        error=None if status == "UNKNOWN" else "apply failed",
                    )
                    store.update_job_application_state(
                        job_id, application_status=status,
                        verification_status="UNVERIFIED" if status == "UNKNOWN" else "FAILED",
                        last_error=None if status == "UNKNOWN" else "apply failed",
                    )

                time.sleep(random.uniform(2, 5))

            if applied >= max_apply:
                break

    except Exception as e:  # noqa: BLE001
        errors += 1
        logger.error("Naukri run error: %s", e)
        store.update_portal_health(PORTAL, inc_error=1)
    finally:
        try:
            driver.quit()
        except WebDriverException:
            pass
        logger.info("Naukri done — found:%d applied:%d dups:%d", found, applied, duplicates)

    return found, applied, errors
