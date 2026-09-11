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
import json
import time
import random
import logging
import re
from datetime import datetime, timezone

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.chrome.options import Options
from selenium.common.exceptions import (
    TimeoutException, NoSuchElementException, StaleElementReferenceException,
    WebDriverException, InvalidSessionIdException,
)

from utils.scorer import score_job, AUTO_APPLY_MIN
from utils.dedup import (
    normalize_url, compute_job_hash, extract_source_job_id, is_duplicate,
    already_applied,
)
from utils.rate_limiter import RateLimiter, PortalBlocked, RateLimitExceeded
import db.store as store
from utils.state_machine import AppStatus, AppMethod, JobState, can_apply

try:  # optional NVIDIA NIM LLM — fail-safe, never required
    from utils import llm as _llm
except Exception:  # noqa: BLE001
    _llm = None

logger = logging.getLogger(__name__)

PORTAL = "naukri"

# Per-run cache of detail URLs that failed to load. After 2 failures on the same
# URL in a single run() we stop retrying it (root cause B: Cisco retry loop).
_failed_urls_this_run: dict = {}
_URL_FAILURE_LIMIT = 2


def _reset_run_state():
    """Clear per-run caches. Called at the start of every run()."""
    _failed_urls_this_run.clear()


def _record_url_failure(url: str) -> int:
    """Increment and return the failure count for a URL in this run."""
    _failed_urls_this_run[url] = _failed_urls_this_run.get(url, 0) + 1
    return _failed_urls_this_run[url]


def _url_exhausted(url: str) -> bool:
    """True once a URL has hit the per-run failure limit."""
    return _failed_urls_this_run.get(url, 0) >= _URL_FAILURE_LIMIT

_DEAD_SESSION_MARKERS = (
    "invalid session id", "tab crashed", "no such window",
    "session deleted", "not connected to devtools",
    "connection refused", "failed to establish a new connection",
    "max retries exceeded",
)


def _is_dead_session(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(m in msg for m in _DEAD_SESSION_MARKERS)


def _rebuild_driver(old_driver, headless: bool = False):
    try:
        old_driver.quit()
    except Exception:
        pass
    time.sleep(2)
    return build_driver(headless=headless)
BASE_URL = "https://www.naukri.com"
EVIDENCE_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "logs", "evidence")

JOB_TITLES = [
    # ---- Priority 1: Networking QA / test automation ----
    "Network QA Engineer",
    "Network Automation Engineer",
    "Network Test Engineer",
    "Network Test Automation Engineer",
    "Network Validation Engineer",
    "Network Protocol Test Engineer",
    "Network Infrastructure Test Engineer",
    "SDET networking",
    "Network Verification Engineer",
    "Data Center Network Test Engineer",
    # ---- Priority 2: Network security / cybersecurity ----
    "Network Security Test Engineer",
    "Security Test Engineer",
    "Security QA Engineer",
    "Cyber Security Test Engineer",
    "Security Automation Engineer",
    "Firewall Test Engineer",
    "Penetration Testing Engineer",
    "Network Security Engineer",
    "Cybersecurity Engineer",
    "Security Validation Engineer",
    # ---- Priority 3: Core SDET / QA-automation (candidate's primary profile) ----
    "SDET",
    "Software Development Engineer in Test",
    "QA Automation Engineer",
    "Test Automation Engineer",
    "Python Automation Engineer",
    "Automation Test Engineer",
]

CONFIRM_PHRASES = [
    "application submitted", "successfully applied", "you have applied",
    "applied to", "application sent",
]


def _clean_profile_locks(profile_dir: str):
    """Remove stale Chrome lock files left by crashed sessions."""
    # Singleton locks (process-level)
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        p = os.path.join(profile_dir, name)
        if os.path.exists(p) or os.path.islink(p):
            try:
                os.remove(p)
            except OSError:
                pass
    # LevelDB LOCK files (database-level) — remove all recursively
    for root, _dirs, files in os.walk(profile_dir):
        for fname in files:
            if fname == "LOCK":
                try:
                    os.remove(os.path.join(root, fname))
                except OSError:
                    pass


def build_driver(headless: bool = False):
    profile_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "chrome_profiles", "naukri")
    os.makedirs(profile_dir, exist_ok=True)
    _clean_profile_locks(profile_dir)

    opts = Options()
    opts.add_argument(f"--user-data-dir={profile_dir}")
    if headless:
        opts.add_argument("--headless=new")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--window-size=1400,900")
    # Suppress crash-restore dialog that can hang headless/automated sessions
    opts.add_argument("--no-restore-last-session")
    opts.add_argument("--disable-session-crashed-bubble")

    try:
        driver = webdriver.Chrome(options=opts)
        return driver
    except WebDriverException:
        # Profile may be corrupt/locked — fall back to a repo-local profile.
        logger.warning("Naukri: profile failed to start, using fallback profile")
        fallback_dir = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "chrome_profiles",
            "naukri_fallback",
        )
        os.makedirs(fallback_dir, exist_ok=True)
        _clean_profile_locks(fallback_dir)
        opts2 = Options()
        opts2.add_argument(f"--user-data-dir={fallback_dir}")
        if headless:
            opts2.add_argument("--headless=new")
        opts2.add_argument("--no-sandbox")
        opts2.add_argument("--disable-dev-shm-usage")
        opts2.add_argument("--disable-gpu")
        opts2.add_argument("--window-size=1400,900")
        opts2.add_argument("--no-restore-last-session")
        return webdriver.Chrome(options=opts2)


def _is_logged_in(driver) -> bool:
    url = driver.current_url
    if "nlogin/login" in url:
        return False
    if "mnjuser" in url or "/dashboard" in url:
        return True
    # Check page source for Login button — most reliable signal
    try:
        page = driver.page_source
        # If Login/Register nav buttons visible → NOT logged in
        if 'id="login_Layer"' in page or '>Login<' in page or '>Register<' in page:
            # But also check if we're logged in with a profile icon
            if 'nI-gNb-info' not in page and 'view-profile' not in page.lower():
                return False
        # Look for user profile indicators
        els = driver.find_elements(By.CSS_SELECTOR,
            ".nI-gNb-info, .view-profile-wrapper, "
            "[class*='nI-gNb'][class*='usr'], [data-ga-track*='profile']"
        )
        return bool(els)
    except Exception:
        return False


def login(driver, email: str, password: str) -> bool:
    """Verify session or re-login. Returns True only if session verified."""
    logger.info("Naukri: checking session...")
    driver.get(f"{BASE_URL}/mnjuser/homepage")
    time.sleep(3)
    if _is_logged_in(driver):
        logger.info("✅ Naukri: existing session reused.")
        return True

    logger.info("Naukri: session expired — logging in fresh...")
    driver.get(f"{BASE_URL}/nlogin/login")
    time.sleep(3)
    wait = WebDriverWait(driver, 20)
    try:
        email_field = wait.until(EC.visibility_of_element_located((By.ID, "usernameField")))
        email_field.click()
        time.sleep(0.4)
        email_field.clear()
        for ch in email:
            email_field.send_keys(ch)
            time.sleep(0.05)
        time.sleep(0.5)

        pwd_field = wait.until(EC.visibility_of_element_located((By.ID, "passwordField")))
        pwd_field.click()
        time.sleep(0.4)
        pwd_field.clear()
        for ch in password:
            pwd_field.send_keys(ch)
            time.sleep(0.05)
        time.sleep(0.5)

        # Click Login button — try multiple strategies
        clicked = False
        # Strategy 1: button with type=submit not containing OTP
        for btn in driver.find_elements(By.XPATH, "//button[@type='submit']"):
            if btn.is_displayed() and "OTP" not in (btn.text or ""):
                btn.click()
                clicked = True
                break
        # Strategy 2: any visible Login button
        if not clicked:
            for btn in driver.find_elements(By.XPATH, "//button[contains(text(),'Login')]"):
                if btn.is_displayed() and "OTP" not in btn.text:
                    try:
                        driver.execute_script("arguments[0].click();", btn)
                        clicked = True
                        break
                    except Exception:
                        pass
        # Strategy 3: JS form submit
        if not clicked:
            try:
                driver.execute_script("document.querySelector('form').submit();")
                clicked = True
            except Exception:
                pass

        if not clicked:
            logger.error("❌ Naukri: could not find/click login button")
            driver.save_screenshot("logs/naukri_login_fail.png")
            return False

        # Wait for redirect after login
        time.sleep(6)
        logger.info("Naukri: post-login URL: %s", driver.current_url)

        # Check for OTP/CAPTCHA — do NOT bypass, just log and fail gracefully
        page = driver.page_source.lower()
        if "otp" in page or "one time password" in page:
            logger.warning("⚠️  Naukri: OTP challenge detected — manual login required once")
            driver.save_screenshot("logs/naukri_otp_required.png")
            # Wait up to 60s for user to complete OTP manually
            for _ in range(12):
                time.sleep(5)
                if _is_logged_in(driver):
                    logger.info("✅ Naukri: OTP completed — session active.")
                    return True
            return False

    except (TimeoutException, NoSuchElementException) as e:
        driver.save_screenshot("logs/naukri_login_fail.png")
        logger.error("❌ Naukri: login form error: %s", e)
        return False

    if _is_logged_in(driver):
        logger.info("✅ Naukri: login successful.")
        return True

    logger.error("❌ Naukri: login could not be verified. URL: %s", driver.current_url)
    driver.save_screenshot("logs/naukri_login_fail.png")
    return False


_JOB_HREF_PATTERNS = ("job-listings", "/jobs/", "-jobs-in-", "jobId=", "/job/")
_SEARCH_PAGE_LIMIT = 3
_STALE_DESC_LEN = 800
_PROMISING_REFRESH_TERMS = (
    "network", "networking", "protocol", "firewall", "security", "sdwan",
    "sd-wan", "l2", "l3", "routing", "switching", "sdet", "test", "qa",
    "automation", "validation", "wireshark", "ixia", "spirent", "python",
)


def _is_job_href(href: str) -> bool:
    if not href or "naukri.com" not in href:
        return False
    return any(p in href for p in _JOB_HREF_PATTERNS)


_FETCH_INTERCEPTOR = """
    (function() {
        const _orig = window.fetch;
        window._naukriJobDetails = null;
        window._naukriJobDetailsUrl = null;
        window.fetch = async function(...args) {
            const url = args[0] instanceof Request ? args[0].url : String(args[0]);
            const resp = await _orig.apply(this, args);
            if (url.includes('jobapi/v3/search') || url.includes('jobapi/v4/')) {
                const clone = resp.clone();
                clone.text().then(body => {
                    window._naukriJobDetails = body;
                    window._naukriJobDetailsUrl = url;
                }).catch(() => {});
            }
            return resp;
        };
    })();
"""

_DETAIL_INTERCEPTOR = """
    (function() {
        const _orig = window.fetch;
        window._naukriDetailBody = null;
        window._naukriDetailUrl = null;
        window.fetch = async function(...args) {
            const url = args[0] instanceof Request ? args[0].url : String(args[0]);
            const resp = await _orig.apply(this, args);
            if (url.includes('/jobapi/v4/job/')) {
                const clone = resp.clone();
                clone.text().then(body => {
                    window._naukriDetailBody = body;
                    window._naukriDetailUrl = url;
                }).catch(() => {});
            }
            return resp;
        };
    })();
"""


def _search_url(title: str, page: int = 1) -> str:
    slug = title.lower().replace(" ", "-")
    page_suffix = "" if page <= 1 else f"-{page}"
    return f"{BASE_URL}/{slug}-jobs{page_suffix}?experience=3"


def _parse_search_body(body: str, title: str) -> list:
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        logger.warning("  Naukri: API body not JSON for '%s'", title)
        return []

    jobs = data.get("jobDetails", [])
    logger.info("  Naukri: API returned %s/%s jobs for '%s'",
                len(jobs), data.get("noOfJobs", "?"), title)

    results = []
    seen_urls = set()
    for j in jobs:
        jd_url = j.get("jdURL") or j.get("jobDetailUrl") or ""
        if not jd_url:
            continue
        if jd_url.startswith("/"):
            jd_url = "https://www.naukri.com" + jd_url
        jd_url = jd_url.split("?")[0]
        if jd_url in seen_urls:
            continue
        seen_urls.add(jd_url)

        # Extract location
        loc = j.get("location", [])
        if isinstance(loc, list):
            location = ", ".join(l.get("label", "") for l in loc if isinstance(l, dict))
        elif isinstance(loc, dict):
            location = loc.get("label", "")
        else:
            location = str(loc) if loc else ""

        # Extract experience
        exp = j.get("experience", {})
        if isinstance(exp, dict):
            experience = exp.get("text", "") or f"{exp.get('min','')} - {exp.get('max','')} yrs"
        else:
            experience = str(exp) if exp else ""

        # Description from API (may be HTML or snippet)
        placeholders = j.get("placeholders") or []
        placeholder_desc = ""
        if placeholders and isinstance(placeholders[0], dict):
            placeholder_desc = placeholders[0].get("label", "")
        desc = j.get("jobDescription", "") or j.get("jobDesc", "") or placeholder_desc
        skills = j.get("tagsAndSkills", "") or j.get("skills", "") or ""

        results.append({
            "url": jd_url,
            "title": j.get("title", ""),
            "company": j.get("companyName", "") or j.get("orgName", ""),
            "location": location,
            "experience": experience,
            "skills": skills,
            "description": desc,
        })
    return results


def _dom_search_results(driver, title: str) -> list:
    logger.warning("  Naukri: fetch interceptor missed API call for '%s', falling back to DOM", title)
    # Detect anti-bot / captcha pages — they render no job links
    try:
        page_text = (driver.title + " " + driver.page_source[:3000]).lower()
        if any(s in page_text for s in
               ["captcha", "verify you are", "access denied", "are you a robot",
                "unusual traffic", "security check", "blocked"]):
            logger.warning("  Naukri: anti-bot/captcha page detected — stopping portal")
            raise PortalBlocked("Naukri anti-bot page on DOM fallback")
    except PortalBlocked:
        raise
    except Exception:
        pass
    all_anchors = driver.find_elements(By.TAG_NAME, "a")
    seen_hrefs = set()
    dom_results = []
    for a in all_anchors:
        try:
            href = a.get_attribute("href") or ""
        except StaleElementReferenceException:
            continue
        href = href.split("?")[0]
        if _is_job_href(href) and href not in seen_hrefs:
            seen_hrefs.add(href)
            dom_results.append({"url": href, "title": "", "company": "",
                                "location": "", "experience": "",
                                "skills": "", "description": ""})
    logger.info("  Naukri: DOM fallback found %d links for '%s'", len(dom_results), title)
    return dom_results


def _search_jobs_page(driver, title: str, limiter: RateLimiter, page: int) -> list:
    url = _search_url(title, page)

    # Remove any previously registered interceptor to prevent script accumulation
    # across search terms (Page.addScriptToEvaluateOnNewDocument is additive).
    _prev_id = getattr(driver, "_naukri_interceptor_id", None)
    if _prev_id:
        try:
            driver.execute_cdp_cmd("Page.removeScriptToEvaluateOnNewDocument",
                                   {"identifier": _prev_id})
        except Exception:
            pass
    result = driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument",
                                    {"source": _FETCH_INTERCEPTOR})
    driver._naukri_interceptor_id = result.get("identifier", "")
    try:
        driver.execute_script("window._naukriJobDetails = null;")
        driver.execute_script("window._naukriJobDetailsUrl = null;")
    except WebDriverException:
        pass

    limiter.wait()
    driver.get(url)

    # Poll up to 20s for the interceptor to capture the jobapi/v3/search response
    body = None
    for _ in range(20):
        time.sleep(1)
        body = driver.execute_script("return window._naukriJobDetails;")
        if body:
            break

    if not body:
        # Interceptor missed the call (e.g. interceptor not yet active) —
        # fall back to reading job links directly from the DOM anchors
        return _dom_search_results(driver, title)

    if limiter.check_response_text(body[:3000]):
        raise PortalBlocked("Naukri bot wall on search")

    return _parse_search_body(body, title)


def _search_jobs_api_page(driver, api_url: str, title: str, limiter: RateLimiter,
                          page: int) -> list:
    if not api_url:
        return []
    limiter.wait()
    body = driver.execute_async_script("""
        const rawUrl = arguments[0];
        const pageNo = arguments[1];
        const cb = arguments[arguments.length - 1];
        try {
            const u = new URL(rawUrl, window.location.origin);
            u.searchParams.set('pageNo', String(pageNo));
            u.searchParams.set('noOfResults', u.searchParams.get('noOfResults') || '20');
            fetch(u.toString(), {credentials: 'include'})
                .then(r => r.text())
                .then(t => cb(t))
                .catch(e => cb('ERROR:' + e.message));
        } catch (e) {
            cb('ERROR:' + e.message);
        }
    """, api_url, page)
    if not body or body.startswith("ERROR:"):
        logger.warning("  Naukri: API page %d fetch failed for '%s': %s",
                       page, title, body[:120] if body else "empty")
        return []
    if limiter.check_response_text(body[:3000]):
        raise PortalBlocked("Naukri bot wall on search API page")
    return _parse_search_body(body, title)


def search_jobs(driver, title: str, limiter: RateLimiter) -> list:
    results = []
    seen_urls = set()
    api_url = ""
    for page in range(1, _SEARCH_PAGE_LIMIT + 1):
        if page == 1:
            page_results = _search_jobs_page(driver, title, limiter, page)
            try:
                api_url = driver.execute_script("return window._naukriJobDetailsUrl || '';")
            except WebDriverException:
                api_url = ""
        else:
            page_results = _search_jobs_api_page(driver, api_url, title, limiter, page)
        if not page_results:
            break
        new_count = 0
        for job in page_results:
            url = job.get("url", "")
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            results.append(job)
            new_count += 1
        logger.info("  Naukri: page %d added %d new jobs for '%s'", page, new_count, title)
        if new_count == 0:
            break
    return results


def _promising_for_refresh(api_job: dict, existing: dict = None) -> bool:
    text = " ".join(str(x or "") for x in [
        api_job.get("title"), api_job.get("company"), api_job.get("description"),
        api_job.get("skills"), (existing or {}).get("title"),
        (existing or {}).get("description"),
    ]).lower()
    return any(term in text for term in _PROMISING_REFRESH_TERMS)


def _needs_duplicate_refresh(existing: dict, api_job: dict, min_score: float) -> bool:
    """True when an existing Naukri row should be enriched/re-scored.

    Older runs stored many promising one-click Naukri rows with empty/snippet
    descriptions, then the duplicate short-circuit preserved LOW_SCORE forever.
    Only refresh non-terminal rows; never re-open SUBMITTED/APPLYING/UNKNOWN.
    """
    if not existing:
        return False
    if existing.get("application_status") in {"SUBMITTED", "APPLYING", "UNKNOWN"}:
        return False
    if not _promising_for_refresh(api_job, existing):
        return False
    desc_len = len(existing.get("description") or "")
    score = existing.get("match_score") or 0
    status = existing.get("eligibility_status") or ""
    method = existing.get("application_method") or ""
    if method == AppMethod.EXTERNAL.value and existing.get("application_status") == "MANUAL_REVIEW":
        return False
    return (
        desc_len < _STALE_DESC_LEN
        or score < min_score
        or status in {"LOW_SCORE", "HARD_REJECT", "REVIEW", "INELIGIBLE"}
        or method == AppMethod.UNKNOWN.value
    )


def _upsert_scored_naukri_job(detail: dict, source_id: str, canonical: str,
                              job_hash: str, application_status: str = "NOT_STARTED"):
    result = score_job(detail["title"], detail["description"],
                       detail["location"], detail["experience"])
    job_id = store.upsert_job({
        "portal": PORTAL,
        "source_job_id": source_id,
        "canonical_url": canonical,
        "company": detail["company"],
        "title": detail["title"],
        "location": detail["location"],
        "remote_type": detail.get("remote_type", "UNKNOWN"),
        "experience_required": detail["experience"],
        "description": detail["description"][:5000],
        "skills": result["skills"],
        "job_hash": job_hash,
        "application_method": detail.get("method", "UNKNOWN"),
        "match_score": result["total"],
        "automation_fit": result["automation_fit"],
        "network_security_fit": result["network_security_fit"],
        "match_reasons": result["match_reasons"],
        "rejection_reasons": result["rejection_reasons"],
        "eligibility_status": result["eligibility"],
        "application_status": application_status,
    })
    if result["eligibility"] == "ELIGIBLE":
        store.update_job_state(job_id, JobState.ELIGIBLE.value)
    elif result["total"] > 0:
        store.update_job_state(job_id, JobState.SCORED.value)
    return job_id, result


def _safe_text(driver, selector: str) -> str:
    try:
        return driver.find_element(By.CSS_SELECTOR, selector).text.strip()
    except (NoSuchElementException, StaleElementReferenceException):
        return ""


def _strip_html(text: str) -> str:
    text = text or ""
    text = re.sub(r"(?i)<br\\s*/?>", "\n", text)
    text = re.sub(r"(?i)</(p|div|li|ul|ol|strong|span|h\\d)>", "\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = (text.replace("&nbsp;", " ").replace("&amp;", "&")
            .replace("&lt;", "<").replace("&gt;", ">"))
    return re.sub(r"[ \\t\\r\\f\\v]+", " ", text).strip()


def _method_from_apply_type(apply_type: str, hide_apply: bool = False) -> str:
    if hide_apply:
        return AppMethod.UNKNOWN.value
    apply_type = (apply_type or "").lower()
    if "company" in apply_type:
        return AppMethod.EXTERNAL.value
    if "quick" in apply_type or "apply" in apply_type:
        return AppMethod.ONE_CLICK.value
    return AppMethod.UNKNOWN.value


def _detail_from_api_body(body: str, url: str):
    if not body:
        return None
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return None
    jd = data.get("jobDetails") or data.get("jobDetail") or {}
    if not jd:
        return None

    company_detail = jd.get("companyDetail") or {}
    locs = jd.get("locations") or jd.get("location") or []
    if isinstance(locs, list):
        location = ", ".join(
            (l.get("label") or l.get("name") or "").strip()
            for l in locs if isinstance(l, dict) and (l.get("label") or l.get("name"))
        )
    elif isinstance(locs, dict):
        location = locs.get("label") or locs.get("name") or ""
    else:
        location = str(locs or "")

    min_exp = jd.get("minimumExperience")
    max_exp = jd.get("maximumExperience")
    if min_exp is not None and max_exp is not None:
        experience = f"{min_exp}-{max_exp} Yrs"
    else:
        experience = jd.get("experienceText") or jd.get("experience") or ""

    raw_desc = _strip_html(jd.get("description") or jd.get("jobDescription") or "")
    skills = jd.get("tagsAndSkills") or jd.get("keySkills") or ""
    if isinstance(skills, list):
        skills = ", ".join(str(s) for s in skills)
    description = raw_desc
    if skills:
        description = f"{description}\nSkills: {skills}".strip()

    method = _method_from_apply_type(jd.get("jobApplyType"), jd.get("hideApplyButton"))
    remote_type = "REMOTE" if "remote" in f"{location} {description[:500]}".lower() else "UNKNOWN"

    return {
        "url": url,
        "title": jd.get("title") or jd.get("jobTitle") or "",
        "company": (company_detail.get("name") or jd.get("companyName")
                    or jd.get("staticCompanyName") or ""),
        "location": location,
        "experience": experience,
        "description": description,
        "remote_type": remote_type,
        "method": method,
    }


def scrape_job_details(driver, url: str, limiter: RateLimiter):
    try:
        driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": _DETAIL_INTERCEPTOR})
        try:
            driver.execute_script("window._naukriDetailBody = null; window._naukriDetailUrl = null;")
        except WebDriverException:
            pass
        limiter.wait()
        driver.get(url)
        WebDriverWait(driver, 25).until(lambda d: (
            d.execute_script("return !!window._naukriDetailBody;")
            or len(d.find_element(By.TAG_NAME, "body").text) > 500
        ))
        # Let JS finish populating skeleton loaders before reading text
        time.sleep(1.5)
    except TimeoutException:
        if limiter.check_response_text(driver.page_source[:5000]):
            raise PortalBlocked("Naukri bot wall on detail")
        logger.warning("  Naukri: detail timeout %s", url)
        return None
    except WebDriverException as e:
        if _is_dead_session(e):
            raise  # propagate so run() can restart the driver
        logger.warning("  Naukri: detail error %s: %s", url, e)
        return None

    api_body = ""
    try:
        api_body = driver.execute_script("return window._naukriDetailBody || '';")
    except WebDriverException:
        api_body = ""
    api_detail = _detail_from_api_body(api_body, url)
    if api_detail and api_detail.get("title"):
        logger.debug("  Naukri: detail API enriched %s (method %s, desc %d)",
                     api_detail["title"], api_detail.get("method"),
                     len(api_detail.get("description") or ""))
        return api_detail

    body_text = ""
    try:
        body_text = driver.find_element(By.TAG_NAME, "body").text.strip()
    except Exception:
        body_text = ""

    title = (_safe_text(driver, "h1.jd-header-title") or _safe_text(driver, "h1")
             or (body_text.splitlines()[0].strip() if body_text else ""))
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
            description = body_text[:3000]
    if not description and body_text:
        description = body_text[:3000]

    method = "EXTERNAL"
    if driver.find_elements(By.ID, "apply-button") or driver.find_elements(
            By.XPATH, "//button[normalize-space(.)='Apply' or contains(translate(normalize-space(.),'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'quick apply')]"):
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


def _classify_method_on_page(driver) -> str:
    """Classify the apply method for the currently-loaded Naukri job page.

    Returns one of ONE_CLICK / EXTERNAL / UNAVAILABLE.
    Assumes the page is already loaded.
    """
    # External "Apply on company site" takes precedence — never auto-submit it.
    if driver.find_elements(
            By.XPATH,
            "//button[contains(translate(.,'ABCDEFGHIJKLMNOPQRSTUVWXYZ',"
            "'abcdefghijklmnopqrstuvwxyz'),'company site')]"):
        return AppMethod.EXTERNAL.value
    if driver.find_elements(By.ID, "apply-button") or driver.find_elements(
            By.XPATH,
            "//button[normalize-space(.)='Apply' or "
            "contains(translate(normalize-space(.),'ABCDEFGHIJKLMNOPQRSTUVWXYZ',"
            "'abcdefghijklmnopqrstuvwxyz'),'quick apply')]"):
        return AppMethod.ONE_CLICK.value
    # Already-applied jobs also show no fresh apply button.
    return AppMethod.UNAVAILABLE.value


def resolve_application_method(driver, url: str, limiter: RateLimiter) -> str:
    """Load a job page and classify the apply method before we ever auto-apply.

    Returns ONE_CLICK / EXTERNAL / UNAVAILABLE, or UNKNOWN if the page could not
    be loaded (so the caller keeps the job for manual review, never guesses).
    Honors the per-run failed-URL cache (root cause B).
    """
    if _url_exhausted(url):
        logger.info("  Naukri: URL exhausted this run, not resolving: %s", url)
        return AppMethod.UNKNOWN.value
    try:
        limiter.wait()
        driver.get(url)
        WebDriverWait(driver, 20).until(EC.presence_of_element_located(
            (By.CSS_SELECTOR, "h1, button, section.job-desc, div[class*='job-desc']")))
        time.sleep(1.5)
    except TimeoutException:
        if limiter.check_response_text(driver.page_source[:5000]):
            raise PortalBlocked("Naukri bot wall on method resolution")
        n = _record_url_failure(url)
        logger.warning("  Naukri: method-resolution timeout (%d) %s", n, url)
        return AppMethod.UNKNOWN.value
    except WebDriverException as e:
        if _is_dead_session(e):
            raise
        _record_url_failure(url)
        logger.warning("  Naukri: method-resolution error %s: %s", url, e)
        return AppMethod.UNKNOWN.value
    return _classify_method_on_page(driver)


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


def _applied_badge_present(driver) -> bool:
    """True if an 'Applied' badge is shown and no fresh apply button remains."""
    has_fresh_apply_btn = False
    apply_like = driver.find_elements(By.ID, "apply-button")
    apply_like.extend(driver.find_elements(
        By.XPATH,
        "//button[contains(translate(normalize-space(.),'ABCDEFGHIJKLMNOPQRSTUVWXYZ',"
        "'abcdefghijklmnopqrstuvwxyz'),'quick apply') or normalize-space(.)='Apply' "
        "or contains(translate(normalize-space(.),'ABCDEFGHIJKLMNOPQRSTUVWXYZ',"
        "'abcdefghijklmnopqrstuvwxyz'),'applied')]"
    ))
    for btn in apply_like:
        try:
            txt = btn.text.strip().lower()
            if "applied" in txt:
                return True
            if "apply" in txt and "company site" not in txt:
                has_fresh_apply_btn = True
        except StaleElementReferenceException:
            continue
    if has_fresh_apply_btn:
        return False
    for el in driver.find_elements(
            By.XPATH,
            "//*[contains(translate(normalize-space(.),'APPLIED','applied'),'applied')]"):
        try:
            txt = el.text.strip().lower()
        except StaleElementReferenceException:
            continue
        if txt in ("applied", "you have applied") or txt.startswith("applied"):
            return True
    return False


def _verify_submission(driver, timeout: float = 8.0, job_url: str = None):
    """Wait up to ``timeout`` seconds for a positive submission signal.

    Returns (confirmation_text, ""). Success signals, in order:
      * a confirmation phrase in the page,
      * URL change to a confirmation / recommended-jobs page,
      * absence of #apply-button + presence of an 'Applied' badge,
      * (authoritative) reloading ``job_url`` shows Naukri's 'Applied' badge.
    Returns ("", "") if none appears — caller must treat this as UNKNOWN.
    """
    start_url = ""
    try:
        start_url = driver.current_url
    except WebDriverException:
        pass
    deadline = time.time() + timeout
    while time.time() < deadline:
        conf = _confirmation_text(driver)
        if conf:
            return conf, ""
        try:
            cur = driver.current_url
        except WebDriverException:
            cur = start_url
        if cur != start_url and any(
                k in cur.lower() for k in ("applied", "confirm", "success",
                                            "thankyou", "recommendedjobs")):
            # Redirected to a post-apply page — confirm via the job page badge.
            break
        if _applied_badge_present(driver):
            return "applied", ""
        time.sleep(0.6)

    # Authoritative check: reload the original job page and read the persistent
    # 'Applied' badge (Naukri's own record). This is the source of truth.
    if job_url:
        try:
            driver.get(job_url)
            time.sleep(2.5)
            if _applied_badge_present(driver):
                return "applied (verified via Applied badge)", ""
        except WebDriverException:
            pass
    return "", ""


# Answers loaded from environment — same keys as linkedin_scraper._PROFILE
_NAUKRI_PROFILE = {
    "name":                  os.getenv("APPLICANT_NAME", ""),
    "phone":                 os.getenv("APPLICANT_PHONE", ""),
    "city":                  os.getenv("APPLICANT_CITY", ""),
    "country":               os.getenv("APPLICANT_COUNTRY", "India"),
    "experience_years":      os.getenv("APPLICANT_EXPERIENCE_YEARS", ""),
    "current_ctc":           os.getenv("APPLICANT_CURRENT_CTC", ""),
    "expected_ctc":          os.getenv("APPLICANT_EXPECTED_CTC", ""),
    "notice_period":         os.getenv("APPLICANT_NOTICE_PERIOD", ""),
    "willing_to_relocate":   os.getenv("APPLICANT_WILLING_TO_RELOCATE", ""),
    "authorized_to_work":    os.getenv("APPLICANT_AUTHORIZED_TO_WORK", ""),
    "requires_sponsorship":  os.getenv("APPLICANT_REQUIRES_SPONSORSHIP", ""),
}

# Policies: MANUAL_REVIEW means leave blank (never guess)
_MANUAL_REVIEW_KEYS = {"current_ctc", "expected_ctc", "notice_period",
                        "willing_to_relocate", "authorized_to_work", "requires_sponsorship"}

_NAUKRI_LABEL_MAP = [
    (["phone", "mobile", "contact number"],                    "phone"),
    (["city", "current city", "current location", "location"], "city"),
    (["country"],                                              "country"),
    (["years of experience", "total experience", "how many years", "years exp",
      "experience (in years)"],                                "experience_years"),
    # Policy-controlled fields — only filled if env var is explicitly set
    (["current ctc", "current salary", "ctc (in lpa)"],        "current_ctc"),
    (["expected ctc", "expected salary", "ectc"],              "expected_ctc"),
    (["notice period", "notice (in days)"],                    "notice_period"),
    (["willing to relocate", "open to relocation"],            "willing_to_relocate"),
    (["visa sponsorship", "require sponsorship"],              "requires_sponsorship"),
    (["work authorization", "authorized to work"],             "authorized_to_work"),
]


def _naukri_answer_for_label(label_text: str, options=None):
    """Return the answer for a label fragment, or None if uncertain / policy blocks it.

    1. Try the deterministic profile map (fast, exact).
    2. Fall back to the NVIDIA NIM LLM for unmapped, non-sensitive questions —
       grounded in the CV. Sensitive fields (CTC/notice/visa/…) always stay blank.
    """
    lt = label_text.lower().strip()
    for keys, profile_key in _NAUKRI_LABEL_MAP:
        if any(k in lt for k in keys):
            if profile_key in _MANUAL_REVIEW_KEYS and not _NAUKRI_PROFILE[profile_key]:
                logger.info("  Naukri form: MANUAL_REVIEW (not set) for %r", lt[:60])
                return None
            return _NAUKRI_PROFILE[profile_key] or None

    # Unmapped question → ask the LLM (guardrailed: returns None for sensitive).
    if _llm is not None and lt:
        try:
            if _llm.is_sensitive(lt):
                return None
            ans = _llm.answer_question(label_text, options=options)
            if ans:
                logger.info("  Naukri form: LLM answered %r → %r", lt[:50], str(ans)[:50])
                return ans
        except Exception as exc:  # noqa: BLE001
            logger.debug("  Naukri form LLM fallback failed: %s", exc)
    return None


def _fill_naukri_form(driver) -> None:
    """Fill visible form fields in the Naukri apply overlay.

    Security: CTC / notice / visa / relocation left blank unless the env var
    is explicitly set. Never guessed.
    """
    # Text inputs
    try:
        inputs = driver.find_elements(By.CSS_SELECTOR,
            ".chatbot_DrawerContent input[type='text'], "
            ".apply-modal input[type='text'], "
            "form.applyForm input[type='text'], "
            "div[class*='applyWrapper'] input[type='text']"
        )
        for inp in inputs:
            try:
                placeholder = (inp.get_attribute("placeholder") or "").lower()
                label_text = ""
                try:
                    label_text = inp.find_element(
                        By.XPATH, "ancestor::div[1]/preceding-sibling::label[1]"
                    ).text.lower()
                except Exception:
                    pass
                question = (placeholder or label_text).strip()
                if not question or inp.get_attribute("value"):
                    continue
                val = _naukri_answer_for_label(question)
                if val:
                    inp.clear()
                    inp.send_keys(val)
            except StaleElementReferenceException:
                continue
    except Exception as exc:
        logger.debug("  Naukri _fill_naukri_form inputs: %s", exc)

    # Radio buttons — only click if answer is known and unambiguous
    try:
        radios = driver.find_elements(By.CSS_SELECTOR,
            ".chatbot_DrawerContent input[type='radio'], "
            ".apply-modal input[type='radio']"
        )
        for radio in radios:
            try:
                if radio.is_selected():
                    continue
                radio_id = radio.get_attribute("id") or ""
                label_text = ""
                if radio_id:
                    try:
                        label_text = driver.find_element(
                            By.XPATH, f"//label[@for='{radio_id}']"
                        ).text.lower()
                    except Exception:
                        pass
                val = _naukri_answer_for_label(label_text)
                radio_val = (radio.get_attribute("value") or "").lower()
                if val and radio_val and radio_val in val.lower():
                    radio.click()
            except StaleElementReferenceException:
                continue
    except Exception as exc:
        logger.debug("  Naukri _fill_naukri_form radios: %s", exc)


def attempt_apply(driver, job_detail: dict):
    """Return (status, confirmation_text, evidence_path, reason).

    status in SUBMITTED / UNKNOWN / FAILED. SUBMITTED requires verified text.
    reason: 'external' | 'no_button' | 'error' | None
    Only ONE_CLICK / UNKNOWN method jobs are attempted; EXTERNAL skipped.
    """
    source_id = job_detail["source_job_id"]
    if job_detail.get("method") == "EXTERNAL":
        return "FAILED", "", None, "external"
    try:
        driver.get(job_detail["canonical_url"] or job_detail["url"])
        wait = WebDriverWait(driver, 12)
        try:
            apply_btn = wait.until(EC.element_to_be_clickable((
                By.XPATH,
                "//*[@id='apply-button' or (self::button and "
                "(normalize-space(.)='Apply' or contains(translate(normalize-space(.),"
                "'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'quick apply')))]"
            )))
            logger.info("  apply_attempt: found #apply-button, text=%r", apply_btn.text[:60])
        except TimeoutException:
            # Log all visible buttons to diagnose what's on the page
            all_btns = driver.find_elements(By.XPATH, "//button")
            btn_texts = [b.text.strip()[:40] for b in all_btns if b.text.strip()]
            logger.info("  apply_attempt: #apply-button timeout. Visible buttons: %s | URL: %s",
                        btn_texts[:8], driver.current_url[:80])
            btns = driver.find_elements(
                By.XPATH,
                "//button[normalize-space(.)='Apply' or "
                "contains(translate(normalize-space(.),'ABCDEFGHIJKLMNOPQRSTUVWXYZ',"
                "'abcdefghijklmnopqrstuvwxyz'),'quick apply')]"
            )
            if not btns:
                # Detect "Apply on company site" — external redirect, not ONE_CLICK
                ext_btns = driver.find_elements(
                    By.XPATH, "//button[contains(translate(.,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'company site')]"
                )
                if ext_btns:
                    logger.info("  apply_attempt: external apply button → FAILED (external): %r",
                                ext_btns[0].text.strip()[:60])
                    return "FAILED", "", None, "external"
                evidence = _capture_evidence(driver, source_id)
                logger.warning("  apply_attempt: no Apply button found → FAILED")
                return "FAILED", "", evidence, "no_button"
            apply_btn = btns[0]

        if "company site" in apply_btn.text.lower():
            logger.info("  apply_attempt: button says 'company site' → FAILED (external)")
            return "FAILED", "", None, "external"

        job_page_url = job_detail.get("canonical_url") or job_detail.get("url") \
            or driver.current_url
        apply_btn.click()
        time.sleep(2.5)

        # Case 1: "Quick apply" applies instantly and redirects to the
        # recommended-jobs / "Similar opportunities" page. That redirect IS the
        # success signal — confirm authoritatively by reloading the job page and
        # reading Naukri's persistent 'Applied' badge.
        cur = ""
        try:
            cur = driver.current_url.lower()
        except WebDriverException:
            pass
        if any(k in cur for k in ("recommendedjobs", "similar", "mnjuser")):
            conf, _ = _verify_submission(driver, timeout=6.0, job_url=job_page_url)
            evidence = _capture_evidence(driver, source_id)
            if conf:
                logger.info("✅ Naukri submitted (quick apply): %s @ %s",
                            job_detail["title"], job_detail["company"])
                return "SUBMITTED", conf, evidence, None

        # Case 2: a chatbot / multi-step form appeared — fill and advance it.
        _fill_naukri_form(driver)
        time.sleep(1)
        for _ in range(4):
            # Only click apply/submit controls INSIDE the apply modal/chatbot,
            # never generic "quick apply" buttons on recommended-job cards.
            for xpath in [
                "//*[contains(@class,'chatbot') or contains(@class,'apply-modal') "
                "or contains(@class,'applyWrapper')]"
                "//button[normalize-space(.)='Submit' or normalize-space(.)='Save' "
                "or normalize-space(.)='Confirm' or normalize-space(.)='Apply']",
                "//div[contains(@class,'sendMsg') or contains(@class,'sendMsgbtn')]",
                "//button[normalize-space(.)='Submit']",
                "//button[normalize-space(.)='Confirm']",
            ]:
                btns = driver.find_elements(By.XPATH, xpath)
                for btn in btns:
                    if btn.is_displayed() and btn.is_enabled():
                        _fill_naukri_form(driver)
                        time.sleep(0.5)
                        try:
                            btn.click()
                        except WebDriverException:
                            continue
                        time.sleep(2)
                        break

            conf = _confirmation_text(driver)
            if conf:
                evidence = _capture_evidence(driver, source_id)
                logger.info("✅ Naukri submitted: %s @ %s",
                            job_detail["title"], job_detail["company"])
                return "SUBMITTED", conf, evidence, None
            time.sleep(1)

        # Final verification: reload the job page and read the 'Applied' badge.
        conf, _ = _verify_submission(driver, timeout=8.0, job_url=job_page_url)
        evidence = _capture_evidence(driver, source_id)
        if conf:
            logger.info("✅ Naukri submitted (verified): %s @ %s",
                        job_detail["title"], job_detail["company"])
            return "SUBMITTED", conf, evidence, None
        logger.warning("⚠️ Naukri: applied clicked but no confirmation -> UNKNOWN")
        return "UNKNOWN", "", evidence, None

    except PortalBlocked:
        raise
    except Exception as e:  # noqa: BLE001
        logger.warning("Naukri apply error for %s: %s", job_detail.get("url"), e)
        return "FAILED", "", None, "error"


def run(email: str, password: str, cv_path: str, max_apply: int = 10,
        min_score: float = AUTO_APPLY_MIN, headless: bool = False,
        run_id: str = None, dry_run: bool = False,
        daily_portal_max: int = 15, daily_total_max: int = 30):
    """Main Naukri run. Returns (found, applied, errors)."""
    _reset_run_state()
    driver = build_driver(headless=headless)
    limiter = RateLimiter(PORTAL)
    found, applied, errors, duplicates = 0, 0, 0, 0

    try:
        if not login(driver, email, password):
            store.update_portal_health(PORTAL, login_status="FAILED", inc_error=1)
            logger.error("❌ Naukri: aborting — login not verified. Never search logged-out.")
            return 0, 0, 1
        store.update_portal_health(PORTAL, login_status="OK")

        # Apply-pending queue: process ELIGIBLE ONE_CLICK/UNKNOWN NOT_STARTED jobs
        # from DB directly, without waiting for them to appear in API search results.
        _pq_conn = store.get_conn()
        pending = _pq_conn.execute(
            "SELECT id, source_job_id, canonical_url, title, company, match_score, application_method "
            "FROM jobs WHERE portal=? AND eligibility_status='ELIGIBLE' "
            "AND application_status='NOT_STARTED' AND application_method IN ('ONE_CLICK','UNKNOWN')",
            (PORTAL,),
        ).fetchall()
        _pq_conn.close()
        if pending:
            logger.info("  Naukri: %d pending candidate(s) to apply (ONE_CLICK/UNKNOWN)", len(pending))
        for prow in pending:
            if already_applied(store, prow[0]):
                continue
            if applied >= max_apply:
                break
            if store.daily_limit_reached(PORTAL, daily_portal_max, daily_total_max):
                break
            job_id = prow[0]
            _stored_method = prow[6]  # application_method from DB
            _url = prow[2] or prow[1]

            # Root cause A/C: resolve UNKNOWN method BEFORE ever attempting apply.
            if _stored_method == AppMethod.UNKNOWN.value:
                if dry_run:
                    logger.info("DRY RUN: would resolve method for %s @ %s (currently UNKNOWN)",
                                prow[3], prow[4])
                else:
                    try:
                        resolved = resolve_application_method(driver, _url, limiter)
                    except (PortalBlocked, RateLimitExceeded) as e:
                        logger.warning("Naukri stopping method-resolution (%s)", e)
                        break
                    logger.info("  Naukri: resolved method for %s @ %s → %s",
                                prow[3], prow[4], resolved)
                    if resolved == AppMethod.ONE_CLICK.value:
                        store.update_job_application_state(job_id, last_error=None)
                        _c = store.get_conn()
                        _c.execute("UPDATE jobs SET application_method='ONE_CLICK' WHERE id=?",
                                   (job_id,))
                        _c.commit(); _c.close()
                        store.update_job_state(job_id, JobState.QUEUED.value)
                        _stored_method = AppMethod.ONE_CLICK.value
                        store.write_checkpoint(run_id, job_id, "METHOD_RESOLVED_ONE_CLICK")
                    elif resolved == AppMethod.EXTERNAL.value:
                        # Keep the job (good for manual apply); never auto-submit.
                        _c = store.get_conn()
                        _c.execute(
                            "UPDATE jobs SET application_method='EXTERNAL', "
                            "application_status='MANUAL_REVIEW', "
                            "last_error='external apply (company site)' WHERE id=?",
                            (job_id,))
                        _c.commit(); _c.close()
                        store.write_checkpoint(run_id, job_id, "METHOD_EXTERNAL_SKIP")
                        logger.info("  Naukri pending-queue: EXTERNAL → kept for manual review: %s @ %s",
                                    prow[3], prow[4])
                        continue
                    elif resolved == AppMethod.UNAVAILABLE.value:
                        store.update_app_status(job_id, "MANUAL_REVIEW",
                                                error="no apply button found")
                        store.write_checkpoint(run_id, job_id, "METHOD_UNAVAILABLE")
                        logger.info("  Naukri pending-queue: UNAVAILABLE → MANUAL_REVIEW: %s @ %s",
                                    prow[3], prow[4])
                        continue
                    else:  # UNKNOWN — page load failed; never guess/auto-retry.
                        store.update_app_status(job_id, "MANUAL_REVIEW",
                                                error="method unresolved (page load failed)")
                        store.write_checkpoint(run_id, job_id, "METHOD_UNRESOLVED")
                        logger.info("  Naukri pending-queue: method UNKNOWN → MANUAL_REVIEW: %s @ %s",
                                    prow[3], prow[4])
                        continue

            pdetail = {
                "url": prow[2],
                "canonical_url": prow[2],
                "source_job_id": prow[1],
                "title": prow[3],
                "company": prow[4],
                "method": _stored_method,
            }
            if dry_run:
                logger.info("DRY RUN: would apply (pending) to %s @ %s (score %s, method %s)",
                            prow[3], prow[4], prow[5], _stored_method)
                applied += 1
                continue
            store.update_job_state(job_id, JobState.QUEUED.value)
            store.update_job_application_state(
                job_id, application_status=AppStatus.APPLYING.value,
                application_attempted_at=store.utcnow_iso(),
            )
            store.write_checkpoint(run_id, job_id, AppStatus.APPLYING.value)
            status, conf, evidence, reason = attempt_apply(driver, pdetail)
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
                store.update_job_state(job_id, JobState.DONE.value)
                store.write_checkpoint(run_id, job_id, AppStatus.SUBMITTED.value)
                store.increment_daily(PORTAL)
                applied += 1
                logger.info("✅ Naukri pending-queue submitted: %s @ %s", prow[3], prow[4])
            else:
                if reason == "external":
                    # Job turned out to be external — keep it for manual apply.
                    _c = store.get_conn()
                    _c.execute(
                        "UPDATE jobs SET application_method='EXTERNAL', "
                        "application_status='MANUAL_REVIEW', "
                        "last_error='external apply (company site)' WHERE id=?", (job_id,)
                    )
                    _c.commit()
                    _c.close()
                    store.write_checkpoint(run_id, job_id, "EXTERNAL_MANUAL_REVIEW")
                    logger.info("  Naukri pending-queue: marked EXTERNAL/MANUAL_REVIEW: %s @ %s",
                                prow[3], prow[4])
                else:
                    store.record_application(
                        job_id, PORTAL, status, run_id=run_id, evidence_path=evidence,
                        error=None if status == "UNKNOWN" else "apply failed",
                    )
                    store.update_job_application_state(
                        job_id, application_status=status,
                        verification_status="UNVERIFIED" if status == "UNKNOWN" else "FAILED",
                        last_error=None if status == "UNKNOWN" else "apply failed",
                    )
                    store.update_job_state(job_id, JobState.DONE.value)
                    store.write_checkpoint(run_id, job_id, status)
                logger.warning("⚠️ Naukri pending-queue %s (%s): %s @ %s",
                               status, reason or "", prow[3], prow[4])

        for title in JOB_TITLES:
            try:
                api_jobs = search_jobs(driver, title, limiter)
            except (PortalBlocked, RateLimitExceeded) as e:
                logger.warning("Naukri stopping (%s)", e)
                store.update_portal_health(PORTAL, login_status="THROTTLED", inc_error=1)
                break
            logger.info("  Naukri: %d listings for '%s'", len(api_jobs), title)

            for api_job in api_jobs:
                result = None
                existing = None
                url = api_job["url"]
                source_id = extract_source_job_id(url, PORTAL)
                canonical = normalize_url(url)

                _existing_early = (store.find_job_by_source(PORTAL, source_id)
                                   or store.find_job_by_canonical(canonical))
                if _existing_early:
                    _needs_refresh = _needs_duplicate_refresh(
                        _existing_early, api_job, min_score
                    )
                    _needs_retry = (
                        _existing_early.get("eligibility_status") == "ELIGIBLE"
                        and _existing_early.get("application_status") == "NOT_STARTED"
                        and _existing_early.get("application_method") in ("ONE_CLICK", "UNKNOWN")
                    )
                    if not (_needs_retry or _needs_refresh):
                        duplicates += 1
                        continue
                    # ELIGIBLE+NOT_STARTED or stale LOW_SCORE/HARD_REJECT:
                    # fall through to detail enrichment/re-score/apply.

                # Pre-score from API data (title + skills) before visiting detail page.
                # Skip Tier 4 (HARD_REJECT) jobs entirely — saves detail page requests.
                _api_desc = (api_job.get("description", "") + " " + api_job.get("skills", "")).strip()
                _pre = score_job(api_job["title"], _api_desc,
                                 api_job.get("location", ""), api_job.get("experience", ""))
                if _pre["tier"] == 4:
                    logger.debug("  Naukri pre-score Tier4 skip: %s @ %s",
                                 api_job["title"], api_job.get("company", ""))
                    continue

                # Root cause B: skip URLs that already failed the per-run limit.
                if _url_exhausted(url):
                    logger.info("  Naukri: skipping URL exhausted this run (Cisco-style loop): %s", url)
                    continue

                try:
                    detail = scrape_job_details(driver, url, limiter)
                except (PortalBlocked, RateLimitExceeded) as e:
                    logger.warning("Naukri stopping (%s)", e)
                    break
                except WebDriverException as e:
                    if _is_dead_session(e):
                        logger.warning("Naukri: browser session dead (%s) — restarting driver",
                                       type(e).__name__)
                        driver = _rebuild_driver(driver, headless)
                        if not login(driver, email, password):
                            logger.error("❌ Naukri: re-login failed after crash — stopping.")
                            errors += 1
                            break
                        continue
                    raise

                # If detail page failed, fall back to API data so we can still store the job.
                # For Tier-1 candidates, retry once — they're worth the extra request —
                # but honor the per-run failure cache so we never loop forever (root cause B).
                if not detail or not detail.get("title"):
                    if not api_job.get("title"):
                        continue
                    n_fail = _record_url_failure(url)
                    if _pre["tier"] == 1 and not _url_exhausted(url):
                        logger.info("  Naukri: Tier-1 detail page failed (%d), retrying once: %s",
                                    n_fail, url)
                        time.sleep(5)
                        try:
                            detail = scrape_job_details(driver, url, limiter)
                        except (PortalBlocked, RateLimitExceeded):
                            detail = None
                        except WebDriverException:
                            detail = None
                        if not detail or not detail.get("title"):
                            _record_url_failure(url)
                    if not detail or not detail.get("title"):
                        if _url_exhausted(url):
                            logger.info("  Naukri: URL exhausted → MANUAL_REVIEW, skip rest of run: %s",
                                        url)
                            _mr = store.find_job_by_source(PORTAL, source_id) \
                                or store.find_job_by_canonical(canonical)
                            if _mr:
                                store.update_app_status(
                                    _mr["id"], "MANUAL_REVIEW",
                                    error="detail page repeatedly failed this run")
                            continue
                        logger.debug("  Naukri: detail page failed, using API data for %s", url)
                        detail = {
                            "url": url,
                            "title": api_job["title"],
                            "company": api_job.get("company", ""),
                            "location": api_job.get("location", ""),
                            "experience": api_job.get("experience", ""),
                            "description": _api_desc,
                            "remote_type": "REMOTE" if "remote" in api_job.get("location", "").lower() else "UNKNOWN",
                            "method": "UNKNOWN",
                        }

                job_hash = compute_job_hash(PORTAL, detail["company"], detail["title"])
                dup, reason, existing = is_duplicate(
                    store, PORTAL, source_id, canonical, job_hash
                )
                if dup:
                    refresh_existing = _needs_duplicate_refresh(
                        existing or {}, api_job, min_score
                    )
                    if refresh_existing:
                        job_id, result = _upsert_scored_naukri_job(
                            detail, source_id, canonical, job_hash,
                            application_status=(existing or {}).get(
                                "application_status", "NOT_STARTED"
                            ),
                        )
                        existing = store.get_job(job_id)
                        logger.info(
                            "  Naukri refreshed duplicate: score %s, %s/%s, method %s: %s @ %s",
                            result["total"], result["eligibility"], result["decision"],
                            detail.get("method", "UNKNOWN"), detail["title"], detail["company"],
                        )
                    # Still apply if job is ELIGIBLE but never attempted.
                    # Trust DB's ONE_CLICK if previously verified, else use current detail method.
                    if existing is None:
                        existing = store.find_job_by_source(PORTAL, source_id)
                    _stored_method = (existing or {}).get("application_method", "")
                    _current_method = detail.get("method", "")
                    _method_ok = _current_method == "ONE_CLICK" or _stored_method == "ONE_CLICK"
                    if (existing and existing.get("eligibility_status") == "ELIGIBLE"
                            and existing.get("application_status") == "NOT_STARTED"
                            and _method_ok):
                        job_id = existing["id"]
                        detail["source_job_id"] = source_id
                        detail["canonical_url"] = canonical
                        if _stored_method == "ONE_CLICK":
                            detail["method"] = "ONE_CLICK"
                        # fall through to apply logic below
                    else:
                        duplicates += 1
                        continue
                else:
                    job_id, result = _upsert_scored_naukri_job(
                        detail, source_id, canonical, job_hash
                    )
                    found += 1

                    if (result["decision"] != "AUTO_APPLY"
                            or detail.get("method") != "ONE_CLICK"):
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
                    _score = result["total"] if result is not None else (existing or {}).get("match_score", 0)
                    logger.info("DRY RUN: would apply to %s @ %s (score %d)",
                                detail["title"], detail["company"], _score)
                    applied += 1
                    continue

                detail["source_job_id"] = source_id
                detail["canonical_url"] = canonical
                store.update_job_state(job_id, JobState.QUEUED.value)
                store.update_job_application_state(
                    job_id, application_status=AppStatus.APPLYING.value,
                    application_attempted_at=store.utcnow_iso(),
                )
                store.write_checkpoint(run_id, job_id, AppStatus.APPLYING.value)
                status, conf, evidence, _reason = attempt_apply(driver, detail)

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
                    store.update_job_state(job_id, JobState.DONE.value)
                    store.write_checkpoint(run_id, job_id, AppStatus.SUBMITTED.value)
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
                    store.update_job_state(job_id, JobState.DONE.value)
                    store.write_checkpoint(run_id, job_id, status)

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
