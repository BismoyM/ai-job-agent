"""Tests for the application state machine and can_apply gating."""

import pytest

from utils.state_machine import (
    JobState, AppStatus, AppMethod, transition, can_apply, checkpoint,
)
import scrapers.naukri_scraper as naukri


# ---------------------------------------------------------------------------
# Invariants: UNKNOWN != FAILED, UNKNOWN != SUBMITTED
# ---------------------------------------------------------------------------
def test_unknown_is_not_submitted():
    assert AppStatus.UNKNOWN != AppStatus.SUBMITTED
    assert AppStatus.UNKNOWN.value != AppStatus.SUBMITTED.value


def test_unknown_is_not_failed():
    assert AppStatus.UNKNOWN != AppStatus.FAILED
    assert AppStatus.UNKNOWN.value != AppStatus.FAILED.value


def test_unknown_is_terminal_never_auto_retried():
    # UNKNOWN must have no outgoing transition to APPLYING (no auto-retry).
    with pytest.raises(ValueError):
        transition(AppStatus.UNKNOWN, AppStatus.APPLYING)


def test_submitted_is_terminal():
    with pytest.raises(ValueError):
        transition(AppStatus.SUBMITTED, AppStatus.APPLYING)


# ---------------------------------------------------------------------------
# can_apply gating
# ---------------------------------------------------------------------------
def _job(job_state="ELIGIBLE", method="ONE_CLICK", status="NOT_STARTED"):
    return {
        "job_state": job_state,
        "application_method": method,
        "application_status": status,
    }


def test_can_apply_true_for_eligible_one_click_not_started():
    assert can_apply(_job()) is True


def test_can_apply_false_for_external_method():
    assert can_apply(_job(method="EXTERNAL")) is False


def test_can_apply_false_for_unknown_method():
    assert can_apply(_job(method="UNKNOWN")) is False


def test_can_apply_false_for_unavailable_method():
    assert can_apply(_job(method="UNAVAILABLE")) is False


def test_can_apply_false_when_applying():
    assert can_apply(_job(status="APPLYING")) is False


def test_can_apply_false_when_submitted():
    assert can_apply(_job(status="SUBMITTED")) is False


def test_can_apply_false_when_not_eligible_state():
    assert can_apply(_job(job_state="SCORED")) is False


# ---------------------------------------------------------------------------
# transition() validity
# ---------------------------------------------------------------------------
def test_valid_app_transition():
    assert transition(AppStatus.NOT_STARTED, AppStatus.APPLYING) == AppStatus.APPLYING
    assert transition(AppStatus.APPLYING, AppStatus.SUBMITTED) == AppStatus.SUBMITTED


def test_valid_job_transition():
    assert transition(JobState.ELIGIBLE, JobState.QUEUED) == JobState.QUEUED
    assert transition(JobState.QUEUED, JobState.DONE) == JobState.DONE


def test_transition_raises_on_invalid():
    with pytest.raises(ValueError):
        transition(AppStatus.NOT_STARTED, AppStatus.SUBMITTED)
    with pytest.raises(ValueError):
        transition(JobState.DONE, JobState.ELIGIBLE)


def test_transition_string_inputs():
    assert transition("NOT_STARTED", "APPLYING") == AppStatus.APPLYING


# ---------------------------------------------------------------------------
# Cisco URL failure cache (per-run)
# ---------------------------------------------------------------------------
def test_url_failure_cache_prevents_third_retry():
    naukri._reset_run_state()
    url = "https://www.naukri.com/job-listings-consulting-engineer-security-cisco-x"
    assert naukri._url_exhausted(url) is False
    assert naukri._record_url_failure(url) == 1
    assert naukri._url_exhausted(url) is False   # 1 strike — still allowed
    assert naukri._record_url_failure(url) == 2
    assert naukri._url_exhausted(url) is True     # 2 strikes — exhausted, no 3rd retry
    # A reset clears the cache for the next run.
    naukri._reset_run_state()
    assert naukri._url_exhausted(url) is False


def test_reset_run_state_clears_cache():
    naukri._record_url_failure("http://a")
    naukri._record_url_failure("http://a")
    assert naukri._url_exhausted("http://a") is True
    naukri._reset_run_state()
    assert naukri._url_exhausted("http://a") is False


# ---------------------------------------------------------------------------
# checkpoint() persistence
# ---------------------------------------------------------------------------
def test_checkpoint_writes_row(store):
    checkpoint(store, "run-1", 42, AppStatus.APPLYING)
    last = store.get_last_checkpoint("run-1", 42)
    assert last is not None
    assert last["state"] == "APPLYING"
    assert last["job_id"] == 42
