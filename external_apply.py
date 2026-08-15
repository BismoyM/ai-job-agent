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


def _is_sensitive(text):
    t = (text or "").lower()
    return any(k in t for k in _SENSITIVE)


def _val_for(label):
    """Map a field label to a known non-sensitive value, else None."""
    l = (label or "").lower()
    if _is_sensitive(l):
        return None
    if "first name" in l or l.strip() in ("first", "fname"):
        return _FIRST
    if "last name" in l or l.strip() in ("last", "lname", "surname"):
        return _LAST
    if "full name" in l or (l.strip() in ("name",)):
        return _NAME
    if "email" in l:
        return _EMAIL
    if "phone" in l or "mobile" in l or "contact number" in l:
        return _PHONE
    if "linkedin" in l:
        return _LINKEDIN
    if "current location" in l or "current city" in l or l.strip() == "city" \
            or "location" in l:
        return _CITY
    if "years" in l and "experience" in l:
        return os.getenv("APPLICANT_EXPERIENCE_YEARS", "5")
    return None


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
                     inp.get_attribute("name") or "")
            if not label:
                # try associated <label>
                fid = inp.get_attribute("id")
                if fid:
                    labs = driver.find_elements(By.CSS_SELECTOR, f"label[for='{fid}']")
                    if labs:
                        label = labs[0].text
            val = _val_for(label)
            if not val and _llm is not None and label and not _is_sensitive(label):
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
    if any(w in low for w in _LOGIN_WALLED):
        logger.info("  external: login-walled ATS (%s) → MANUAL_REVIEW (url saved)", low[:60])
        ev = capture_evidence(driver, source_id) if capture_evidence else None
        return _finish("MANUAL_REVIEW", "", ev)

    # Try to fill and submit a standard form.
    try:
        time.sleep(1.5)
        _fill_generic(driver)
        _upload_resume(driver, cv_path)
        time.sleep(1)
        _fill_generic(driver)  # second pass for fields revealed after upload
        # Already-confirmed? (some sites auto-apply on click)
        conf = _confirmation(driver)
        if not conf:
            if _click_submit(driver):
                time.sleep(3)
                conf = _confirmation(driver)
        ev = capture_evidence(driver, source_id) if capture_evidence else None
        if conf:
            logger.info("  ✅ external submitted (%s): %s", conf, job_detail.get("title"))
            return _finish("SUBMITTED", conf, ev)
        logger.info("  external: no confirmation → MANUAL_REVIEW (url saved): %s", external_url[:70])
        return _finish("MANUAL_REVIEW", "", ev)
    except Exception as e:  # noqa: BLE001
        logger.warning("  external apply error: %s", e)
        ev = capture_evidence(driver, source_id) if capture_evidence else None
        return _finish("MANUAL_REVIEW", "", ev)
