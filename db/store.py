"""
Database layer — SQLite-backed job tracker (hardened, normalized schema).

Tables:
  jobs          — one row per unique job (normalized)
  applications  — immutable, append-only history of every application attempt
  runs          — one row per agent run (used for run-lock + reporting)
  portal_health — per-portal login/throttle health
  daily_limits  — per-day application counters

Design principles:
  * applications is APPEND-ONLY. We never UPDATE or DELETE rows there.
  * SUBMITTED is only ever written after verified portal confirmation.
  * All timestamps are timezone-aware UTC ISO-8601 strings.
"""

import os
import json
import sqlite3
import uuid
from datetime import datetime, timezone

DB_PATH = os.path.join(os.path.dirname(__file__), "jobs.db")

# ---------------------------------------------------------------------------
# Enumerations (kept as plain strings for SQLite portability)
# ---------------------------------------------------------------------------
REMOTE_TYPES = ("REMOTE", "HYBRID", "ONSITE", "UNKNOWN")
APPLICATION_METHODS = ("EASY_APPLY", "ONE_CLICK", "EXTERNAL", "SEARCH_ONLY")
ELIGIBILITY_STATUSES = ("ELIGIBLE", "LOW_SCORE", "REVIEW", "HARD_REJECT")
APPLICATION_STATUSES = (
    "NOT_STARTED", "IN_PROGRESS", "APPLYING", "SUBMITTED", "FAILED",
    "UNKNOWN", "MANUAL_REVIEW",
)
JOB_STATES = ("DISCOVERED", "ENRICHED", "SCORED", "ELIGIBLE", "QUEUED", "DONE")
VERIFICATION_STATUSES = ("VERIFIED", "UNVERIFIED", "FAILED", "NA")
RUN_STATUSES = ("RUNNING", "COMPLETED", "PARTIAL", "FAILED")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def today_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def new_uuid() -> str:
    return str(uuid.uuid4())


def get_conn():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def _json_dump(value) -> str:
    if value is None:
        return "[]"
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------
def _drop_legacy_tables(conn):
    """Drop pre-hardening tables so we can install the normalized schema.

    Safe because the legacy DB shipped empty; if a legacy `jobs` table exists
    without the new columns we replace it.
    """
    cur = conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    existing = {r[0] for r in cur.fetchall()}
    if "jobs" in existing:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
        if "job_hash" not in cols:  # legacy schema detected
            conn.execute("DROP TABLE IF EXISTS jobs")
            conn.execute("DROP TABLE IF EXISTS applications")
            conn.execute("DROP TABLE IF EXISTS run_log")
        else:
            # In-place additive migration for post-hardening DBs missing the new
            # explainable sub-score columns.
            if "automation_fit" not in cols:
                conn.execute("ALTER TABLE jobs ADD COLUMN automation_fit INTEGER DEFAULT 0")
            if "network_security_fit" not in cols:
                conn.execute("ALTER TABLE jobs ADD COLUMN network_security_fit INTEGER DEFAULT 0")
    conn.commit()


def init_db():
    conn = get_conn()
    try:
        _drop_legacy_tables(conn)
        c = conn.cursor()

        c.execute("""
            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                portal TEXT NOT NULL,
                source_job_id TEXT NOT NULL,
                canonical_url TEXT,
                company TEXT,
                title TEXT,
                location TEXT,
                remote_type TEXT DEFAULT 'UNKNOWN',
                experience_required TEXT,
                employment_type TEXT,
                salary_text TEXT,
                description TEXT,
                skills TEXT DEFAULT '[]',
                posted_at TEXT,
                discovered_at TEXT,
                application_method TEXT DEFAULT 'EXTERNAL',
                job_hash TEXT NOT NULL,
                match_score INTEGER DEFAULT 0,
                automation_fit INTEGER DEFAULT 0,
                network_security_fit INTEGER DEFAULT 0,
                match_reasons TEXT DEFAULT '[]',
                rejection_reasons TEXT DEFAULT '[]',
                eligibility_status TEXT DEFAULT 'REVIEW',
                application_status TEXT DEFAULT 'NOT_STARTED',
                application_attempted_at TEXT,
                application_submitted_at TEXT,
                verification_status TEXT DEFAULT 'NA',
                last_error TEXT,
                UNIQUE(portal, source_job_id)
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_jobs_hash ON jobs(job_hash)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_jobs_canon ON jobs(canonical_url)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(application_status)")

        # Immutable, append-only application history.
        c.execute("""
            CREATE TABLE IF NOT EXISTS applications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id INTEGER,
                attempt_id TEXT NOT NULL,
                portal TEXT NOT NULL,
                status TEXT NOT NULL,
                attempted_at TEXT,
                submitted_at TEXT,
                evidence_path TEXT,
                confirmation_text TEXT,
                error TEXT,
                run_id TEXT
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_app_job ON applications(job_id)")

        c.execute("""
            CREATE TABLE IF NOT EXISTS runs (
                run_id TEXT PRIMARY KEY,
                started_at TEXT,
                ended_at TEXT,
                status TEXT DEFAULT 'RUNNING',
                lock_acquired INTEGER DEFAULT 0,
                linkedin_found INTEGER DEFAULT 0,
                linkedin_applied INTEGER DEFAULT 0,
                linkedin_errors INTEGER DEFAULT 0,
                naukri_found INTEGER DEFAULT 0,
                naukri_applied INTEGER DEFAULT 0,
                naukri_errors INTEGER DEFAULT 0,
                indeed_found INTEGER DEFAULT 0,
                total_rejected INTEGER DEFAULT 0,
                total_duplicates_prevented INTEGER DEFAULT 0
            )
        """)

        c.execute("""
            CREATE TABLE IF NOT EXISTS portal_health (
                portal TEXT PRIMARY KEY,
                last_checked TEXT,
                login_status TEXT,
                error_count INTEGER DEFAULT 0,
                throttled_until TEXT
            )
        """)

        c.execute("""
            CREATE TABLE IF NOT EXISTS daily_limits (
                date TEXT PRIMARY KEY,
                linkedin_applied INTEGER DEFAULT 0,
                naukri_applied INTEGER DEFAULT 0,
                total_applied INTEGER DEFAULT 0
            )
        """)

        # --- Additive migration: job_state (pipeline stage) column ---
        job_cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
        if "job_state" not in job_cols:
            c.execute("ALTER TABLE jobs ADD COLUMN job_state TEXT DEFAULT 'DISCOVERED'")
            # Backfill pipeline stage from existing status columns.
            c.execute("UPDATE jobs SET job_state='DONE' "
                      "WHERE application_status IN ('SUBMITTED','FAILED','MANUAL_REVIEW')")
            c.execute("UPDATE jobs SET job_state='ELIGIBLE' "
                      "WHERE eligibility_status='ELIGIBLE' AND job_state='DISCOVERED'")
            c.execute("UPDATE jobs SET job_state='SCORED' "
                      "WHERE match_score > 0 AND job_state='DISCOVERED'")

        # --- Checkpoints table (crash-recovery / state trail) ---
        c.execute("""
            CREATE TABLE IF NOT EXISTS checkpoints (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                job_id INTEGER NOT NULL,
                state TEXT NOT NULL,
                attempt INTEGER DEFAULT 0,
                error TEXT,
                updated_at TEXT DEFAULT (datetime('now'))
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_ckpt_run_job "
                  "ON checkpoints(run_id, job_id)")

        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------
JOB_FIELDS = (
    "portal", "source_job_id", "canonical_url", "company", "title", "location",
    "remote_type", "experience_required", "employment_type", "salary_text",
    "description", "skills", "posted_at", "discovered_at", "application_method",
    "job_hash", "match_score", "automation_fit", "network_security_fit",
    "match_reasons", "rejection_reasons",
    "eligibility_status", "application_status", "application_attempted_at",
    "application_submitted_at", "verification_status", "last_error",
)


def _normalize_job_dict(job: dict) -> dict:
    j = dict(job)
    j.setdefault("discovered_at", utcnow_iso())
    j.setdefault("remote_type", "UNKNOWN")
    j.setdefault("application_method", "EXTERNAL")
    j.setdefault("match_score", 0)
    j.setdefault("automation_fit", 0)
    j.setdefault("network_security_fit", 0)
    j.setdefault("eligibility_status", "REVIEW")
    j.setdefault("application_status", "NOT_STARTED")
    j.setdefault("verification_status", "NA")
    for k in ("skills", "match_reasons", "rejection_reasons"):
        j[k] = _json_dump(j.get(k))
    for k in JOB_FIELDS:
        j.setdefault(k, None)
    return j


def upsert_job(job: dict) -> int:
    """Insert a job if new (by portal+source_job_id), else update mutable fields.

    Returns the job's row id. Does NOT change application_status if the row
    already exists (protects committed application state).
    """
    j = _normalize_job_dict(job)
    conn = get_conn()
    try:
        existing = conn.execute(
            "SELECT id FROM jobs WHERE portal=? AND source_job_id=?",
            (j["portal"], j["source_job_id"]),
        ).fetchone()
        if existing:
            conn.execute("""
                UPDATE jobs SET
                    canonical_url=:canonical_url, company=:company, title=:title,
                    location=:location, remote_type=:remote_type,
                    experience_required=:experience_required,
                    employment_type=:employment_type, salary_text=:salary_text,
                    description=:description, skills=:skills, posted_at=:posted_at,
                    application_method=:application_method, job_hash=:job_hash,
                    match_score=:match_score, match_reasons=:match_reasons,
                    automation_fit=:automation_fit,
                    network_security_fit=:network_security_fit,
                    rejection_reasons=:rejection_reasons,
                    eligibility_status=:eligibility_status
                WHERE id=:id
            """, {**j, "id": existing["id"]})
            conn.commit()
            return existing["id"]
        cols = ", ".join(JOB_FIELDS)
        placeholders = ", ".join(f":{k}" for k in JOB_FIELDS)
        cur = conn.execute(
            f"INSERT INTO jobs ({cols}) VALUES ({placeholders})", j
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def job_exists(portal: str, source_job_id: str) -> bool:
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT 1 FROM jobs WHERE portal=? AND source_job_id=?",
            (portal, source_job_id),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def find_job_by_hash(job_hash: str):
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT * FROM jobs WHERE job_hash=? LIMIT 1", (job_hash,)
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def find_job_by_canonical(canonical_url: str):
    if not canonical_url:
        return None
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT * FROM jobs WHERE canonical_url=? LIMIT 1", (canonical_url,)
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_job(job_id: int):
    conn = get_conn()
    try:
        row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def find_job_by_source(portal: str, source_job_id: str):
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT * FROM jobs WHERE portal=? AND source_job_id=? LIMIT 1",
            (portal, source_job_id)
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def update_job_application_state(job_id: int, **fields):
    """Update mutable application-tracking columns on a job row."""
    allowed = {
        "application_status", "application_attempted_at",
        "application_submitted_at", "verification_status", "last_error",
    }
    sets = {k: v for k, v in fields.items() if k in allowed}
    if not sets:
        return
    clause = ", ".join(f"{k}=:{k}" for k in sets)
    conn = get_conn()
    try:
        conn.execute(f"UPDATE jobs SET {clause} WHERE id=:id",
                     {**sets, "id": job_id})
        conn.commit()
    finally:
        conn.close()


def update_job_state(job_id: int, job_state: str):
    """Update the pipeline-stage column (job_state) on a job row."""
    if job_state not in JOB_STATES:
        raise ValueError(f"Invalid job_state: {job_state}")
    conn = get_conn()
    try:
        conn.execute("UPDATE jobs SET job_state=? WHERE id=?", (job_state, job_id))
        conn.commit()
    finally:
        conn.close()


def update_app_status(job_id: int, app_status: str, error: str = None):
    """Update the application-transaction status (and optional last_error)."""
    if app_status not in APPLICATION_STATUSES:
        raise ValueError(f"Invalid application status: {app_status}")
    conn = get_conn()
    try:
        conn.execute(
            "UPDATE jobs SET application_status=?, last_error=? WHERE id=?",
            (app_status, error, job_id),
        )
        conn.commit()
    finally:
        conn.close()


def get_eligible_queued_jobs(portal: str):
    """Return jobs eligible for auto-apply on a portal.

    Criteria: ELIGIBLE, ONE_CLICK method, application NOT_STARTED. These are the
    only jobs that ``state_machine.can_apply`` will approve.
    """
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM jobs WHERE portal=? AND eligibility_status='ELIGIBLE' "
            "AND application_method='ONE_CLICK' AND application_status='NOT_STARTED' "
            "ORDER BY match_score DESC",
            (portal,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_eligible_easy_apply_jobs(portal: str, limit: int = 50):
    """Return ELIGIBLE + EASY_APPLY + NOT_STARTED jobs for backlog drain.

    These jobs were discovered in earlier runs but never applied to, typically
    because they aged out of the weekly search filter and stopped appearing.
    Ordered by match_score DESC so the best matches are attempted first.
    """
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM jobs WHERE portal=? AND eligibility_status='ELIGIBLE' "
            "AND application_method='EASY_APPLY' "
            "AND application_status IN ('NOT_STARTED', 'FAILED') "
            "AND length(description) >= 200 "
            "ORDER BY match_score DESC LIMIT ?",
            (portal, limit),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def write_checkpoint(run_id: str, job_id: int, state: str, attempt: int = 0,
                     error: str = None) -> int:
    """Append a checkpoint row for crash recovery / audit. Returns row id."""
    conn = get_conn()
    try:
        cur = conn.execute(
            "INSERT INTO checkpoints (run_id, job_id, state, attempt, error, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (run_id, job_id, state, attempt, error, utcnow_iso()),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def get_last_checkpoint(run_id: str, job_id: int):
    """Return the most recent checkpoint for a (run_id, job_id), or None."""
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT * FROM checkpoints WHERE run_id=? AND job_id=? "
            "ORDER BY id DESC LIMIT 1",
            (run_id, job_id),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()
def record_application(job_id: int, portal: str, status: str, run_id: str = None,
                       attempt_id: str = None, submitted_at: str = None,
                       evidence_path: str = None, confirmation_text: str = None,
                       error: str = None) -> str:
    """Append an immutable application record. Returns attempt_id.

    This NEVER updates an existing row — history is preserved forever.
    """
    if status not in APPLICATION_STATUSES:
        raise ValueError(f"Invalid application status: {status}")
    attempt_id = attempt_id or new_uuid()
    conn = get_conn()
    try:
        conn.execute("""
            INSERT INTO applications
              (job_id, attempt_id, portal, status, attempted_at, submitted_at,
               evidence_path, confirmation_text, error, run_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (job_id, attempt_id, portal, status, utcnow_iso(), submitted_at,
              evidence_path, confirmation_text, error, run_id))
        conn.commit()
        return attempt_id
    finally:
        conn.close()


def get_applications_for_job(job_id: int):
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM applications WHERE job_id=? ORDER BY id", (job_id,)
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def has_prior_application(job_id: int) -> bool:
    """True if any prior application attempt exists with status != FAILED.

    A FAILED attempt may be retried; anything else (IN_PROGRESS/SUBMITTED/
    UNKNOWN/MANUAL_REVIEW) must block re-application.
    """
    if job_id is None:
        return False
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT 1 FROM applications WHERE job_id=? AND status != 'FAILED' LIMIT 1",
            (job_id,),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Runs / run-lock
# ---------------------------------------------------------------------------
def create_run(run_id: str, lock_acquired: bool = True) -> str:
    conn = get_conn()
    try:
        conn.execute("""
            INSERT INTO runs (run_id, started_at, status, lock_acquired)
            VALUES (?, ?, 'RUNNING', ?)
        """, (run_id, utcnow_iso(), 1 if lock_acquired else 0))
        conn.commit()
        return run_id
    finally:
        conn.close()


def active_run_exists(within_hours: float = 2.0):
    """Return the most recent RUNNING run started within `within_hours`, else None."""
    from datetime import timedelta
    cutoff = datetime.now(timezone.utc) - timedelta(hours=within_hours)
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM runs WHERE status='RUNNING' ORDER BY started_at DESC"
        ).fetchall()
        for r in rows:
            try:
                started = datetime.fromisoformat(r["started_at"])
            except (TypeError, ValueError):
                continue
            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            if started > cutoff:
                return dict(r)
        return None
    finally:
        conn.close()


def finish_run(run_id: str, status: str, **counters):
    if status not in RUN_STATUSES:
        raise ValueError(f"Invalid run status: {status}")
    allowed = {
        "linkedin_found", "linkedin_applied", "linkedin_errors",
        "naukri_found", "naukri_applied", "naukri_errors",
        "indeed_found", "total_rejected", "total_duplicates_prevented",
    }
    sets = {k: v for k, v in counters.items() if k in allowed}
    clause = "".join(f", {k}=:{k}" for k in sets)
    conn = get_conn()
    try:
        conn.execute(
            f"UPDATE runs SET status=:status, ended_at=:ended_at{clause} "
            f"WHERE run_id=:run_id",
            {**sets, "status": status, "ended_at": utcnow_iso(), "run_id": run_id},
        )
        conn.commit()
    finally:
        conn.close()


def mark_stale_runs_failed(older_than_hours: float = 2.0):
    """Mark any RUNNING run older than the cutoff as FAILED (crash recovery)."""
    from datetime import timedelta
    cutoff = datetime.now(timezone.utc) - timedelta(hours=older_than_hours)
    conn = get_conn()
    try:
        rows = conn.execute("SELECT run_id, started_at FROM runs WHERE status='RUNNING'").fetchall()
        for r in rows:
            try:
                started = datetime.fromisoformat(r["started_at"])
            except (TypeError, ValueError):
                started = None
            if started is not None:
                if started.tzinfo is None:
                    started = started.replace(tzinfo=timezone.utc)
                if started > cutoff:
                    continue
            conn.execute(
                "UPDATE runs SET status='FAILED', ended_at=? WHERE run_id=?",
                (utcnow_iso(), r["run_id"]),
            )
        conn.commit()
    finally:
        conn.close()


def get_last_run():
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT * FROM runs ORDER BY started_at DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Portal health
# ---------------------------------------------------------------------------
def update_portal_health(portal: str, login_status: str = None,
                         inc_error: int = 0, throttled_until: str = None):
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT * FROM portal_health WHERE portal=?", (portal,)
        ).fetchone()
        if row is None:
            conn.execute("""
                INSERT INTO portal_health (portal, last_checked, login_status,
                                           error_count, throttled_until)
                VALUES (?, ?, ?, ?, ?)
            """, (portal, utcnow_iso(), login_status, inc_error, throttled_until))
        else:
            new_errors = (row["error_count"] or 0) + inc_error
            conn.execute("""
                UPDATE portal_health SET last_checked=?,
                    login_status=COALESCE(?, login_status),
                    error_count=?,
                    throttled_until=COALESCE(?, throttled_until)
                WHERE portal=?
            """, (utcnow_iso(), login_status, new_errors, throttled_until, portal))
        conn.commit()
    finally:
        conn.close()


def get_portal_health(portal: str = None):
    conn = get_conn()
    try:
        if portal:
            row = conn.execute(
                "SELECT * FROM portal_health WHERE portal=?", (portal,)
            ).fetchone()
            return dict(row) if row else None
        rows = conn.execute("SELECT * FROM portal_health").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Daily limits
# ---------------------------------------------------------------------------
def _ensure_today_row(conn, date: str):
    conn.execute(
        "INSERT OR IGNORE INTO daily_limits (date) VALUES (?)", (date,)
    )


def get_daily_counts(date: str = None) -> dict:
    date = date or today_str()
    conn = get_conn()
    try:
        _ensure_today_row(conn, date)
        conn.commit()
        row = conn.execute(
            "SELECT * FROM daily_limits WHERE date=?", (date,)
        ).fetchone()
        return dict(row) if row else {
            "date": date, "linkedin_applied": 0, "naukri_applied": 0, "total_applied": 0,
        }
    finally:
        conn.close()


def increment_daily(portal: str, date: str = None):
    date = date or today_str()
    col = {"linkedin": "linkedin_applied", "naukri": "naukri_applied"}.get(portal)
    conn = get_conn()
    try:
        _ensure_today_row(conn, date)
        if col:
            conn.execute(
                f"UPDATE daily_limits SET {col}={col}+1, total_applied=total_applied+1 "
                f"WHERE date=?", (date,)
            )
        else:
            conn.execute(
                "UPDATE daily_limits SET total_applied=total_applied+1 WHERE date=?",
                (date,),
            )
        conn.commit()
    finally:
        conn.close()


def daily_limit_reached(portal: str, per_portal_max: int, total_max: int,
                        date: str = None) -> bool:
    counts = get_daily_counts(date)
    if counts["total_applied"] >= total_max:
        return True
    col = {"linkedin": "linkedin_applied", "naukri": "naukri_applied"}.get(portal)
    if col and counts[col] >= per_portal_max:
        return True
    return False


# ---------------------------------------------------------------------------
# Stats / reporting
# ---------------------------------------------------------------------------
def get_stats() -> dict:
    conn = get_conn()
    try:
        total = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        submitted = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE application_status='SUBMITTED'"
        ).fetchone()[0]
        by_portal = conn.execute("""
            SELECT portal, COUNT(*) AS cnt FROM jobs GROUP BY portal
        """).fetchall()
        return {
            "total_jobs_found": total,
            "total_applied": submitted,
            "by_portal": {r["portal"]: r["cnt"] for r in by_portal},
        }
    finally:
        conn.close()


def table_counts() -> dict:
    conn = get_conn()
    try:
        out = {}
        for t in ("jobs", "applications", "runs", "portal_health", "daily_limits"):
            try:
                out[t] = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            except sqlite3.OperationalError:
                out[t] = None
        return out
    finally:
        conn.close()


def recent_errors(hours: int = 24):
    from datetime import timedelta
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    conn = get_conn()
    try:
        rows = conn.execute("""
            SELECT job_id, portal, status, error, attempted_at
            FROM applications
            WHERE error IS NOT NULL AND error != '' AND attempted_at >= ?
            ORDER BY attempted_at DESC
        """, (cutoff,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()
