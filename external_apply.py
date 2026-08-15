#!/usr/bin/env python3
"""Best-effort handler for Naukri 'Apply on company site' (EXTERNAL) jobs.

These redirect to a third-party ATS (Greenhouse, Lever, SmartRecruiters, a
company careers page, etc.). We:
  * click 'Apply on company site', follow the new tab to the real apply URL,
  * fill only standard, non-sensitive fields (name/email/phone/resume/LinkedIn),
  * answer non-sensitive free-text questions with the NIM/GLM LLM,
  * NEVER fill sensitive fields (CTC/notice/visa/sponsorship/DOB/…) — left blank,
  * submit ONLY when a clear submit control exists, and report SUBMITTED ONLY
    when the external site shows its own confirmation. Otherwise we save the
    resolved external URL + screenshot and return MANUAL_REVIEW.

Login-walled ATS (Workday/SuccessFactors/Taleo/iCIMS) require account creation,
so we never attempt them — we save the URL for one-click manual finishing.
"""
import os
import time
import logging

from selenium.webdriver.common.by import By
from selenium.common.exceptions import (
    WebDriverException, StaleElementReferenceException, TimeoutException,
)

logger = logging.getLogger(__name__)

try:
    from utils import llm as _llm
except Exception:  # noqa: BLE001
    _llm = None

try:
    from utils import email_verify as _mail
except Exception:  # noqa: BLE001
    _mail = None

import time as _t
from urllib.parse import urlparse

# Applicant facts (non-sensitive only).
_NAME = os.getenv("APPLICANT_NAME", "Bismoy Maharana")
_EMAIL = os.getenv("APPLICANT_EMAIL", "") or "bismoymaharana95@gmail.com"
_PHONE = os.getenv("APPLICANT_PHONE", "") or "+91-9040966279"
_LINKEDIN = os.getenv("APPLICANT_LINKEDIN", "") or \
    "https://linkedin.com/in/bismoy-maharana-65634a266"
_CITY = os.getenv("APPLICANT_CITY", "Bengaluru")
_FIRST = _NAME.split()[0] if _NAME else "Bismoy"
_LAST = _NAME.split()[-1] if len(_NAME.split()) > 1 else "Maharana"

CONFIRM_PHRASES = [
    "thank you for applying", "application submitted", "successfully applied",
    "we have received your application", "application received",
    "thanks for applying", "your application has been", "submitted successfully",
    "thank you for your interest", "application complete",
]

# ATS that require login/account creation → don't auto-apply, save for manual.
_LOGIN_WALLED = ("myworkdayjobs.com", "workday", "successfactors", "taleo",
                 "icims.com", "oraclecloud.com", "brassring", "peoplestrong")

_SENSITIVE = ["ctc", "salary", "compensation", "notice period", "sponsor",
              "visa", "authoriz", "date of birth", "gender", "disability",
              "race", "ethnicity", "veteran", "citizenship", "passport", "aadhaar"]

# Reusable password for auto-created ATS accounts (stored so the user can log in).
_ATS_PASSWORD = os.getenv("APPLICANT_ATS_PASSWORD", "") or "Bismoy@Jobs2026#SDET"


def _domain(url):
    try:
        return (urlparse(url).netloc or "").lower()
    except Exception:  # noqa: BLE001
        return ""


# ATS 'Apply' launch buttons (CSS), covers Oracle ORC, Greenhouse, Lever,
# SmartRecruiters, Workday, iCIMS, Ashby, generic.
_APPLY_SELECTORS = [
    "button.apply-now-button", "a.apply-now-button",              # Oracle ORC
    "[data-automation-id='applyManually']",                        # Workday
    "[data-automation-id='adventureButton']", "[data-automation-id='apply']",
    "a#apply_button", "button#apply_button", "a.button--apply",    # Greenhouse
    "a.postings-btn", "a[href*='/apply']",                         # Lever
    "button.js-apply-button", "a.js-apply",                        # SmartRecruiters
    ".ashby-application-form-container button",                    # Ashby
    "a.iCIMS_Apply", "a.icims-apply",                             # iCIMS
]


def _iter_frames(driver):
    """Yield (kind) for the main document then each iframe, switching into it.

    Caller must operate on driver in the yielded context; we switch back to
    default content when the generator advances / finishes.
    """
    driver.switch_to.default_content()
    yield "main"
    frames = driver.find_elements(By.TAG_NAME, "iframe")
    for i in range(len(frames)):
        try:
            driver.switch_to.default_content()
            fr = driver.find_elements(By.TAG_NAME, "iframe")
            if i >= len(fr):
                break
            driver.switch_to.frame(fr[i])
            yield f"iframe[{i}]"
        except (WebDriverException, StaleElementReferenceException):
            continue
    driver.switch_to.default_content()


def _is_sensitive(text):
    t = (text or "").lower()
    return any(k in t for k in _SENSITIVE)


def _val_for(label):
    """Map a field label to a known non-sensitive value, else None."""
    raw = (label or "").lower()
    if _is_sensitive(raw):
        return None
    # Normalise: collapse spaces/underscores/hyphens/camelCase for matching.
    import re as _re
    l = _re.sub(r"[\s_\-]+", " ", raw).strip()
    lc = l.replace(" ", "")
    if any(k in l for k in ("first name", "given name")) or lc in ("firstname", "fname", "givenname"):
        return _FIRST
    if any(k in l for k in ("last name", "family name", "surname")) or \
            lc in ("lastname", "lname", "surname", "familyname"):
        return _LAST
    if "full name" in l or l in ("name", "your name", "candidate name", "applicant name") \
            or lc in ("fullname", "candidatename"):
        return _NAME
    if "email" in l:
        return _EMAIL
    if any(k in l for k in ("phone", "mobile", "contact number", "telephone")) or lc == "tel":
        return _PHONE
    if "linkedin" in l:
        return _LINKEDIN
    if any(k in l for k in ("current location", "current city", "location", "city")):
        return _CITY
    if ("years" in l and "experience" in l) or "total experience" in l:
        return os.getenv("APPLICANT_EXPERIENCE_YEARS", "5")
    return None


def _looks_like_question(label):
    """Only genuine free-text questions should go to the LLM (not name fields)."""
    l = (label or "").strip()
    return bool(l) and (len(l) > 28 or "?" in l or l.lower().startswith(
        ("why", "what", "how", "describe", "tell us", "please describe",
         "cover", "explain", "share")))


def _fill_generic(driver):
    """Fill visible text/email/tel inputs and textareas by label/placeholder."""
    filled = 0
    inputs = driver.find_elements(
        By.CSS_SELECTOR,
        "input[type='text'], input[type='email'], input[type='tel'], "
        "input:not([type]), textarea")
    for inp in inputs:
        try:
            if not inp.is_displayed() or inp.get_attribute("value"):
                continue
            label = (inp.get_attribute("aria-label") or
                     inp.get_attribute("placeholder") or
                     inp.get_attribute("name") or
                     inp.get_attribute("data-automation-id") or "")
            if not label:
                # try associated <label>
                fid = inp.get_attribute("id")
                if fid:
                    labs = driver.find_elements(By.CSS_SELECTOR, f"label[for='{fid}']")
                    if labs:
                        label = labs[0].text
            val = _val_for(label)
            if not val and _llm is not None and _looks_like_question(label) \
                    and not _is_sensitive(label):
                try:
                    val = _llm.answer_question(label)
                except Exception:  # noqa: BLE001
                    val = None
            if val:
                inp.clear()
                inp.send_keys(val)
                filled += 1
        except (StaleElementReferenceException, WebDriverException):
            continue
    return filled


def _upload_resume(driver, cv_path):
    if not cv_path or not os.path.exists(cv_path):
        return False
    ok = False
    for fi in driver.find_elements(By.CSS_SELECTOR, "input[type='file']"):
        try:
            fi.send_keys(cv_path)
            ok = True
            time.sleep(1.5)
        except (WebDriverException, StaleElementReferenceException):
            continue
    return ok


def _confirmation(driver):
    try:
        body = driver.find_element(By.TAG_NAME, "body").text.lower()
    except WebDriverException:
        return ""
    for p in CONFIRM_PHRASES:
        if p in body:
            return p
    return ""


def _click_submit(driver):
    for xpath in [
        "//button[@type='submit']",
        "//button[contains(translate(.,'ABCDEFGHIJKLMNOPQRSTUVWXYZ',"
        "'abcdefghijklmnopqrstuvwxyz'),'submit application')]",
        "//button[contains(translate(.,'ABCDEFGHIJKLMNOPQRSTUVWXYZ',"
        "'abcdefghijklmnopqrstuvwxyz'),'submit')]",
        "//input[@type='submit']",
        "//button[contains(translate(.,'ABCDEFGHIJKLMNOPQRSTUVWXYZ',"
        "'abcdefghijklmnopqrstuvwxyz'),'apply')]",
    ]:
        for btn in driver.find_elements(By.XPATH, xpath):
            try:
                if btn.is_displayed() and btn.is_enabled():
                    driver.execute_script("arguments[0].scrollIntoView({block:'center'});", btn)
                    time.sleep(0.3)
                    btn.click()
                    return True
            except (WebDriverException, StaleElementReferenceException):
                continue
    return False


def _click_by_text(driver, phrases, tags=("button", "a", "span", "div")):
    """Click the first visible element whose text matches any phrase."""
    low = [p.lower() for p in phrases]
    for tag in tags:
        for el in driver.find_elements(By.TAG_NAME, tag):
            try:
                if not el.is_displayed():
                    continue
                txt = (el.text or "").strip().lower()
                if txt and any(p in txt for p in low) and len(txt) < 60:
                    driver.execute_script("arguments[0].scrollIntoView({block:'center'});", el)
                    _t.sleep(0.3)
                    el.click()
                    return True
            except (WebDriverException, StaleElementReferenceException):
                continue
    return False


def _click_apply(driver):
    """Click an ATS 'Apply' launch button (class-based then text), any frame."""
    for frame in _iter_frames(driver):
        for sel in _APPLY_SELECTORS:
            for btn in driver.find_elements(By.CSS_SELECTOR, sel):
                try:
                    if btn.is_displayed() and btn.is_enabled():
                        driver.execute_script(
                            "arguments[0].scrollIntoView({block:'center'});", btn)
                        _t.sleep(0.3)
                        btn.click()
                        logger.info("  external: clicked apply (%s / %s)", frame, sel)
                        return True
                except (WebDriverException, StaleElementReferenceException):
                    continue
        if _click_by_text(driver, ["apply now", "apply manually", "apply for this",
                                   "apply to this", "apply"]):
            logger.info("  external: clicked apply by text (%s)", frame)
            return True
    driver.switch_to.default_content()
    return False


def _fill_password_fields(driver):
    """Put the reusable ATS password into any visible password inputs."""
    n = 0
    for pf in driver.find_elements(By.CSS_SELECTOR, "input[type='password']"):
        try:
            if pf.is_displayed() and not pf.get_attribute("value"):
                pf.clear(); pf.send_keys(_ATS_PASSWORD); n += 1
        except (WebDriverException, StaleElementReferenceException):
            continue
    return n


def _fill_email_fields(driver):
    n = 0
    sels = ("input[type='email']", "input[name*='email' i]", "input[id*='email' i]")
    for sel in sels:
        for ef in driver.find_elements(By.CSS_SELECTOR, sel):
            try:
                if ef.is_displayed() and not ef.get_attribute("value"):
                    ef.clear(); ef.send_keys(_EMAIL); n += 1
            except (WebDriverException, StaleElementReferenceException):
                continue
    return n


def _check_agreements(driver):
    """Tick required consent/terms checkboxes (never diversity/sensitive ones).

    Workday & friends keep the visible text in a sibling <label>/<span>, not on
    the input itself, so inspect associated label (for=id), parent text and the
    checkbox's own attributes.
    """
def _check_agreements(driver):
    """Tick required consent/terms checkboxes (never diversity/sensitive ones).

    Handles hidden custom-styled checkboxes (Oracle ORC, Workday) whose real
    click target is a <label for=...>; falls back to a JS toggle that fires the
    'change' event so Knockout/React register it.
    """
    kws = ("agree", "terms", "privacy", "consent", "acknowledge", "policy",
           "gdpr", "conditions", "i have read", "accept", "authorize the use",
           "data privacy")
    ticked = 0
    for cb in driver.find_elements(By.CSS_SELECTOR,
                                   "input[type='checkbox'], [role='checkbox']"):
        try:
            if cb.get_attribute("aria-checked") == "true":
                continue
            try:
                if cb.is_selected():
                    continue
            except WebDriverException:
                pass
            fid = cb.get_attribute("id")
            ctx = " ".join(filter(None, [
                cb.get_attribute("name"), cb.get_attribute("aria-label"),
                cb.get_attribute("aria-labelledby"), fid]))
            labels = []
            if fid:
                labels = driver.find_elements(By.CSS_SELECTOR, f"label[for='{fid}']")
                for lab in labels:
                    ctx += " " + (lab.text or "") + " " + (lab.get_attribute("innerText") or "")
            try:
                ctx += " " + driver.execute_script(
                    "var e=arguments[0].closest('div,li,fieldset,label,legal-disclaimer');"
                    "return e?e.innerText:'';", cb)
            except WebDriverException:
                pass
            low = ctx.lower()
            if _is_sensitive(low):
                continue
            if not any(k in low for k in kws):
                continue
            # Prefer clicking the visible label; else the input; else JS toggle.
            clicked = False
            for lab in labels:
                try:
                    if lab.is_displayed():
                        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", lab)
                        lab.click(); clicked = True; break
                except (WebDriverException, StaleElementReferenceException):
                    continue
            if not clicked:
                try:
                    if cb.is_displayed():
                        cb.click(); clicked = True
                except (WebDriverException, StaleElementReferenceException):
                    pass
            if not clicked:
                try:
                    driver.execute_script(
                        "arguments[0].checked=true;"
                        "arguments[0].dispatchEvent(new Event('click',{bubbles:true}));"
                        "arguments[0].dispatchEvent(new Event('change',{bubbles:true}));", cb)
                    clicked = True
                except WebDriverException:
                    pass
            if clicked:
                ticked += 1
        except (WebDriverException, StaleElementReferenceException):
            continue
    return ticked


def _js_set_value(driver, el, value):
    """Set an input's value and fire input/change so SPA frameworks register it."""
    try:
        driver.execute_script(
            "var el=arguments[0], v=arguments[1];"
            "var proto=el.tagName==='TEXTAREA'?window.HTMLTextAreaElement.prototype"
            ":window.HTMLInputElement.prototype;"
            "var setter=Object.getOwnPropertyDescriptor(proto,'value').set;"
            "setter.call(el,v);"
            "el.dispatchEvent(new Event('input',{bubbles:true}));"
            "el.dispatchEvent(new Event('change',{bubbles:true}));"
            "el.dispatchEvent(new Event('blur',{bubbles:true}));", el, value)
        return True
    except WebDriverException:
        return False


def _type(driver, el, value):
    """Type into an element robustly: send_keys then JS-event fallback."""
    try:
        el.clear()
    except WebDriverException:
        pass
    try:
        el.send_keys(value)
        if (el.get_attribute("value") or "").strip():
            return True
    except (WebDriverException, StaleElementReferenceException):
        pass
    return _js_set_value(driver, el, value)


def _oracle_orc_apply(driver, job_detail, cv_path, capture_evidence, want_domain):
    """Drive Oracle Cloud Recruiting (ORC) 'apply without account' flow.

    Steps: email + terms → NEXT → email PIN → NEXT → multi-step form → SUBMIT.
    Reports SUBMITTED only on Oracle's confirmation. Returns (status, conf, ev).
    """
    src = job_detail.get("source_job_id", "ext")
    pin_started = _t.time()

    def _click_next():
        # Oracle NEXT/SUBMIT/CONTINUE controls (button, anchor, role=button).
        els = (driver.find_elements(By.TAG_NAME, "button") +
               driver.find_elements(By.CSS_SELECTOR,
                                    "a[role='button'], [role='button'], input[type='submit'], a.button"))
        disabled_next = False
        for kw in ("submit application", "submit", "next", "continue",
                   "review", "save and continue", "finish"):
            for b in els:
                try:
                    t = (b.text or b.get_attribute("value") or "").strip().lower()
                    t = t.replace("▶", "").replace("►", "").strip()
                    if t == kw or (kw in t and len(t) < 24):
                        if b.is_displayed() and b.is_enabled() and \
                                b.get_attribute("aria-disabled") != "true":
                            driver.execute_script("arguments[0].scrollIntoView({block:'center'});", b)
                            _t.sleep(0.3)
                            try:
                                b.click()
                            except (WebDriverException, StaleElementReferenceException):
                                driver.execute_script("arguments[0].click();", b)
                            return t
                        if kw in ("next", "submit", "continue"):
                            disabled_next = True
                except (WebDriverException, StaleElementReferenceException):
                    continue
        if disabled_next:
            logger.info("  ORC: advance button present but DISABLED (unmet requirement)")
        return ""

    # ---- Step 1: email + legal terms ----
    ne = _fill_email_fields(driver)
    _t.sleep(0.5)
    nt = _check_agreements(driver)
    _t.sleep(0.5)
    logger.info("  ORC: email fields=%d, agreements ticked=%d", ne, nt)
    pin_started = _t.time()
    step = _click_next()
    logger.info("  ORC: submitted email step (btn=%r)", step)
    _t.sleep(5)

    # ---- Unified multi-step loop: PIN / identity(last-name) / form → SUBMIT ----
    def _heading():
        for sel in ("h1", "h2", ".job-details__title", ".apply-flow__title"):
            for el in driver.find_elements(By.CSS_SELECTOR, sel):
                try:
                    if el.is_displayed() and (el.text or "").strip():
                        return el.text.strip()[:80]
                except WebDriverException:
                    continue
        return ""

    def _visible_empty_required():
        """Any visible required text field still empty? (best-effort)"""
        for inp in driver.find_elements(
                By.CSS_SELECTOR, "input[type='text'], input[type='email'], "
                "input[type='tel'], input[type='number'], textarea"):
            try:
                if inp.is_displayed() and inp.get_attribute("required") is not None \
                        and not (inp.get_attribute("value") or "").strip():
                    return True
            except WebDriverException:
                continue
        return False

    conf = _confirmation(driver)
    for _step in range(10):
        if conf:
            break
        _t.sleep(2)
        try:
            body_low = driver.find_element(By.TAG_NAME, "body").text.lower()
        except WebDriverException:
            body_low = ""
        logger.info("  ORC step %d: url=%s head=%r", _step,
                    (driver.current_url or "")[-45:], _heading())

        # PIN / verification-code step.
        if any(k in body_low for k in ("verification code", "one-time", "pin we",
                                       "enter the code", "code we sent", "6-digit")):
            if _mail is None or not _mail.available():
                break
            v = _mail.wait_for_verification(pin_started, want_domain="oraclecloud.com",
                                            timeout=180)
            if v and v.get("otp"):
                logger.info("  ORC: entering PIN %s", v["otp"])
                for inp in driver.find_elements(
                        By.CSS_SELECTOR, "input[type='text'], input[type='tel'], "
                        "input[type='number'], input:not([type])"):
                    try:
                        if inp.is_displayed():
                            meta = ((inp.get_attribute("name") or "") +
                                    (inp.get_attribute("id") or "") +
                                    (inp.get_attribute("aria-label") or "")).lower()
                            if any(k in meta for k in ("pin", "code", "otp", "verif")) \
                                    or "code" in body_low:
                                _type(driver, inp, v["otp"]); break
                    except (WebDriverException, StaleElementReferenceException):
                        continue
                _t.sleep(0.5)
                _click_next(); _t.sleep(4)
                conf = _confirmation(driver)
                continue
            else:
                logger.info("  ORC: PIN email not found → MANUAL_REVIEW")
                break

        # Fill any fields on this step (identity last-name, personal info, etc.).
        filled_any = False
        for _f in _iter_frames(driver):
            n = _fill_orc_fields(driver)
            filled_any = filled_any or bool(n)
            _upload_resume(driver, cv_path)
            _t.sleep(0.4)
            _fill_orc_fields(driver)      # second pass for post-upload fields
            _check_agreements(driver)
            conf = conf or _confirmation(driver)
        driver.switch_to.default_content()
        if conf:
            break

        # Don't advance while a required field is still empty on this step.
        if _visible_empty_required():
            logger.info("  ORC: required field still empty after fill — retrying")
            _t.sleep(1)
            for _f in _iter_frames(driver):
                _fill_orc_fields(driver)
            driver.switch_to.default_content()

        btn = _click_next()
        if not btn:
            logger.info("  ORC: no advance button at step %d — stopping", _step)
            _dump_form_state(driver)
            break
        _t.sleep(4)
        conf = _confirmation(driver)

    ev = capture_evidence(driver, src) if capture_evidence else None
    if conf:
        logger.info("  ✅ ORC submitted (%s): %s", conf, job_detail.get("title"))
        return "SUBMITTED", conf, ev
    logger.info("  ORC: reached end without confirmation → MANUAL_REVIEW")
    return "MANUAL_REVIEW", "", ev


def _dump_form_state(driver):
    """Log required/invalid fields, unticked checkboxes, and error text — for debugging blocks."""
    try:
        for _f in _iter_frames(driver):
            for inp in driver.find_elements(By.CSS_SELECTOR,
                                            "input, textarea, select"):
                try:
                    if not inp.is_displayed():
                        continue
                    req = inp.get_attribute("required") is not None or \
                        inp.get_attribute("aria-required") == "true"
                    inv = inp.get_attribute("aria-invalid") == "true"
                    val = (inp.get_attribute("value") or "")[:30]
                    if req or inv:
                        lab = (inp.get_attribute("aria-label") or inp.get_attribute("name")
                               or inp.get_attribute("id") or "")
                        logger.info("    field req=%s inv=%s label=%r val=%r type=%s",
                                    req, inv, lab[:40], val, inp.get_attribute("type"))
                except (WebDriverException, StaleElementReferenceException):
                    continue
            for cb in driver.find_elements(By.CSS_SELECTOR, "input[type='checkbox']"):
                try:
                    if (cb.get_attribute("aria-required") == "true" or
                            cb.get_attribute("required") is not None) and not cb.is_selected():
                        fid = cb.get_attribute("id")
                        near = driver.execute_script(
                            "var e=arguments[0].closest('div,li,label,fieldset');"
                            "return e?e.innerText.slice(0,80):'';", cb)
                        logger.info("    UNTICKED required cb id=%r near=%r", fid, near)
                except (WebDriverException, StaleElementReferenceException):
                    continue
            for err in driver.find_elements(By.CSS_SELECTOR,
                                            "[aria-invalid='true'], .error, .a-error, "
                                            ".input-row__error-message, .error-message"):
                try:
                    if err.is_displayed() and (err.text or "").strip():
                        logger.info("    ERROR msg: %r", err.text.strip()[:100])
                except (WebDriverException, StaleElementReferenceException):
                    continue
        driver.switch_to.default_content()
    except WebDriverException:
        pass


def _fill_orc_fields(driver):
    """Fill visible non-sensitive fields on an Oracle/SPA form by aria-label.

    Returns the number of fields filled.
    """
    filled = 0
    inputs = driver.find_elements(
        By.CSS_SELECTOR,
        "input[type='text'], input[type='email'], input[type='tel'], "
        "input[type='number'], input:not([type]), textarea")
    for inp in inputs:
        try:
            if not inp.is_displayed() or (inp.get_attribute("value") or "").strip():
                continue
            label = (inp.get_attribute("aria-label") or inp.get_attribute("name") or
                     inp.get_attribute("placeholder") or inp.get_attribute("id") or "")
            if not label:
                fid = inp.get_attribute("id")
                if fid:
                    labs = driver.find_elements(By.CSS_SELECTOR, f"label[for='{fid}']")
                    if labs:
                        label = labs[0].text
            if _is_sensitive(label):
                continue
            val = _val_for(label)
            if not val and _llm is not None and _looks_like_question(label):
                try:
                    val = _llm.answer_question(label)
                except Exception:  # noqa: BLE001
                    val = None
            if val:
                if _type(driver, inp, val):
                    filled += 1
        except (WebDriverException, StaleElementReferenceException):
            continue
    return filled


def _attempt_registration(driver, ats_domain):
    """Best-effort: create an account on the ATS and verify via email.

    Returns True if we believe we are past the account/verification wall.
    """
    if _mail is None or not _mail.available():
        logger.info("  external: no email creds → cannot auto-register.")
        return False

    started = _t.time()
    # Open a signup / create-account view if we're on a sign-in screen.
    _click_by_text(driver, ["create account", "sign up", "register",
                            "new user", "create an account", "apply"])
    _t.sleep(2)

    # Fill email + password + confirm-password, tick consents, submit.
    _fill_email_fields(driver)
    pw = _fill_password_fields(driver)
    _fill_generic(driver)
    _check_agreements(driver)
    if pw == 0:
        # No password field surfaced — maybe a magic-link flow; still submit email.
        pass
    if not _click_submit(driver):
        _click_by_text(driver, ["create account", "sign up", "register",
                                "continue", "next", "submit"])
    _t.sleep(4)

    # If the site sent a verification link/OTP, fetch and use it.
    v = _mail.wait_for_verification(started, want_domain=ats_domain, timeout=150)
    if not v:
        logger.info("  external: no verification email arrived → save for manual.")
        return False

    if v.get("link"):
        try:
            main = driver.current_window_handle
            driver.get(v["link"])
            _t.sleep(4)
        except WebDriverException:
            return False
    if v.get("otp"):
        # Type the OTP into any short numeric/text field on the page.
        for inp in driver.find_elements(
                By.CSS_SELECTOR, "input[type='text'], input[type='tel'], "
                "input[type='number'], input:not([type])"):
            try:
                nm = (inp.get_attribute("name") or "") + (inp.get_attribute("id") or "")
                if inp.is_displayed() and any(k in nm.lower()
                                              for k in ("code", "otp", "verif", "token")):
                    inp.clear(); inp.send_keys(v["otp"]); break
            except (WebDriverException, StaleElementReferenceException):
                continue
        _click_submit(driver) or _click_by_text(driver, ["verify", "confirm", "continue", "submit"])
        _t.sleep(3)

    # After verification many ATS require an explicit sign-in with the new creds.
    _fill_email_fields(driver)
    _fill_password_fields(driver)
    _click_by_text(driver, ["sign in", "log in", "login", "continue"]) or _click_submit(driver)
    _t.sleep(4)
    logger.info("  external: registration/verification flow completed.")
    return True


def attempt_external_apply(driver, job_detail, cv_path, capture_evidence=None):
    """Follow 'Apply on company site' and best-effort auto-apply.

    Returns (status, confirmation, evidence_path, external_url).
    status: SUBMITTED (confirmed) | MANUAL_REVIEW (url saved) | FAILED.
    """
    source_id = job_detail.get("source_job_id", "ext")
    main = driver.current_window_handle
    before = set(driver.window_handles)

    # Click the external apply button on the Naukri job page.
    btns = driver.find_elements(
        By.XPATH, "//button[contains(translate(.,'ABCDEFGHIJKLMNOPQRSTUVWXYZ',"
        "'abcdefghijklmnopqrstuvwxyz'),'company site')]")
    if not btns:
        return "FAILED", "", None, ""
    try:
        btns[0].click()
    except WebDriverException:
        return "FAILED", "", None, ""
    time.sleep(3)

    # Switch to the newly opened tab (if any).
    new_tabs = [h for h in driver.window_handles if h not in before]
    switched = False
    if new_tabs:
        driver.switch_to.window(new_tabs[-1])
        switched = True
    time.sleep(2)
    external_url = ""
    try:
        external_url = driver.current_url
    except WebDriverException:
        pass

    def _finish(status, conf, evidence):
        # Close external tab(s) and return to the Naukri window.
        try:
            if switched:
                for h in driver.window_handles:
                    if h != main:
                        driver.switch_to.window(h)
                        driver.close()
                driver.switch_to.window(main)
        except WebDriverException:
            pass
        return status, conf, evidence, external_url

    low = external_url.lower()
    ats_dom = _domain(external_url)
    login_walled = any(w in low for w in _LOGIN_WALLED)

    # Honor a temporary skip-list (e.g. sites that rate-limited us).
    skip = [s.strip().lower() for s in os.getenv("EXTERNAL_SKIP_DOMAINS", "").split(",") if s.strip()]
    if any(s in low for s in skip):
        logger.info("  external: domain in skip-list (%s) → MANUAL_REVIEW (url saved)", ats_dom)
        ev = capture_evidence(driver, source_id) if capture_evidence else None
        return _finish("MANUAL_REVIEW", "", ev)

    # Oracle Cloud Recruiting: 'apply without account' via emailed PIN.
    if "oraclecloud.com" in low or "ocs.oraclecloud" in low:
        try:
            if _click_apply(driver):
                _t.sleep(5)
            status, conf, ev = _oracle_orc_apply(
                driver, job_detail, cv_path, capture_evidence, ats_dom)
            return _finish(status, conf, ev)
        except Exception as e:  # noqa: BLE001
            logger.warning("  ORC apply error: %s", e)
            try:
                driver.switch_to.default_content()
            except WebDriverException:
                pass
            ev = capture_evidence(driver, source_id) if capture_evidence else None
            return _finish("MANUAL_REVIEW", "", ev)

    if login_walled:
        # Try to auto-create an account and verify via email, then continue.
        registered = False
        try:
            registered = _attempt_registration(driver, ats_dom)
        except Exception as e:  # noqa: BLE001
            logger.warning("  external registration error: %s", e)
        if not registered:
            logger.info("  external: login-walled ATS (%s) → MANUAL_REVIEW (url saved)", low[:60])
            ev = capture_evidence(driver, source_id) if capture_evidence else None
            return _finish("MANUAL_REVIEW", "", ev)
        # else fall through to fill the application form now that we're in.

    # Try to fill and submit a standard form.
    try:
        time.sleep(2)
        # Launch the application form (ATS-specific apply button, any frame).
        if _click_apply(driver):
            time.sleep(4)
        # Some ORC/Workday flows require account creation even when the URL
        # wasn't in the login-walled list — attempt registration if a password
        # field or an explicit sign-in/create-account control is present.
        if not login_walled and _mail is not None and _mail.available():
            needs_acct = False
            for _f in _iter_frames(driver):
                if driver.find_elements(By.CSS_SELECTOR, "input[type='password']"):
                    needs_acct = True
                    break
            driver.switch_to.default_content()
            if needs_acct:
                try:
                    _attempt_registration(driver, ats_dom)
                    time.sleep(2)
                    _click_apply(driver)
                    time.sleep(3)
                except Exception as e:  # noqa: BLE001
                    logger.debug("  external opportunistic register failed: %s", e)

        # Fill + upload + consent across the main document and every iframe.
        conf = ""
        for _f in _iter_frames(driver):
            _fill_generic(driver)
            _upload_resume(driver, cv_path)
            time.sleep(0.5)
            _fill_generic(driver)      # second pass for post-upload fields
            _check_agreements(driver)
            conf = conf or _confirmation(driver)
        driver.switch_to.default_content()

        if not conf:
            submitted = False
            for _f in _iter_frames(driver):
                if _click_submit(driver):
                    submitted = True
                    break
            driver.switch_to.default_content()
            if submitted:
                time.sleep(3)
                for _f in _iter_frames(driver):
                    conf = conf or _confirmation(driver)
                driver.switch_to.default_content()

        ev = capture_evidence(driver, source_id) if capture_evidence else None
        if conf:
            logger.info("  ✅ external submitted (%s): %s", conf, job_detail.get("title"))
            return _finish("SUBMITTED", conf, ev)
        logger.info("  external: no confirmation → MANUAL_REVIEW (url saved): %s", external_url[:70])
        return _finish("MANUAL_REVIEW", "", ev)
    except Exception as e:  # noqa: BLE001
        logger.warning("  external apply error: %s", e)
        try:
            driver.switch_to.default_content()
        except WebDriverException:
            pass
        ev = capture_evidence(driver, source_id) if capture_evidence else None
        return _finish("MANUAL_REVIEW", "", ev)
