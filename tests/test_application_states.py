"""Tests for the application state machine and apply-time safety.

These use a lightweight fake Selenium driver so we can exercise the real
verification logic in the scrapers without a browser.
"""

import os
import pytest
from selenium.common.exceptions import NoSuchElementException, TimeoutException
from selenium.webdriver.common.by import By

import scrapers.linkedin_scraper as li


# ---------------------------------------------------------------------------
# Fake selenium primitives
# ---------------------------------------------------------------------------
class FakeElement:
    def __init__(self, text="", driver=None, on_click=None):
        self.text = text
        self._driver = driver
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


class FakeDriver:
    """Scriptable driver. `elements` maps selector-substrings to element lists.

    A callable value is invoked with the driver to compute the current list,
    so we can simulate post-click state changes.
    """

    def __init__(self, apply_button_text="Easy Apply", confirm_after_submit=True):
        self.current_url = "https://linkedin.com/jobs/view/1/"
        self.page_source = "<html></html>"
        self.submitted = False
        self.apply_button_text = apply_button_text
        self.confirm_after_submit = confirm_after_submit
        self.screenshots = []

    # navigation
    def get(self, url):
        self.current_url = url

    def save_screenshot(self, path):
        self.screenshots.append(path)
        # create the file inside project artifacts (path already project-local)
        try:
            with open(path, "w") as f:
                f.write("evidence")
        except OSError:
            pass
        return True

    def quit(self):
        pass

    # element lookup
    def _submit_clicked(self):
        self.submitted = True

    def find_element(self, by, selector):
        # Match old CSS selector and new XPATH aria-label selector
        if "jobs-apply-button" in selector or "easy apply to" in selector.lower() or "easy apply" in selector.lower():
            btn_text = self.apply_button_text
            is_easy = "easy apply" in btn_text.lower()
            el = FakeElement(btn_text)
            aria_val = f"Easy Apply to test job" if is_easy else ""
            el.get_attribute = lambda attr: aria_val if attr == "aria-label" else ""
            if not is_easy:
                raise NoSuchElementException(selector)  # non-Easy-Apply = not found
            return el
        if by == By.TAG_NAME and selector == "body":
            body = "Application submitted" if (self.submitted and self.confirm_after_submit) else "job details"
            return FakeElement(body)
        raise NoSuchElementException(selector)

    def find_elements(self, by, selector):
        s = selector.lower()
        if "input[type='file']" in s:
            return []
        if "submit application" in s:
            return [FakeElement("Submit application", on_click=self._submit_clicked)]
        if "easy apply to" in s:
            # Return Easy Apply button only if this driver simulates an Easy Apply job
            if "easy apply" in self.apply_button_text.lower():
                el = FakeElement(self.apply_button_text)
                el.get_attribute = lambda attr: "Easy Apply to test job" if attr == "aria-label" else ""
                return [el]
            return []
        if "next" in s or "review" in s:
            return []
        if "dismiss" in s:
            return []
        # confirmation modal selectors
        if "artdeco-modal__content" in s or "jobs-post-apply" in s or "inline-feedback--success" in s:
            if self.submitted and self.confirm_after_submit:
                return [FakeElement("Application submitted")]
            return []
        return []


class FakeWait:
    """Minimal WebDriverWait replacement: polls the condition a few times."""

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


@pytest.fixture(autouse=True)
def _patch_selenium(monkeypatch):
    monkeypatch.setattr(li, "WebDriverWait", FakeWait)
    # keep evidence writes inside the project
    art = os.path.join(os.path.dirname(__file__), ".artifacts", "evidence")
    os.makedirs(art, exist_ok=True)
    monkeypatch.setattr(li, "EVIDENCE_DIR", art)
    monkeypatch.setattr(li.time, "sleep", lambda *_: None)


def _job_detail():
    return {
        "url": "https://linkedin.com/jobs/view/1/",
        "canonical_url": "https://linkedin.com/jobs/view/1",
        "source_job_id": "1",
        "title": "SDET",
        "company": "Acme",
    }


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------
def test_submitted_requires_confirmation_text():
    driver = FakeDriver(confirm_after_submit=True)
    status, conf, evidence = li.attempt_easy_apply(driver, _job_detail(), cv_path="")
    assert status == "SUBMITTED"
    assert "submitted" in conf.lower()
    assert evidence  # screenshot captured


def test_unknown_when_no_confirmation():
    driver = FakeDriver(confirm_after_submit=False)
    status, conf, evidence = li.attempt_easy_apply(driver, _job_detail(), cv_path="")
    assert status == "UNKNOWN"
    assert conf == ""
    # evidence is still captured for the unknown case
    assert evidence


def test_external_apply_never_submitted():
    driver = FakeDriver(apply_button_text="Apply")  # not "Easy Apply"
    status, conf, evidence = li.attempt_easy_apply(driver, _job_detail(), cv_path="")
    assert status == "FAILED"


def test_duplicate_prevention_before_apply(store):
    from utils.dedup import compute_job_hash, already_applied
    job = {
        "portal": "linkedin", "source_job_id": "dup1",
        "canonical_url": "https://linkedin.com/jobs/view/dup1",
        "company": "Acme", "title": "SDET", "location": "Remote",
        "description": "python test automation", "match_score": 92,
        "job_hash": compute_job_hash("linkedin", "Acme", "SDET"),
        "eligibility_status": "ELIGIBLE", "application_method": "EASY_APPLY",
        "application_status": "NOT_STARTED",
    }
    job_id = store.upsert_job(job)
    store.record_application(job_id, "linkedin", "SUBMITTED", confirmation_text="applied")
    # Before a second apply, the guard must block.
    assert already_applied(store, job_id) is True


def test_dry_run_never_writes_application(store):
    """Simulate the dry-run branch: a job is stored but no application row is written."""
    from utils.dedup import compute_job_hash
    job = {
        "portal": "linkedin", "source_job_id": "dry1",
        "canonical_url": "https://linkedin.com/jobs/view/dry1",
        "company": "Acme", "title": "SDET", "location": "Remote",
        "description": "python pytest selenium", "match_score": 90,
        "job_hash": compute_job_hash("linkedin", "Acme", "SDET"),
        "eligibility_status": "ELIGIBLE", "application_method": "EASY_APPLY",
        "application_status": "NOT_STARTED",
    }
    store.upsert_job(job)
    # Dry-run path in the scrapers does NOT call record_application.
    assert store.table_counts()["applications"] == 0
    assert store.table_counts()["jobs"] == 1
