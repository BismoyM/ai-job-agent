"""Tests for the database layer: schema, daily limits, run lock, append-only history."""

import pytest


def _job(portal="linkedin", source_id="1", company="Acme", title="SDET"):
    from utils.dedup import compute_job_hash
    return {
        "portal": portal, "source_job_id": source_id,
        "canonical_url": f"https://{portal}.com/jobs/view/{source_id}",
        "company": company, "title": title, "location": "Remote",
        "description": "python test automation", "match_score": 90,
        "job_hash": compute_job_hash(portal, company, title),
        "eligibility_status": "ELIGIBLE", "application_method": "EASY_APPLY",
        "application_status": "NOT_STARTED",
    }


def test_all_tables_created(store):
    counts = store.table_counts()
    for t in ("jobs", "applications", "runs", "portal_health", "daily_limits"):
        assert counts[t] is not None, f"table {t} missing"


def test_jobs_unique_constraint(store):
    store.upsert_job(_job(source_id="42"))
    store.upsert_job(_job(source_id="42", title="Updated SDET"))
    assert store.table_counts()["jobs"] == 1
    # update path preserved application_status
    job = store.find_job_by_canonical("https://linkedin.com/jobs/view/42")
    assert job["title"] == "Updated SDET"


def test_daily_limits_persist(store):
    d = store.today_str()
    store.increment_daily("linkedin", d)
    store.increment_daily("linkedin", d)
    store.increment_daily("naukri", d)
    counts = store.get_daily_counts(d)
    assert counts["linkedin_applied"] == 2
    assert counts["naukri_applied"] == 1
    assert counts["total_applied"] == 3


def test_daily_limit_reached(store):
    d = store.today_str()
    for _ in range(3):
        store.increment_daily("linkedin", d)
    assert store.daily_limit_reached("linkedin", per_portal_max=3, total_max=30, date=d)
    assert not store.daily_limit_reached("naukri", per_portal_max=5, total_max=30, date=d)
    # total cap
    assert store.daily_limit_reached("naukri", per_portal_max=5, total_max=3, date=d)


def test_run_lock_detects_active_run(store):
    run_id = store.new_uuid()
    store.create_run(run_id, lock_acquired=True)
    active = store.active_run_exists(within_hours=2.0)
    assert active is not None
    assert active["run_id"] == run_id


def test_run_lock_clears_after_finish(store):
    run_id = store.new_uuid()
    store.create_run(run_id)
    store.finish_run(run_id, "COMPLETED", linkedin_found=5, linkedin_applied=1)
    assert store.active_run_exists(within_hours=2.0) is None
    last = store.get_last_run()
    assert last["status"] == "COMPLETED"
    assert last["linkedin_found"] == 5


def test_stale_run_marked_failed(store):
    import sqlite3
    run_id = store.new_uuid()
    store.create_run(run_id)
    # Backdate the run 3 hours.
    conn = sqlite3.connect(store.DB_PATH)
    from datetime import datetime, timezone, timedelta
    old = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
    conn.execute("UPDATE runs SET started_at=? WHERE run_id=?", (old, run_id))
    conn.commit()
    conn.close()
    store.mark_stale_runs_failed(older_than_hours=2.0)
    last = store.get_last_run()
    assert last["status"] == "FAILED"
    assert store.active_run_exists(within_hours=2.0) is None


def test_application_history_append_only(store):
    job_id = store.upsert_job(_job(source_id="hist"))
    a1 = store.record_application(job_id, "linkedin", "IN_PROGRESS")
    a2 = store.record_application(job_id, "linkedin", "SUBMITTED", confirmation_text="applied")
    assert a1 != a2
    apps = store.get_applications_for_job(job_id)
    assert len(apps) == 2


def test_invalid_application_status_rejected(store):
    job_id = store.upsert_job(_job(source_id="bad"))
    with pytest.raises(ValueError):
        store.record_application(job_id, "linkedin", "TOTALLY_APPLIED")


def test_portal_health_upsert(store):
    store.update_portal_health("linkedin", login_status="OK")
    store.update_portal_health("linkedin", inc_error=1)
    h = store.get_portal_health("linkedin")
    assert h["login_status"] == "OK"
    assert h["error_count"] == 1
