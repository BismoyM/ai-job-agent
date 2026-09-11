"""
LinkedIn scraper + Easy Apply automation (hardened).

Safety guarantees:
  * Login is verified; run aborts if login fails (never applies logged-out).
  * Dedup is checked BEFORE scraping detail and again BEFORE applying.
  * SUBMITTED is written only after confirmation text is verified.
  * If submission cannot be confirmed -> status = UNKNOWN (never retried auto).
  * Every SUBMITTED application captures a screenshot + confirmation text.
  * Respects per-run cap, daily limits, and rate limiting.
  * Never bypasses CAPTCHA / security checks.
"""

import os
import re
import time
import random
import logging
from datetime import datetime, timezone

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait, Select as SeleniumSelect
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.chrome.options import Options
from selenium.common.exceptions import (
    TimeoutException, NoSuchElementException, StaleElementReferenceException,
    ElementClickInterceptedException, WebDriverException,
)

from utils.scorer import score_job, AUTO_APPLY_MIN
from utils.dedup import (
    normalize_url, compute_job_hash, extract_source_job_id, is_duplicate,
    already_applied,
)
from utils.rate_limiter import RateLimiter, PortalBlocked, RateLimitExceeded
import db.store as store
from utils.state_machine import AppStatus, JobState

try:
    from utils import llm
except Exception:  # LLM is optional — never break the scraper if it's missing
    llm = None

logger = logging.getLogger(__name__)

PORTAL = "linkedin"

_DEAD_SESSION_MARKERS = (
    "invalid session id", "tab crashed", "no such window",
    "session deleted", "not connected to devtools",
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
BASE_URL = "https://www.linkedin.com"
EVIDENCE_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "logs", "evidence")

# f_WT values: 1=On-site, 2=Remote, 3=Hybrid. "1%2C2%2C3" = all three.
# Two search passes per query: worldwide remote (P0) + India all work-types (P1-P3).
# The scorer ranks remote-international > India-remote > onsite automatically.
SEARCH_CONFIGS = [
    # --- India — all work types (main market for networking test roles) ---
    {"query": "Network Test Engineer", "location": "India", "f_WT": "1%2C2%2C3"},
    {"query": "Network QA Engineer", "location": "India", "f_WT": "1%2C2%2C3"},
    {"query": "Network Automation Engineer", "location": "India", "f_WT": "1%2C2%2C3"},
    {"query": "Network Validation Engineer", "location": "India", "f_WT": "1%2C2%2C3"},
    {"query": "Protocol Test Engineer", "location": "India", "f_WT": "1%2C2%2C3"},
    {"query": "Network Security Test Engineer", "location": "India", "f_WT": "1%2C2%2C3"},
    {"query": "L2 L3 Test Engineer", "location": "India", "f_WT": "1%2C2%2C3"},
    {"query": "SDET network", "location": "India", "f_WT": "1%2C2%2C3"},
    {"query": "SDET networking security", "location": "India", "f_WT": "1%2C2%2C3"},
    # --- Worldwide remote ---
    {"query": "Network Test Engineer", "location": "Worldwide", "f_WT": "2"},
    {"query": "Network Automation Engineer", "location": "Worldwide", "f_WT": "2"},
    {"query": "Protocol Test Engineer", "location": "Worldwide", "f_WT": "2"},
    {"query": "Network Security Test Engineer", "location": "Worldwide", "f_WT": "2"},
    {"query": "SDET network", "location": "Worldwide", "f_WT": "2"},
    # --- Core SDET / QA-automation (candidate's primary profile per profile.json) ---
    {"query": "SDET", "location": "India", "f_WT": "1%2C2%2C3"},
    {"query": "Software Development Engineer in Test", "location": "India", "f_WT": "1%2C2%2C3"},
    {"query": "QA Automation Engineer", "location": "India", "f_WT": "1%2C2%2C3"},
    {"query": "Test Automation Engineer", "location": "India", "f_WT": "1%2C2%2C3"},
    {"query": "Python Automation Engineer", "location": "India", "f_WT": "1%2C2%2C3"},
    {"query": "SDET", "location": "Worldwide", "f_WT": "2"},
    {"query": "QA Automation Engineer", "location": "Worldwide", "f_WT": "2"},
]

# Backwards-compat alias (some callers/tests may reference JOB_TITLES).
JOB_TITLES = [c["query"] for c in SEARCH_CONFIGS]

CONFIRM_PHRASES = ["application submitted", "applied", "your application was sent"]


def build_driver(headless: bool = False):
    opts = Options()
    # Use a persistent Chrome profile so LinkedIn session survives between runs
    profile_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "chrome_profiles", "linkedin")
    os.makedirs(profile_dir, exist_ok=True)
    # Remove stale Singleton + LevelDB LOCK files that block Chrome on restart
    for lock in ("SingletonLock", "SingletonSocket", "lockfile"):
        lf = os.path.join(profile_dir, lock)
        if os.path.exists(lf) or os.path.islink(lf):
            try:
                os.remove(lf)
            except OSError:
                pass
    for root, _dirs, files in os.walk(profile_dir):
        for fname in files:
            if fname == "LOCK":
                try:
                    os.remove(os.path.join(root, fname))
                except OSError:
                    pass
    # NOTE: LinkedIn detects headless Chrome and blocks login — never use headless
    opts.add_argument(f"--user-data-dir={profile_dir}")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--window-size=1400,900")
    opts.add_argument("--disable-blink-features=AutomationControlled")
    opts.add_argument(
        "--user-agent=Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )
    opts.add_experimental_option("excludeSwitches", ["enable-automation"])
    opts.add_experimental_option("useAutomationExtension", False)
    opts.add_experimental_option("prefs", {
        "credentials_enable_service": False,
        "profile.password_manager_enabled": False,
    })
    driver = webdriver.Chrome(options=opts)
    driver.set_page_load_timeout(60)
    # Patch navigator.webdriver fingerprint
    driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
        "source": (
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
            "window.chrome = { runtime: {} };"
            "Object.defineProperty(navigator, 'plugins', {get: () => [1,2,3]});"
            "Object.defineProperty(navigator, 'languages', {get: () => ['en-US','en']});"
        )
    })
    return driver


def _is_logged_in(driver) -> bool:
    url = driver.current_url
    if any(x in url for x in ["/feed", "/jobs", "/mynetwork", "linkedin.com/in/"]):
        return True
    try:
        driver.find_element(By.CSS_SELECTOR, "img.global-nav__me-photo, .global-nav__me")
        return True
    except NoSuchElementException:
        return False


def login(driver, email: str, password: str) -> bool:
    """Verify session or log in. Returns True only if logged-in state confirmed."""
    logger.info("LinkedIn: checking session...")
    driver.get(f"{BASE_URL}/feed/")
    time.sleep(2)
    if _is_logged_in(driver):
        logger.info("✅ LinkedIn: existing session reused.")
        return True

    logger.info("LinkedIn: logging in...")
    driver.get(f"{BASE_URL}/login")
    def _first_visible(css):
        """Return first visible element matching css, or None."""
        for el in driver.find_elements(By.CSS_SELECTOR, css):
            if el.is_displayed() and el.is_enabled():
                return el
        return None

    wait = WebDriverWait(driver, 15)
    try:
        # LinkedIn randomizes IDs; use type/autocomplete attrs + pick first VISIBLE field
        wait.until(lambda d: _first_visible("input[type='email'], input[autocomplete*='username']"))
        email_field = _first_visible("input[type='email'], input[autocomplete*='username']")
        email_field.click()
        time.sleep(0.3)
        email_field.clear()
        email_field.send_keys(email)
        time.sleep(0.8)

        pwd_field = _first_visible("input[type='password'], input[autocomplete*='password']")
        if not pwd_field:
            raise TimeoutException("password field not found")
        pwd_field.click()
        time.sleep(0.3)
        pwd_field.clear()
        pwd_field.send_keys(password)
        time.sleep(0.8)

        # Try submit button, fall back to Enter key
        try:
            btn = _first_visible("button[type='submit'], button[data-litms-control-urn*='login']")
            if btn:
                btn.click()
            else:
                pwd_field.send_keys(Keys.RETURN)
        except Exception:
            pwd_field.send_keys(Keys.RETURN)
    except TimeoutException:
        driver.save_screenshot("logs/linkedin_login_fail.png")
        logger.error("❌ LinkedIn: login form not found — screenshot at logs/linkedin_login_fail.png")
        return False

    time.sleep(4)
    current = driver.current_url
    # Do NOT bypass CAPTCHA — wait for the human to solve it, then re-verify.
    if any(x in current for x in ["checkpoint", "challenge", "captcha", "security"]):
        logger.warning("⚠️ LinkedIn: verification/CAPTCHA required — approve on your mobile or solve in the browser (waiting up to 3 min)...")
        for _ in range(36):
            time.sleep(5)
            if _is_logged_in(driver):
                logger.info("✅ LinkedIn: verification passed.")
                return True
        logger.error("❌ LinkedIn: verification timed out after 3 min.")
        return False

    if _is_logged_in(driver):
        logger.info("✅ LinkedIn: login successful.")
        return True
    logger.error("❌ LinkedIn: login failed (url=%s).", current)
    return False


def search_jobs(driver, config, limiter: RateLimiter) -> list:
    """Return a list of unique job detail URLs for a search config.

    `config` may be a SEARCH_CONFIGS dict or a plain title string (back-compat).
    Uses the international-remote LinkedIn job search (f_WT=2, past week).
    """
    if isinstance(config, str):
        config = {"query": config, "location": "remote", "f_WT": "2"}
    query = config["query"]
    location = config.get("location", "remote")
    f_wt = config.get("f_WT", "2")
    search_url = (
        f"{BASE_URL}/jobs/search/?keywords={query.replace(' ', '%20')}"
        f"&location={location.replace(' ', '%20')}"
        f"&f_AL=true&f_WT={f_wt}&f_TPR=r604800&sortBy=DD"
    )
    limiter.wait()
    driver.get(search_url)
    try:
        # LinkedIn changed CSS classes to obfuscated hashes — use href-based selector
        WebDriverWait(driver, 12).until(
            EC.presence_of_element_located((By.XPATH, "//a[contains(@href,'/jobs/view/')]"))
        )
    except TimeoutException:
        if limiter.check_response_text(driver.page_source[:5000]):
            raise PortalBlocked("LinkedIn bot wall on search")
        logger.info("  LinkedIn: no cards for '%s'", query)
        return []

    for _ in range(3):
        driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
        time.sleep(1.5)

    links = []
    cards = driver.find_elements(By.XPATH, "//a[contains(@href,'/jobs/view/')]")
    for card in cards:
        try:
            href = card.get_attribute("href")
        except StaleElementReferenceException:
            continue
        if href and "/jobs/view/" in href:
            links.append(href.split("?")[0])
    return list(dict.fromkeys(links))


def scrape_job_cards(driver) -> list:
    """Extract lightweight job data from search result cards (no detail page visit).

    Returns list of dicts: url, title, company, location, easy_apply.
    Avoids per-job detail page loads which are throttled by LinkedIn.
    Uses broad selectors to handle LinkedIn's frequently changing class names.
    """
    results = []
    seen_urls = set()

    # Try structured card containers first, then fall back to raw link scan
    card_containers = driver.find_elements(
        By.CSS_SELECTOR,
        "li.job-card-container, li.jobs-search-results__list-item, "
        "li[class*='job-card'], li[data-occludable-job-id]"
    )

    if card_containers:
        for li in card_containers:
            try:
                link_el = None
                for sel in ["a[href*='/jobs/view/']", "a.job-card-container__link", "a.job-card-list__title"]:
                    els = li.find_elements(By.CSS_SELECTOR, sel)
                    if els:
                        link_el = els[0]
                        break
                if not link_el:
                    continue
                href = link_el.get_attribute("href") or ""
                if "/jobs/view/" not in href:
                    continue
                url = href.split("?")[0]
                if url in seen_urls:
                    continue
                seen_urls.add(url)

                title = link_el.text.strip()
                if not title:
                    for sel in ["h3", "h4", ".job-card-list__title", ".job-card-container__link"]:
                        els = li.find_elements(By.CSS_SELECTOR, sel)
                        if els and els[0].text.strip():
                            title = els[0].text.strip()
                            break

                company = ""
                for sel in [".job-card-container__primary-description",
                            ".job-card-container__company-name",
                            ".artdeco-entity-lockup__subtitle",
                            "h4", ".job-card-list__company-name"]:
                    els = li.find_elements(By.CSS_SELECTOR, sel)
                    if els and els[0].text.strip():
                        company = els[0].text.strip()
                        break

                location = ""
                for sel in [".job-card-container__metadata-item",
                            ".job-card-container__metadata-wrapper",
                            ".artdeco-entity-lockup__caption",
                            "li.job-card-container__metadata-item"]:
                    els = li.find_elements(By.CSS_SELECTOR, sel)
                    if els and els[0].text.strip():
                        location = els[0].text.strip()
                        break

                easy_apply = bool(
                    li.find_elements(By.XPATH, ".//*[contains(text(),'Easy Apply')]") or
                    li.find_elements(By.CSS_SELECTOR,
                        ".job-card-container__apply-method, "
                        ".jobs-apply-button, "
                        "[aria-label*='Easy Apply'], "
                        "span.job-card-container__easy-apply-badge")
                )
                if title and url:
                    results.append({
                        "url": url, "title": title, "company": company,
                        "location": location, "easy_apply": easy_apply,
                        "description": "",
                        "remote_type": "REMOTE" if "remote" in location.lower() else "UNKNOWN",
                    })
            except StaleElementReferenceException:
                continue

    # Fallback: scan all job links on page
    if not results:
        for a in driver.find_elements(By.CSS_SELECTOR, "a[href*='/jobs/view/']"):
            try:
                href = a.get_attribute("href") or ""
                url = href.split("?")[0]
                if "/jobs/view/" not in url or url in seen_urls:
                    continue
                seen_urls.add(url)
                title = a.text.strip()
                if not title:
                    try:
                        title = a.find_element(By.CSS_SELECTOR, "span, strong").text.strip()
                    except Exception:
                        pass
                if title and url:
                    results.append({
                        "url": url, "title": title, "company": "", "location": "",
                        "easy_apply": False, "description": "",
                        "remote_type": "UNKNOWN",
                    })
            except StaleElementReferenceException:
                continue

    return results


def _safe_text(driver, selector: str) -> str:
    try:
        return driver.find_element(By.CSS_SELECTOR, selector).text.strip()
    except (NoSuchElementException, StaleElementReferenceException):
        return ""


_BODY_NOISE_PHRASES = [
    "sign in", "join now", "linkedin", "agree & join",
    "try premium", "skip to main", "be an early applicant",
]


def _extract_linkedin_description(driver) -> str:
    """Extract job description text using multiple selector strategies.

    LinkedIn changes class names frequently. Try specific selectors first,
    then fall back to pattern-based selectors, then XPath on sections, and
    finally the body — but only if body text doesn't look like a nav/login page.
    """
    # Named selectors across LinkedIn UI versions (2023-2026)
    desc_selectors = [
        "#job-details",
        ".jobs-description__content",
        ".jobs-description-content__text",
        ".jobs-description",
        ".jobs-box__html-content",
        ".description__text",
        "article.jobs-description__container",
        "[data-job-description]",
        ".job-view-layout__job-view",
    ]
    for sel in desc_selectors:
        try:
            els = driver.find_elements(By.CSS_SELECTOR, sel)
            for el in els:
                txt = el.text.strip()
                if len(txt) > 100:
                    return txt
        except Exception:
            continue

    # Pattern-based selectors — match partial class names LinkedIn often rotates
    pattern_selectors = [
        "[class*='jobs-description']",
        "[class*='show-more-less-html']",
        "[class*='job-details']",
        "[class*='description__text']",
        "[class*='jobs-box']",
    ]
    for sel in pattern_selectors:
        try:
            els = driver.find_elements(By.CSS_SELECTOR, sel)
            for el in els:
                txt = el.text.strip()
                if len(txt) > 100:
                    return txt
        except Exception:
            continue

    # XPath: find any section/article/div with substantial text (not nav)
    try:
        candidates = driver.find_elements(
            By.XPATH,
            "//section[string-length(normalize-space(.)) > 200]"
            " | //article[string-length(normalize-space(.)) > 200]"
            " | //div[@class and string-length(normalize-space(.)) > 500"
            "   and not(contains(@class,'nav')) and not(contains(@class,'header'))]"
        )
        if candidates:
            best = max(candidates, key=lambda e: len(e.text))
            if len(best.text) > 200:
                return best.text.strip()
    except Exception:
        pass

    # Last resort: full body — but skip if it looks like a login/nav page
    try:
        body_text = driver.find_element(By.TAG_NAME, "body").text
        first300 = body_text[:300].lower()
        # LinkedIn nav fingerprint — reject if body starts with navigation elements
        li_nav_signals = ["my network", "for business", "messaging", "notifications", "learning"]
        is_li_nav = sum(1 for p in li_nav_signals if p in first300) >= 2
        is_noise = sum(1 for p in _BODY_NOISE_PHRASES if p in first300) >= 2
        if len(body_text) > 300 and not is_noise and not is_li_nav:
            return body_text[:8000]
    except Exception:
        pass

    # JSON-LD / embedded JSON: LinkedIn embeds job details in page source
    try:
        import re, json
        src = driver.page_source
        # Try JSON-LD structured data
        m = re.search(r'<script[^>]+type="application/ld\+json"[^>]*>(.*?)</script>', src, re.DOTALL)
        if m:
            data = json.loads(m.group(1))
            desc = data.get("description", "")
            if len(desc) > 100:
                import html
                return re.sub(r'<[^>]+>', ' ', html.unescape(desc))[:8000]
        # Try voyager API data embedded in page
        m2 = re.search(r'"description"\s*:\s*\{[^}]*"text"\s*:\s*"((?:[^"\\]|\\.)*)"\s*\}', src)
        if m2:
            text = m2.group(1).replace('\\n', '\n').replace('\\"', '"')
            if len(text) > 100:
                return text[:8000]
    except Exception:
        pass

    return ""


def scrape_job_details(driver, url: str, limiter: RateLimiter):
    try:
        limiter.wait()
        driver.set_page_load_timeout(45)
        try:
            driver.get(url)
        except WebDriverException:
            pass  # page_load_timeout raises — still try to read what loaded
        # Wait for job content — try multiple known selectors + generic fallbacks
        _detail_wait_sel = (
            "h1, article, #job-details, .jobs-description, "
            ".jobs-description__content, .jobs-box__html-content, "
            ".job-view-layout, main"
        )
        try:
            WebDriverWait(driver, 35).until(EC.presence_of_element_located(
                (By.CSS_SELECTOR, _detail_wait_sel)
            ))
        except TimeoutException:
            pass  # Page may have partially loaded — still try to extract
        time.sleep(2)  # Let JS finish populating the detail panel
    except TimeoutException:
        if limiter.check_response_text(driver.page_source[:5000]):
            raise PortalBlocked("LinkedIn bot wall on detail")
        logger.warning("  LinkedIn: detail load timeout %s", url)
        return None
    except WebDriverException as e:
        logger.warning("  LinkedIn: detail error %s: %s", url, e)
        return None

    if limiter.check_response_text(driver.page_source[:3000]):
        raise PortalBlocked("LinkedIn bot wall on detail")

    # LinkedIn now uses obfuscated CSS classes — use semantic/structural selectors
    # Wait explicitly for h1 since it loads async via React
    try:
        WebDriverWait(driver, 8).until(EC.presence_of_element_located((By.XPATH, "//h1")))
    except TimeoutException:
        pass

    # Primary: extract from <title> tag — format: "Job Title | Company | LinkedIn"
    # This is always populated even when React hasn't rendered h1 yet.
    title = ""
    company = ""
    page_title = driver.title or ""
    if " | " in page_title:
        parts = [p.strip() for p in page_title.split(" | ")]
        if len(parts) >= 2 and parts[-1].lower() == "linkedin":
            title = parts[0]
            company = parts[1] if len(parts) >= 3 else ""
        elif len(parts) >= 2:
            title = parts[0]
            company = parts[1]

    # Fallback: DOM selectors (may work when React has rendered)
    if not title:
        title = (_safe_text(driver, "h1") or "")
    if not company:
        company = (_safe_text(driver, "a[class*='company']")
                   or _safe_text(driver, "[class*='company-name']")
                   or _safe_text(driver, ".topcard__org-name-link")
                   or "")

    # Location
    location = (_safe_text(driver, ".job-details-jobs-unified-top-card__bullet")
                or _safe_text(driver, ".jobs-unified-top-card__bullet")
                or _safe_text(driver, ".topcard__flavor--bullet")
                or "")
    description = _extract_linkedin_description(driver)
    logger.debug("  LinkedIn detail: title=%r desc_len=%d url=%s",
                 title[:40] if title else "", len(description), url[-60:])

    easy_apply = False
    try:
        # LinkedIn uses obfuscated CSS — use aria-label which is stable
        btns = driver.find_elements(
            By.XPATH,
            "//button[contains(@aria-label,'Easy Apply') or contains(@aria-label,'easy apply')]"
        )
        if not btns:
            # Fallback: any button whose visible text contains "easy apply"
            btns = driver.find_elements(
                By.XPATH,
                "//button[contains(translate(.,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'easy apply')]"
            )
        easy_apply = len(btns) > 0
    except (NoSuchElementException, StaleElementReferenceException):
        easy_apply = False

    remote_type = "REMOTE" if "remote" in (location + " " + description[:400]).lower() else "UNKNOWN"
    return {
        "url": url,
        "title": title,
        "company": company,
        "location": location,
        "description": description,
        "remote_type": remote_type,
        "easy_apply": easy_apply,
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
    """Return confirmation text if a submission confirmation is present, else ''."""
    selectors = [
        "div.artdeco-modal__content", "div.jpac-modal", "h2.jpac-modal-header",
        "div.artdeco-inline-feedback--success", "div.jobs-post-apply",
    ]
    for sel in selectors:
        for el in driver.find_elements(By.CSS_SELECTOR, sel):
            try:
                txt = el.text.strip().lower()
            except StaleElementReferenceException:
                continue
            if any(p in txt for p in CONFIRM_PHRASES):
                return el.text.strip()
    # Fallback: scan visible body for a confirmation phrase.
    try:
        body = driver.find_element(By.TAG_NAME, "body").text.lower()
        for p in CONFIRM_PHRASES:
            if p in body:
                return p
    except (NoSuchElementException, StaleElementReferenceException):
        pass
    return ""


# ---------------------------------------------------------------------------
# Easy Apply form auto-fill
# ---------------------------------------------------------------------------

# Answers loaded from environment — never hardcoded in source.
_PROFILE = {
    "name":               os.getenv("APPLICANT_NAME", ""),
    "phone":              os.getenv("APPLICANT_PHONE", ""),
    "location":           os.getenv("APPLICANT_LOCATION", ""),
    "city":               os.getenv("APPLICANT_CITY", ""),
    "country":            os.getenv("APPLICANT_COUNTRY", "India"),
    "experience_years":   os.getenv("APPLICANT_EXPERIENCE_YEARS", "5"),
    "current_ctc":        os.getenv("APPLICANT_CURRENT_CTC", ""),
    "expected_ctc":       os.getenv("APPLICANT_EXPECTED_CTC", ""),
    "notice_period":      os.getenv("APPLICANT_NOTICE_PERIOD", "30"),
    "notice_period_text": os.getenv("APPLICANT_NOTICE_PERIOD_TEXT", "30 days"),
    "willing_to_relocate":    os.getenv("APPLICANT_WILLING_TO_RELOCATE", "Yes"),
    "authorized_to_work":     os.getenv("APPLICANT_AUTHORIZED_TO_WORK", "Yes"),
    "requires_sponsorship":   os.getenv("APPLICANT_REQUIRES_SPONSORSHIP", "No"),
}

# Maps lowercase label fragments → answer to fill
_LABEL_ANSWERS = [
    # Phone / contact
    (["phone", "mobile", "contact number"], _PROFILE["phone"]),
    # Location / city
    (["city", "current city", "current location", "location"], _PROFILE["city"]),
    (["country"], _PROFILE["country"]),
    # Experience
    (["years of experience", "total experience", "experience (in years)",
      "how many years", "years exp"], _PROFILE["experience_years"]),
    # CTC / salary
    (["current ctc", "current salary", "ctc (in lpa)", "current annual"],
     _PROFILE["current_ctc"]),
    (["expected ctc", "expected salary", "ectc", "desired salary", "expected annual"],
     _PROFILE["expected_ctc"]),
    # Notice period
    (["notice period", "notice (in days)", "notice (days)"],
     _PROFILE["notice_period"]),
    # Relocation / sponsorship
    (["willing to relocate", "open to relocation"], _PROFILE["willing_to_relocate"]),
    (["visa sponsorship", "require sponsorship", "need sponsorship"],
     _PROFILE["requires_sponsorship"]),
    (["work authorization", "authorized to work", "legally authorized"],
     _PROFILE["authorized_to_work"]),
]

# Radio / dropdown yes-no mapping
_YES_NO_LABELS = {
    "yes": ["yes", "true", "1"],
    "no": ["no", "false", "0"],
}


def _answer_for_label(label_text):
    """Return the configured answer for a given form-label text, or None."""
    lt = label_text.lower().strip()
    for keys, answer in _LABEL_ANSWERS:
        if any(k in lt for k in keys):
            return str(answer)
    return None


def _is_typeahead(field):
    """True if a text input is an autocomplete/typeahead (e.g. location/city)."""
    try:
        return (
            (field.get_attribute("aria-autocomplete") or "") == "list"
            or (field.get_attribute("role") or "") == "combobox"
            or "typeahead" in (field.get_attribute("class") or "").lower()
        )
    except (WebDriverException, StaleElementReferenceException):
        return False


def _select_typeahead(driver, field, value):
    """
    Fill a typeahead field then SELECT the first suggestion from the dropdown.
    LinkedIn location fields reject free text ('Please enter a valid answer')
    unless an option is chosen from the listbox.
    """
    try:
        field.click()
        time.sleep(0.2)
        field.send_keys(Keys.CONTROL + "a")
        field.send_keys(Keys.DELETE)
        time.sleep(0.2)
        for ch in str(value):
            field.send_keys(ch)
            time.sleep(0.05)
        time.sleep(1.4)  # wait for suggestion dropdown to populate
        # Try clicking the first listbox option
        options = driver.find_elements(By.XPATH,
            "//div[@role='listbox']//div[@role='option'] | "
            "//ul[@role='listbox']//li[@role='option'] | "
            "//div[contains(@class,'typeahead')]//div[@role='option'] | "
            "//div[contains(@class,'basic-typeahead')]//div[@role='option']")
        options = [o for o in options if o.is_displayed()]
        if options:
            options[0].click()
            time.sleep(0.3)
            return True
        # Fallback: keyboard select first suggestion
        field.send_keys(Keys.ARROW_DOWN)
        time.sleep(0.3)
        field.send_keys(Keys.RETURN)
        time.sleep(0.3)
        return True
    except (WebDriverException, StaleElementReferenceException):
        return False


def _fill_text_field(field, value):
    """Clear and fill a text/number input robustly."""
    try:
        field.click()
        time.sleep(0.2)
        field.clear()
        # Select-all + delete as extra insurance
        field.send_keys(Keys.CONTROL + "a")
        field.send_keys(Keys.DELETE)
        time.sleep(0.1)
        for ch in str(value):
            field.send_keys(ch)
            time.sleep(0.03)
    except (WebDriverException, StaleElementReferenceException):
        pass


def _label_for(driver, el):
    """Best-effort label text for a form element."""
    try:
        eid = el.get_attribute("id")
        if eid:
            try:
                return driver.find_element(By.CSS_SELECTOR, f"label[for='{eid}']").text
            except NoSuchElementException:
                pass
        return (el.get_attribute("aria-label") or el.get_attribute("placeholder")
                or el.get_attribute("value") or "")
    except (WebDriverException, StaleElementReferenceException):
        return ""


# Fields we must NEVER auto-guess — leave blank so they route to MANUAL_REVIEW.
_SENSITIVE = [
    "ctc", "salary", "compensation", "current annual", "expected annual",
    "notice period", "sponsor", "visa", "work authorization", "authoriz",
    "date of birth", "gender", "disability", "race", "ethnicity", "veteran",
    "citizenship", "nationality",
]


def _is_sensitive(label):
    l = (label or "").lower()
    return any(k in l for k in _SENSITIVE)


# Option text that means little/no experience — never auto-pick these.
_LOW_EXP_MARKERS = [
    "recent graduate", "fresher", "entry level", "entry-level", "less than",
    "no experience", "student", "intern", "0-1", "0 - 1", "0 to 1", "< 1",
    "beginner", "trainee",
]
_EXP_YEARS = 5  # applicant's total years of experience


def _looks_like_experience(label, option_texts):
    blob = (label + " " + " ".join(option_texts)).lower()
    if any(k in blob for k in ["year", "experience", "graduate", "seniority", "level"]):
        return True
    return any(re.search(r"\d+\s*[-+to]", t) for t in option_texts)


def _pick_experience_option(option_texts, target=_EXP_YEARS):
    """Choose the option best matching `target` years of experience.
    Ranges containing target win; low-experience options are avoided."""
    best, best_score = None, -1e9
    for t in option_texts:
        tl = t.lower()
        nums = [int(x) for x in re.findall(r"\d+", t)]
        if any(m in tl for m in _LOW_EXP_MARKERS):
            score = -100
        elif nums:
            lo, hi = min(nums), max(nums)
            if lo <= target <= hi:
                score = 100
            else:
                score = 50 - min(abs(n - target) for n in nums)
                if hi >= target:
                    score += 5
        elif any(k in tl for k in ["senior", "mid", "experienced", "expert", "5+", "lead"]):
            score = 60
        elif "associate" in tl:
            score = 40
        elif tl == "yes":
            score = 30
        else:
            score = 0
        if score > best_score:
            best_score, best = score, t
    return best


def _llm_answer(label, options=None):
    """Safe wrapper around the optional LLM. Returns an answer string or None.
    Never called for sensitive labels."""
    if not llm or not getattr(llm, "available", lambda: False)():
        return None
    if _is_sensitive(label):
        return None
    try:
        return llm.answer_question(label, options=options)
    except Exception:
        return None


def _fill_unanswered_required(driver):
    """Fallback pass: fill remaining REQUIRED screening fields with safe defaults
    so multi-step Easy Apply forms can complete. Sensitive fields are skipped.
    Free-text questions are answered by the LLM (grounded in the CV) when
    available; otherwise a numeric default is used."""
    filled = False
    # Numeric / experience text inputs still empty -> 5 (typical SDET default)
    for field in driver.find_elements(By.CSS_SELECTOR,
            "input[type='text'], input[type='number']"):
        try:
            if not field.is_displayed() or not field.is_enabled():
                continue
            if (field.get_attribute("value") or "").strip():
                continue
            if _is_typeahead(field):
                continue
            label = _label_for(driver, field)
            ll = label.lower()
            if _is_sensitive(label):
                continue
            if any(k in ll for k in ["first name", "last name", "full name",
                                     "your name", "email", "city", "location", "phone"]):
                continue
            ftype = field.get_attribute("type")
            if ftype == "number" or any(k in ll for k in
                    ["how many", "years", "experience", "rate", "scale", "number of"]):
                # Prefer an LLM number for experience-style questions, else default 5
                ans = _llm_answer(label) if ftype != "number" else None
                num = None
                if ans:
                    mnum = re.search(r"\d+", ans)
                    num = mnum.group(0) if mnum else None
                _fill_text_field(field, num or "5")
                filled = True
            elif label.strip():
                # Free-text screening question -> grounded LLM answer
                ans = _llm_answer(label)
                if ans:
                    _fill_text_field(field, ans)
                    filled = True
        except (WebDriverException, StaleElementReferenceException):
            continue

    # Textareas (cover-letter / "why interested" style) -> grounded LLM answer
    for area in driver.find_elements(By.TAG_NAME, "textarea"):
        try:
            if not area.is_displayed() or not area.is_enabled():
                continue
            if (area.get_attribute("value") or "").strip():
                continue
            label = _label_for(driver, area)
            if _is_sensitive(label):
                continue
            ans = _llm_answer(label or "Why are you a good fit for this role?")
            if ans:
                _fill_text_field(area, ans)
                filled = True
        except (WebDriverException, StaleElementReferenceException):
            continue

    # Radio groups with nothing selected -> prefer 'Yes', else first option
    groups = {}
    for radio in driver.find_elements(By.CSS_SELECTOR, "input[type='radio']"):
        try:
            if not radio.is_displayed():
                continue
            name = radio.get_attribute("name") or ""
            groups.setdefault(name, []).append(radio)
        except StaleElementReferenceException:
            continue
    for radios in groups.values():
        try:
            if any(r.is_selected() for r in radios):
                continue
            if _is_sensitive(_label_for(driver, radios[0])):
                continue
            chosen = None
            for r in radios:
                val = (r.get_attribute("value") or "").lower()
                rl = _label_for(driver, r).strip().lower()
                if val == "yes" or rl == "yes" or "yes" in val:
                    chosen = r
                    break
            chosen = chosen or radios[0]
            _safe_click(driver, chosen)
            filled = True
        except (WebDriverException, StaleElementReferenceException):
            continue

    # Selects still on placeholder -> experience-aware / first real option
    for sel in driver.find_elements(By.TAG_NAME, "select"):
        try:
            if not sel.is_displayed() or not sel.is_enabled():
                continue
            label = _label_for(driver, sel)
            if _is_sensitive(label):
                continue
            s = SeleniumSelect(sel)
            cur = (s.first_selected_option.text or "").strip().lower()
            if cur and cur not in ("select an option", "select", "please select", "--"):
                continue
            real = [(opt.text or "").strip() for opt in s.options
                    if (opt.text or "").strip().lower()
                    not in ("", "select an option", "select", "please select", "--")]
            if not real:
                continue
            if _looks_like_experience(label, real):
                picked = _pick_experience_option(real)
            else:
                # Let the LLM choose the best option for real questions; fall
                # back to 'Yes' / first option when unavailable.
                picked = _llm_answer(label, options=real) if label.strip() else None
                if not picked:
                    picked = next((t for t in real if t.lower() == "yes"), real[0])
            if picked:
                s.select_by_visible_text(picked)
                filled = True
        except (WebDriverException, StaleElementReferenceException):
            continue

    return filled


def _fill_form_page(driver):
    """
    Auto-fill all visible form fields on the current Easy Apply step.
    Handles text inputs, selects (dropdowns), and radio buttons.
    Returns True if at least one field was filled.
    """
    filled = False
    try:
        # --- Text / number inputs ---
        for field in driver.find_elements(By.CSS_SELECTOR,
                "input[type='text'], input[type='number'], input[type='tel']"):
            if not field.is_displayed() or not field.is_enabled():
                continue
            # Try to find associated label
            label_text = ""
            fid = field.get_attribute("id")
            if fid:
                try:
                    lbl = driver.find_element(By.CSS_SELECTOR, f"label[for='{fid}']")
                    label_text = lbl.text
                except NoSuchElementException:
                    pass
            if not label_text:
                # Try aria-label or placeholder
                label_text = (field.get_attribute("aria-label") or
                              field.get_attribute("placeholder") or "")

            # Don't overwrite the name field (LinkedIn pre-fills it from profile)
            if any(k in label_text.lower() for k in ["first name", "last name",
                                                       "full name", "your name"]):
                continue

            is_location = any(k in label_text.lower() for k in
                              ["location", "city", "where are you"])

            # Typeahead / location fields must select from the dropdown, even if
            # LinkedIn pre-filled text (it still shows 'enter a valid answer').
            if _is_typeahead(field) or is_location:
                city = _answer_for_label(label_text) or "Bengaluru"
                if _select_typeahead(driver, field, city):
                    filled = True
                continue

            answer = _answer_for_label(label_text)
            if answer and answer.strip():
                current = field.get_attribute("value") or ""
                if not current.strip():  # only fill if blank
                    _fill_text_field(field, answer)
                    filled = True

        # --- Select / dropdown ---
        for sel in driver.find_elements(By.TAG_NAME, "select"):
            if not sel.is_displayed() or not sel.is_enabled():
                continue
            label_text = ""
            sid = sel.get_attribute("id")
            if sid:
                try:
                    lbl = driver.find_element(By.CSS_SELECTOR, f"label[for='{sid}']")
                    label_text = lbl.text
                except NoSuchElementException:
                    pass
            if not label_text:
                label_text = sel.get_attribute("aria-label") or ""

            answer = _answer_for_label(label_text)
            if not answer:
                continue
            # Try to select matching option
            try:
                s = SeleniumSelect(sel)
                real = [(opt.text or "").strip() for opt in s.options
                        if (opt.text or "").strip().lower()
                        not in ("", "select an option", "select", "please select", "--")]
                # Experience dropdowns: pick the option matching ~5 years, not a
                # naive substring match (which would grab '15 years' for '5').
                if _looks_like_experience(label_text, real):
                    picked = _pick_experience_option(real)
                    if picked:
                        s.select_by_visible_text(picked)
                        filled = True
                else:
                    answer_lower = answer.lower()
                    for opt in s.options:
                        if answer_lower in opt.text.lower():
                            s.select_by_visible_text(opt.text)
                            filled = True
                            break
            except (WebDriverException, StaleElementReferenceException):
                pass

        # --- Radio buttons (Yes/No style) ---
        for radio in driver.find_elements(By.CSS_SELECTOR, "input[type='radio']"):
            if not radio.is_displayed():
                continue
            label_text = ""
            rid = radio.get_attribute("id")
            if rid:
                try:
                    lbl = driver.find_element(By.CSS_SELECTOR, f"label[for='{rid}']")
                    label_text = lbl.text
                except NoSuchElementException:
                    pass
            if not label_text:
                label_text = radio.get_attribute("aria-label") or radio.get_attribute("value") or ""

            answer = _answer_for_label(label_text)
            if not answer:
                continue
            # Check if this radio option matches the answer
            radio_value = (radio.get_attribute("value") or "").lower()
            answer_lower = answer.lower()
            if answer_lower in radio_value or radio_value in answer_lower:
                try:
                    if not radio.is_selected():
                        radio.click()
                        filled = True
                        time.sleep(0.2)
                except (WebDriverException, StaleElementReferenceException):
                    pass

    except Exception as e:  # noqa: BLE001
        logger.debug("_fill_form_page error (non-fatal): %s", e)

    # Fallback: fill any remaining required screening fields (non-sensitive)
    try:
        if _fill_unanswered_required(driver):
            filled = True
    except Exception as e:  # noqa: BLE001
        logger.debug("_fill_unanswered_required error (non-fatal): %s", e)

    return filled


def _safe_click(driver, el):
    """Click that survives overlay interception (autocomplete dropdowns, etc.).
    Falls back to a direct JS click. Never sends ESC (that closes the modal)."""
    try:
        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", el)
        time.sleep(0.2)
    except Exception:  # noqa: BLE001
        pass
    try:
        el.click()
        return True
    except (ElementClickInterceptedException, WebDriverException,
            StaleElementReferenceException):
        try:
            driver.execute_script("arguments[0].click();", el)
            return True
        except Exception:  # noqa: BLE001
            return False


def attempt_easy_apply(driver, job_detail: dict, cv_path: str):
    """Return (status, confirmation_text, evidence_path).

    status is one of SUBMITTED / UNKNOWN / FAILED.
    SUBMITTED is returned ONLY when confirmation text is verified.
    """
    source_id = job_detail["source_job_id"]
    try:
        driver.get(job_detail["canonical_url"] or job_detail["url"])
        wait = WebDriverWait(driver, 12)

        # Strategy 1: Easy Apply button on standalone job page
        btn = None
        try:
            btn = wait.until(EC.element_to_be_clickable(
                (By.XPATH, "//button[contains(@aria-label,'Easy Apply to') or "
                           "(contains(@aria-label,'Easy Apply') and not(contains(@aria-label,'filter')))]")
            ))
        except TimeoutException:
            pass

        # Strategy 2: LinkedIn now shows Easy Apply in side panel from search results.
        # If standalone page has no button, navigate to search+click the card.
        if not btn:
            logger.info("  LinkedIn: no Easy Apply on standalone page, trying search panel for %s", source_id)
            search_url = (
                f"https://www.linkedin.com/jobs/search/?keywords={job_detail.get('title','test engineer').replace(' ','%20')}"
                f"&f_AL=true&sortBy=DD"
            )
            driver.get(search_url)
            time.sleep(3)
            # Click the matching job card
            job_links = driver.find_elements(By.XPATH, f"//a[contains(@href,'/jobs/view/{source_id}')]")
            if job_links:
                _safe_click(driver, job_links[0])
                time.sleep(3)
                try:
                    btn = WebDriverWait(driver, 10).until(EC.element_to_be_clickable(
                        (By.XPATH, f"//button[contains(@aria-label,'Easy Apply to')]")
                    ))
                except TimeoutException:
                    pass

        if not btn:
            logger.info("  LinkedIn: no Easy Apply button found for %s → FAILED", source_id)
            return "FAILED", "", None

        # Click Easy Apply to open the application modal.
        if not _safe_click(driver, btn):
            logger.info("  LinkedIn: could not click Easy Apply for %s → FAILED", source_id)
            return "FAILED", "", None
        time.sleep(2.5)

        cv_uploaded = False
        for step in range(10):  # increased from 6 — some forms have many steps
            # Upload CV only into the resume file input, once.
            if not cv_uploaded and cv_path and os.path.exists(cv_path):
                for fi in driver.find_elements(By.CSS_SELECTOR, "input[type='file']"):
                    try:
                        fi.send_keys(cv_path)
                        cv_uploaded = True
                        time.sleep(1)
                        break
                    except (WebDriverException, StaleElementReferenceException):
                        continue

            # Auto-fill form fields on every step (location, experience, CTC, etc.)
            _fill_form_page(driver)
            time.sleep(0.5)

            submit_btns = driver.find_elements(
                By.XPATH,
                "//button[contains(@aria-label,'Submit application') or "
                "normalize-space(.)='Submit application']",
            )
            if submit_btns:
                if not _safe_click(driver, submit_btns[0]):
                    time.sleep(1)
                    continue
                time.sleep(2.5)
                conf = _confirmation_text(driver)
                evidence = _capture_evidence(driver, source_id)
                if conf:
                    logger.info("✅ LinkedIn submitted: %s @ %s",
                                job_detail["title"], job_detail["company"])
                    return "SUBMITTED", conf, evidence
                logger.warning("⚠️ LinkedIn: submit clicked but no confirmation -> UNKNOWN")
                return "UNKNOWN", "", evidence

            next_btns = driver.find_elements(
                By.XPATH,
                "//button[contains(@aria-label,'Continue to next step') or "
                "normalize-space(.)='Next']",
            )
            if next_btns:
                if _safe_click(driver, next_btns[0]):
                    time.sleep(1.5)
                    continue
                break

            review_btns = driver.find_elements(
                By.XPATH, "//button[contains(@aria-label,'Review') or normalize-space(.)='Review']"
            )
            if review_btns:
                if _safe_click(driver, review_btns[0]):
                    time.sleep(1.5)
                    continue
                break
            break

        # Could not complete — dismiss modal, report UNKNOWN (form state unclear).
        evidence = _capture_evidence(driver, source_id)
        for dm in driver.find_elements(By.CSS_SELECTOR, "button[aria-label='Dismiss']"):
            try:
                dm.click()
                time.sleep(0.5)
                for discard in driver.find_elements(
                        By.XPATH, "//button[normalize-space(.)='Discard']"):
                    discard.click()
                    break
            except (WebDriverException, StaleElementReferenceException):
                pass
            break
        logger.warning("⚠️ LinkedIn: form incomplete for %s -> UNKNOWN", job_detail["title"])
        return "UNKNOWN", "", evidence

    except PortalBlocked:
        raise
    except Exception as e:  # noqa: BLE001
        logger.warning("LinkedIn easy-apply error for %s: %s", job_detail.get("url"), e)
        return "FAILED", "", None


def _perform_easy_apply(driver, detail: dict, job_id: int, cv_path: str, run_id: str) -> str:
    """Queue a job, run the Easy Apply flow, and persist the outcome.

    Returns the resulting application status ('SUBMITTED', 'UNKNOWN', 'FAILED', ...).
    Callers own the caps / dry-run / state-guard checks and the per-run applied
    counter. Shared by the discovery loop and the backlog re-apply path so both
    record applications identically.
    """
    store.update_job_state(job_id, JobState.QUEUED.value)
    store.update_job_application_state(
        job_id, application_status=AppStatus.APPLYING.value,
        application_attempted_at=store.utcnow_iso(),
    )
    store.write_checkpoint(run_id, job_id, AppStatus.APPLYING.value)
    status, conf, evidence = attempt_easy_apply(driver, detail, cv_path)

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

    time.sleep(random.uniform(3, 7))
    return status


def _reapply_candidate(existing: dict) -> bool:
    """True when an already-stored LinkedIn job is worth re-scoring for a possible
    re-apply: an Easy-Apply posting that was never successfully submitted
    (NOT_STARTED/FAILED) and carries a real stored description we can re-score
    without reloading the detail page. Terminal/committed states
    (SUBMITTED/APPLYING/UNKNOWN/MANUAL_REVIEW) are never reopened.

    This lets scorer changes reach the stored backlog — not only newly-discovered
    jobs — mirroring Naukri's duplicate-refresh behaviour.
    """
    if not existing:
        return False
    if (existing.get("application_status") or "").upper() not in ("NOT_STARTED", "FAILED"):
        return False
    if (existing.get("application_method") or "").upper() != "EASY_APPLY":
        return False
    if len(existing.get("description") or "") < 200:
        return False
    return True


def _reapply_existing_job(driver, existing: dict, cv_path: str, run_id: str) -> str:
    """Re-score a stored Easy-Apply job from its saved description and, if it now
    qualifies for AUTO_APPLY, submit it. The refreshed score/eligibility is
    persisted either way. Returns the apply status, or '' when the job did not
    qualify or was already applied.
    """
    result = score_job(existing.get("title", "") or "",
                       existing.get("description", "") or "",
                       existing.get("location", "") or "")
    # Persist the refreshed score so the DB reflects the current scorer. upsert_job
    # matches on portal+source_job_id (row already exists) and preserves
    # application_status, so this never resets committed application state.
    store.upsert_job({
        "portal": PORTAL,
        "source_job_id": existing["source_job_id"],
        "canonical_url": existing.get("canonical_url"),
        "company": existing.get("company", ""),
        "title": existing.get("title", ""),
        "location": existing.get("location", ""),
        "remote_type": existing.get("remote_type", "UNKNOWN"),
        "description": (existing.get("description") or "")[:5000],
        "skills": result["skills"],
        "job_hash": existing.get("job_hash"),
        "application_method": existing.get("application_method", "EASY_APPLY"),
        "match_score": result["total"],
        "automation_fit": result["automation_fit"],
        "network_security_fit": result["network_security_fit"],
        "match_reasons": result["match_reasons"],
        "rejection_reasons": result["rejection_reasons"],
        "eligibility_status": result["eligibility"],
        "application_status": existing.get("application_status", "NOT_STARTED"),
    })
    if result["eligibility"] == "ELIGIBLE":
        store.update_job_state(existing["id"], JobState.ELIGIBLE.value)
    elif result["total"] > 0:
        store.update_job_state(existing["id"], JobState.SCORED.value)

    if result["decision"] != "AUTO_APPLY":
        return ""
    if already_applied(store, existing["id"]):
        return ""

    detail = {
        "source_job_id": existing["source_job_id"],
        "canonical_url": existing.get("canonical_url"),
        "url": existing.get("canonical_url"),
        "title": existing.get("title", ""),
        "company": existing.get("company", ""),
        "location": existing.get("location", ""),
        "description": existing.get("description", "") or "",
        "remote_type": existing.get("remote_type", "UNKNOWN"),
        "easy_apply": True,
    }
    logger.info("LinkedIn re-apply (backlog): %s @ %s — rescored %d/%s",
                detail["title"], detail["company"], result["total"], result["decision"])
    return _perform_easy_apply(driver, detail, existing["id"], cv_path, run_id)


def run(email: str, password: str, cv_path: str, max_apply: int = 20,
        min_score: float = AUTO_APPLY_MIN, headless: bool = False,
        run_id: str = None, dry_run: bool = False,
        daily_portal_max: int = 20, daily_total_max: int = 30):
    """Main LinkedIn run. Returns (found, applied, errors)."""
    driver = build_driver(headless=headless)
    limiter = RateLimiter(PORTAL)
    found, applied, errors, duplicates = 0, 0, 0, 0
    # Jobs already seen in this run (across all search configs) — skip silently
    # so the same posting doesn't get counted as a DB duplicate multiple times.
    seen_this_run: set = set()

    try:
        if not login(driver, email, password):
            store.update_portal_health(PORTAL, login_status="FAILED", inc_error=1)
            logger.error("❌ LinkedIn: aborting run — login not verified.")
            return 0, 0, 1
        store.update_portal_health(PORTAL, login_status="OK")

        # Drain the backlog: apply to ELIGIBLE + NOT_STARTED + EASY_APPLY jobs from
        # previous runs that aged out of the weekly search and will never re-appear.
        backlog = store.get_eligible_easy_apply_jobs(PORTAL, limit=50)
        if backlog:
            logger.info("LinkedIn backlog: %d queued ELIGIBLE jobs to attempt", len(backlog))
        for existing in backlog:
            if dry_run:
                logger.info("DRY RUN backlog: would apply to %s @ %s (score %d)",
                            existing.get("title"), existing.get("company"),
                            existing.get("match_score", 0))
                applied += 1
                continue
            if applied >= max_apply:
                logger.info("LinkedIn: per-run cap reached (backlog).")
                break
            if store.daily_limit_reached(PORTAL, daily_portal_max, daily_total_max):
                logger.info("LinkedIn: daily limit reached (backlog).")
                break
            status = _reapply_existing_job(driver, existing, cv_path, run_id)
            if status == "SUBMITTED":
                applied += 1

        for config in SEARCH_CONFIGS:
            try:
                # Use card-based scraping: extract title/company/location from search page
                # No detail page visits during search — only visit for Easy Apply jobs
                limiter.wait()
                query = config["query"] if isinstance(config, dict) else config
                location = config.get("location", "remote") if isinstance(config, dict) else "remote"
                f_wt = config.get("f_WT", "2") if isinstance(config, dict) else "2"
                search_url = (
                    f"{BASE_URL}/jobs/search/?keywords={query.replace(' ', '%20')}"
                    f"&location={location.replace(' ', '%20')}"
                    f"&f_AL=true&f_WT={f_wt}&f_TPR=r604800&sortBy=DD"
                )
                driver.get(search_url)
                try:
                    WebDriverWait(driver, 12).until(
                        EC.presence_of_element_located((By.CSS_SELECTOR,
                            "li.job-card-container, li.jobs-search-results__list-item, "
                            "a.job-card-container__link, a.job-card-list__title"))
                    )
                except TimeoutException:
                    if limiter.check_response_text(driver.page_source[:5000]):
                        raise PortalBlocked("LinkedIn bot wall on search")
                    logger.info("  LinkedIn: no cards for '%s'", query)
                    continue
                for _ in range(3):
                    driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
                    time.sleep(1.5)
                cards = scrape_job_cards(driver)
                # f_AL=true guarantees all results are Easy Apply — trust the filter
                # rather than relying on card-markup detection which LinkedIn changes often.
                if config.get("f_AL") == "true" or "f_AL=true" in search_url:
                    for c in cards:
                        c["easy_apply"] = True
            except (PortalBlocked, RateLimitExceeded) as e:
                logger.warning("LinkedIn stopping (%s)", e)
                store.update_portal_health(PORTAL, login_status="THROTTLED", inc_error=1)
                break
            except WebDriverException as e:
                if _is_dead_session(e):
                    logger.warning("LinkedIn: browser session dead (%s) — restarting driver",
                                   type(e).__name__)
                    driver = _rebuild_driver(driver, headless)
                    store.update_portal_health(PORTAL, login_status="RESTARTED")
                    if not login(driver, email, password):
                        logger.error("LinkedIn: re-login failed after crash — aborting")
                        errors += 1
                        break
                    continue
                raise
            logger.info("  LinkedIn: %d listings for '%s'", len(cards), query)

            for card in cards:
                url = card["url"]
                source_id = extract_source_job_id(url, PORTAL)
                canonical = normalize_url(url)

                # Skip silently if already processed in this run (same job across configs)
                if source_id in seen_this_run:
                    continue
                seen_this_run.add(source_id)

                # Dedup BEFORE scraping detail. Already-stored jobs are normally
                # skipped, but re-score stored Easy-Apply jobs that were never
                # successfully applied (using their saved description — no extra
                # detail-page load) and re-apply if they now qualify. This lets
                # scorer changes act on the existing backlog, not just newly
                # discovered jobs. Skipped in dry-run to keep it side-effect free.
                existing = (store.find_job_by_source(PORTAL, source_id)
                            or store.find_job_by_canonical(canonical))
                if existing:
                    duplicates += 1
                    if not dry_run and _reapply_candidate(existing):
                        if applied >= max_apply:
                            logger.info("LinkedIn: per-run cap reached.")
                            break
                        if store.daily_limit_reached(PORTAL, daily_portal_max, daily_total_max):
                            logger.info("LinkedIn: daily limit reached.")
                            break
                        if _reapply_existing_job(driver, existing, cv_path, run_id) == "SUBMITTED":
                            applied += 1
                    continue

                # Use card data — only load detail page if job scores well AND is Easy Apply
                detail = card  # has title, company, location, easy_apply, description=""

                job_hash = compute_job_hash(PORTAL, detail["company"], detail["title"])
                dup, reason, existing = is_duplicate(
                    store, PORTAL, source_id, canonical, job_hash
                )
                if dup:
                    duplicates += 1
                    continue

                # Quick score using title + location (no detail page yet)
                result = score_job(detail["title"], detail["description"], detail["location"])

                # Load detail page for jobs with any networking signal in the title/location.
                # REVIEW_MIN (70) is a full-JD threshold; title-only scores cap at ~30,
                # so the old condition was never true. Use 15 as the title-signal gate:
                # this covers all Tier 1/2 networking titles and skips generic QA chaff.
                # Enrich any Tier 1 (Network/Security Test) or Tier 2 (SDET/Automation)
                # job by loading the detail page. Title-only scores are unreliable (max ~6)
                # because the scoring engine needs JD keywords to reach meaningful totals.
                # career_fit["score"] is also unreliable from title alone — use tier instead.
                _tier = result.get("tier", 99)
                _should_enrich = not dry_run and _tier <= 3
                logger.info(
                    "  enrich? tier=%s total=%d easy=%s → %s | %s",
                    _tier, result["total"], detail["easy_apply"], _should_enrich,
                    detail["title"][:60]
                )
                if _should_enrich:
                    # The f_AL=true search filter guarantees Easy Apply. Preserve that
                    # across the detail-page merge below — scrape_job_details' button
                    # detection is fragile (side-panel / late render) and must NOT
                    # downgrade a filter-confirmed Easy Apply job to EXTERNAL.
                    _card_easy = detail.get("easy_apply", False)
                    try:
                        full_detail = scrape_job_details(driver, url, limiter)
                        if full_detail and full_detail.get("description"):
                            # Preserve card title/company if detail page returned empty
                            if not full_detail.get("title"):
                                full_detail["title"] = detail["title"]
                            if not full_detail.get("company"):
                                full_detail["company"] = detail["company"]
                            detail.update(full_detail)
                            if _card_easy:
                                detail["easy_apply"] = True
                            result = score_job(detail["title"], detail["description"], detail["location"])
                    except (PortalBlocked, RateLimitExceeded) as e:
                        logger.warning("LinkedIn stopping on detail (%s)", e)
                        break
                method = "EASY_APPLY" if detail["easy_apply"] else "EXTERNAL"
                job_id = store.upsert_job({
                    "portal": PORTAL,
                    "source_job_id": source_id,
                    "canonical_url": canonical,
                    "company": detail["company"],
                    "title": detail["title"],
                    "location": detail["location"],
                    "remote_type": detail["remote_type"],
                    "description": detail["description"][:5000],
                    "skills": result["skills"],
                    "job_hash": job_hash,
                    "application_method": method,
                    "match_score": result["total"],
                    "automation_fit": result["automation_fit"],
                    "network_security_fit": result["network_security_fit"],
                    "match_reasons": result["match_reasons"],
                    "rejection_reasons": result["rejection_reasons"],
                    "eligibility_status": result["eligibility"],
                    "application_status": "NOT_STARTED",
                })
                found += 1
                if result["eligibility"] == "ELIGIBLE":
                    store.update_job_state(job_id, JobState.ELIGIBLE.value)
                elif result["total"] > 0:
                    store.update_job_state(job_id, JobState.SCORED.value)

                # Only AUTO_APPLY when eligible and easy-apply.
                if result["decision"] != "AUTO_APPLY" or not detail["easy_apply"]:
                    continue

                # Never apply twice.
                if already_applied(store, job_id):
                    duplicates += 1
                    continue

                # Pre-apply state guard: only NOT_STARTED jobs may enter the apply
                # path. Anything already APPLYING/SUBMITTED/UNKNOWN/etc. is skipped
                # (idempotency — never double-apply).
                _cur = store.get_job(job_id)
                if _cur and _cur.get("application_status") not in ("NOT_STARTED", "FAILED"):
                    logger.info("LinkedIn: skip %s — application_status=%s (guard)",
                                detail["title"], _cur.get("application_status"))
                    continue

                # Daily + per-run caps.
                if applied >= max_apply:
                    logger.info("LinkedIn: per-run cap reached.")
                    break
                if store.daily_limit_reached(PORTAL, daily_portal_max, daily_total_max):
                    logger.info("LinkedIn: daily limit reached.")
                    break

                if dry_run:
                    logger.info("DRY RUN: would apply to %s @ %s (score %d)",
                                detail["title"], detail["company"], result["total"])
                    applied += 1
                    continue

                detail["source_job_id"] = source_id
                detail["canonical_url"] = canonical
                if _perform_easy_apply(driver, detail, job_id, cv_path, run_id) == "SUBMITTED":
                    applied += 1

            if applied >= max_apply:
                break

    except Exception as e:  # noqa: BLE001
        errors += 1
        logger.error("LinkedIn run error: %s", e)
        store.update_portal_health(PORTAL, inc_error=1)
    finally:
        try:
            driver.quit()
        except WebDriverException:
            pass
        logger.info("LinkedIn done — found:%d applied:%d dups:%d", found, applied, duplicates)

    return found, applied, errors
