"""Tests for deduplication logic and cross-portal duplicate prevention."""

from utils.dedup import (
    normalize_url, compute_job_hash, compute_cross_portal_hash,
    extract_source_job_id, is_duplicate, already_applied,
)


def _job(portal, source_id, company, title, url):
    ch = compute_job_hash(portal, company, title)
    return {
        "portal": portal, "source_job_id": source_id, "canonical_url": normalize_url(url),
        "company": company, "title": title, "location": "Remote",
        "description": "python pytest selenium test automation", "job_hash": ch,
        "match_score": 90, "eligibility_status": "ELIGIBLE",
        "application_method": "EASY_APPLY", "application_status": "NOT_STARTED",
    }


def test_same_job_id_not_inserted_twice(store):
    j = _job("linkedin", "111", "Acme", "SDET", "https://linkedin.com/jobs/view/111/")
    id1 = store.upsert_job(j)
    id2 = store.upsert_job(j)  # same portal+source_job_id
    assert id1 == id2
    assert store.table_counts()["jobs"] == 1


def test_url_normalization_strips_tracking():
    a = normalize_url("https://www.LinkedIn.com/jobs/view/111/?trk=abc&utm_source=x&refId=9")
    b = normalize_url("https://www.linkedin.com/jobs/view/111?refId=other")
    assert a == b
    assert "trk" not in a and "utm_source" not in a


def test_extract_source_job_id_linkedin_naukri_indeed():
    assert extract_source_job_id("https://linkedin.com/jobs/view/123456/", "linkedin") == "123456"
    assert extract_source_job_id("https://naukri.com/job-listings-sdet-acme-987654", "naukri") == "987654"
    assert extract_source_job_id("https://in.indeed.com/viewjob?jk=abc123def", "indeed") == "abc123def"


def test_secondary_dedup_by_canonical_url(store):
    j1 = _job("linkedin", "aaa", "Acme", "SDET", "https://linkedin.com/jobs/view/500/?utm_source=x")
    store.upsert_job(j1)
    # Different source_job_id but SAME canonical url after stripping params.
    canonical = normalize_url("https://linkedin.com/jobs/view/500/?trk=yy")
    dup, reason, existing = is_duplicate(
        store, "linkedin", "bbb", canonical,
        compute_job_hash("linkedin", "OtherCo", "Different Title"),
    )
    assert dup
    assert reason == "SAME_CANONICAL_URL"


def test_cross_portal_hash_prevents_duplicate(store):
    # Same company+title on two portals => tertiary hash collision.
    li = _job("linkedin", "1", "Acme Corp", "Senior SDET",
              "https://linkedin.com/jobs/view/1/")
    store.upsert_job(li)

    same_hash = compute_job_hash("naukri", "Acme Corp", "Senior SDET")
    dup, reason, existing = is_duplicate(
        store, "naukri", "9", normalize_url("https://naukri.com/job-listings-x-9"),
        same_hash,
    )
    assert dup
    assert reason == "CROSS_PORTAL_HASH"
    assert existing["portal"] == "linkedin"


def test_cross_portal_hash_helper_matches_on_company_title():
    h1 = compute_cross_portal_hash("Acme Corp", "Senior SDET")
    h2 = compute_cross_portal_hash("  acme corp ", "senior sdet")
    assert h1 == h2


def test_application_history_never_overwritten(store):
    j = _job("linkedin", "hist1", "Acme", "SDET", "https://linkedin.com/jobs/view/700/")
    job_id = store.upsert_job(j)
    store.record_application(job_id, "linkedin", "FAILED", error="net")
    store.record_application(job_id, "linkedin", "SUBMITTED", confirmation_text="applied")
    store.record_application(job_id, "linkedin", "UNKNOWN")
    apps = store.get_applications_for_job(job_id)
    assert len(apps) == 3  # append-only, nothing overwritten
    statuses = [a["status"] for a in apps]
    assert statuses == ["FAILED", "SUBMITTED", "UNKNOWN"]


def test_already_applied_blocks_non_failed(store):
    j = _job("linkedin", "blk1", "Acme", "SDET", "https://linkedin.com/jobs/view/800/")
    job_id = store.upsert_job(j)
    # Only a FAILED attempt => still retryable.
    store.record_application(job_id, "linkedin", "FAILED", error="timeout")
    assert already_applied(store, job_id) is False
    # A SUBMITTED attempt => blocked forever.
    store.record_application(job_id, "linkedin", "SUBMITTED", confirmation_text="applied")
    assert already_applied(store, job_id) is True


def test_unknown_blocks_retry(store):
    j = _job("naukri", "unk1", "Beta", "SDET", "https://naukri.com/job-listings-x-900")
    job_id = store.upsert_job(j)
    store.record_application(job_id, "naukri", "UNKNOWN")
    # UNKNOWN must NOT be retried automatically.
    assert already_applied(store, job_id) is True
