"""Tests for Naukri apply flow: method resolution, verification, state safety.

Uses a lightweight fake Selenium driver so we exercise the real logic in
naukri_scraper without a browser.
"""

import os
import pytest
from selenium.common.exceptions import NoSuchElementException, TimeoutException
from selenium.webdriver.common.by import By

import scrapers.naukri_scraper as nk
from utils.state_machine import AppMethod


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------
class FakeElement:
    def __init__(self, text="", on_click=None):
        self.text = text
        self._on_click = on_click

    def is_enabled(self):
        return True

    def is_displayed(self):
        return True

    def click(self):
        if self._on_click:
            self._on_click()

    def send_keys(self, *_):
        pass

    def clear(self):
        pass

    def get_attribute(self, _):
        return ""


class FakeLimiter:
    def wait(self):
        pass

    def check_response_text(self, _):
        return False


class FakeWait:
    def __init__(self, driver, timeout):
        self.driver = driver

    def until(self, method):
        for _ in range(3):
            try:
                res = method(self.driver)
                if res:
                    return res
            except NoSuchElementException:
                continue
        raise TimeoutException()


class FakeNaukriDriver:
    """Configurable fake for the Naukri apply/method-resolution flow.

    method: 'ONE_CLICK' | 'EXTERNAL' | 'UNAVAILABLE' | 'TIMEOUT'
    confirm: whether a confirmation appears after clicking apply.
    """

    def __init__(self, method="ONE_CLICK", confirm=True):
        self.current_url = "https://www.naukri.com/job-listings-x-123"
        self.page_source = "<html>job details</html>"
        self.method = method
        self.confirm = confirm
        self.submitted = False
        self.screenshots = []

    def get(self, url):
        self.current_url = url

    def save_screenshot(self, path):
        self.screenshots.append(path)
        try:
            with open(path, "w") as f:
                f.write("evidence")
        except OSError:
            pass
        return True

    def quit(self):
        pass

    def _mark_submitted(self):
        self.submitted = True

    def _has_apply_button(self):
        return self.method == "ONE_CLICK"

    def find_element(self, by, selector):
        if by == By.ID and selector == "apply-button":
            if self._has_apply_button():
                return FakeElement("Apply", on_click=self._mark_submitted)
            raise NoSuchElementException(selector)
        if by == By.CSS_SELECTOR:
            if self.method == "TIMEOUT":
                raise NoSuchElementException(selector)
            return FakeElement("job details")
        if by == By.TAG_NAME and selector == "body":
            body = "Application submitted" if (self.submitted and self.confirm) else "job details"
            return FakeElement(body)
        raise NoSuchElementException(selector)

    def find_elements(self, by, selector):
        s = str(selector).lower()
        # apply button by id
        if by == By.ID and selector == "apply-button":
            return [FakeElement("Apply", on_click=self._mark_submitted)] if self._has_apply_button() else []
        # "Apply on company site" external button
        if "company site" in s:
            return [FakeElement("Apply on company site")] if self.method == "EXTERNAL" else []
        # plain Apply button xpath
        if "normalize-space(.)='apply'" in s or "normalize-space(.)=\"apply\"" in s:
            return [FakeElement("Apply", on_click=self._mark_submitted)] if self._has_apply_button() else []
        # form inputs / radios
        if "input[type='text']" in s or "input[type='radio']" in s:
            return []
        # applied badge xpath
        if "applied" in s:
            return []
        # confirmation selectors
        if any(k in s for k in ("apply-message", "green-text", "success", "apply-status")):
            if self.submitted and self.confirm:
                return [FakeElement("Application submitted")]
            return []
        return []


@pytest.fixture(autouse=True)
def _patch(monkeypatch):
    monkeypatch.setattr(nk, "WebDriverWait", FakeWait)
    art = os.path.join(os.path.dirname(__file__), ".artifacts", "evidence")
    os.makedirs(art, exist_ok=True)
    monkeypatch.setattr(nk, "EVIDENCE_DIR", art)
    monkeypatch.setattr(nk.time, "sleep", lambda *_: None)
    nk._reset_run_state()


def _detail(method="ONE_CLICK"):
    return {
        "url": "https://www.naukri.com/job-listings-x-123",
        "canonical_url": "https://www.naukri.com/job-listings-x-123",
        "source_job_id": "123",
        "title": "Network Test Engineer",
        "company": "Acme",
        "method": method,
    }


# ---------------------------------------------------------------------------
# ELIGIBLE + ONE_CLICK → apply path triggered
# ---------------------------------------------------------------------------
def test_one_click_apply_submits_with_confirmation():
    driver = FakeNaukriDriver(method="ONE_CLICK", confirm=True)
    status, conf, evidence, reason = nk.attempt_apply(driver, _detail("ONE_CLICK"))
    assert status == "SUBMITTED"
    assert "submitted" in conf.lower()
    assert evidence


# ---------------------------------------------------------------------------
# ELIGIBLE + EXTERNAL → skipped (never submitted)
# ---------------------------------------------------------------------------
def test_external_method_never_submitted():
    driver = FakeNaukriDriver(method="EXTERNAL")
    status, conf, evidence, reason = nk.attempt_apply(driver, _detail("EXTERNAL"))
    assert status == "FAILED"
    assert reason == "external"


# ---------------------------------------------------------------------------
# UNKNOWN result → application stays UNKNOWN (never fabricated SUBMITTED)
# ---------------------------------------------------------------------------
def test_no_confirmation_yields_unknown_not_submitted(monkeypatch):
    # Keep the 8s verifier fast and deterministic: no positive signal.
    monkeypatch.setattr(nk, "_verify_submission", lambda *a, **k: ("", ""))
    driver = FakeNaukriDriver(method="ONE_CLICK", confirm=False)
    status, conf, evidence, reason = nk.attempt_apply(driver, _detail("ONE_CLICK"))
    assert status == "UNKNOWN"
    assert status != "SUBMITTED"
    assert conf == ""


# ---------------------------------------------------------------------------
# ELIGIBLE + UNKNOWN → method resolution happens first
# ---------------------------------------------------------------------------
def test_resolve_method_one_click():
    driver = FakeNaukriDriver(method="ONE_CLICK")
    assert nk.resolve_application_method(driver, driver.current_url, FakeLimiter()) == AppMethod.ONE_CLICK.value


def test_resolve_method_external():
    driver = FakeNaukriDriver(method="EXTERNAL")
    assert nk.resolve_application_method(driver, driver.current_url, FakeLimiter()) == AppMethod.EXTERNAL.value


def test_resolve_method_unavailable():
    driver = FakeNaukriDriver(method="UNAVAILABLE")
    assert nk.resolve_application_method(driver, driver.current_url, FakeLimiter()) == AppMethod.UNAVAILABLE.value


def test_resolve_method_unknown_on_page_failure():
    driver = FakeNaukriDriver(method="TIMEOUT")
    url = driver.current_url
    # First failure records the URL; result is UNKNOWN (never guessed).
    assert nk.resolve_application_method(driver, url, FakeLimiter()) == AppMethod.UNKNOWN.value
    # Second failure exhausts the URL; still UNKNOWN, and now cached-skipped.
    assert nk.resolve_application_method(driver, url, FakeLimiter()) == AppMethod.UNKNOWN.value
    assert nk._url_exhausted(url) is True


# ---------------------------------------------------------------------------
# 8s verifier: positive signal via 'Applied' badge / confirmation phrase
# ---------------------------------------------------------------------------
def test_verify_submission_detects_confirmation():
    driver = FakeNaukriDriver(method="ONE_CLICK", confirm=True)
    driver.submitted = True
    conf, _ = nk._verify_submission(driver, timeout=1.0)
    assert conf


def test_verify_submission_returns_empty_without_signal():
    driver = FakeNaukriDriver(method="ONE_CLICK", confirm=False)
    conf, _ = nk._verify_submission(driver, timeout=0.2)
    assert conf == ""
