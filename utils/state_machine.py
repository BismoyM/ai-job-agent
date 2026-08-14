"""
Application state machine (pure Python, no external dependencies).

Separates two orthogonal concerns:
  * JobState   — where a job sits in the discovery/enrichment pipeline.
  * AppStatus  — the state of the application *transaction* for that job.

Plus AppMethod — how a job can be applied to.

Critical invariants (enforced by tests):
  * UNKNOWN is NOT FAILED and NOT SUBMITTED.
  * UNKNOWN is never auto-retried (could cause a double application).
  * EXTERNAL means: skip auto-apply but keep the job (good for manual apply).
"""

from enum import Enum


class JobState(str, Enum):
    DISCOVERED = "DISCOVERED"
    ENRICHED = "ENRICHED"
    SCORED = "SCORED"
    ELIGIBLE = "ELIGIBLE"
    QUEUED = "QUEUED"
    DONE = "DONE"


class AppStatus(str, Enum):
    NOT_STARTED = "NOT_STARTED"
    APPLYING = "APPLYING"
    SUBMITTED = "SUBMITTED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"
    MANUAL_REVIEW = "MANUAL_REVIEW"


class AppMethod(str, Enum):
    ONE_CLICK = "ONE_CLICK"
    EXTERNAL = "EXTERNAL"
    UNKNOWN = "UNKNOWN"
    UNAVAILABLE = "UNAVAILABLE"


# ---------------------------------------------------------------------------
# Transition tables
# ---------------------------------------------------------------------------
# Job pipeline: DISCOVERED → ENRICHED → SCORED → ELIGIBLE → QUEUED → DONE
_JOB_TRANSITIONS = {
    JobState.DISCOVERED: {JobState.ENRICHED, JobState.SCORED, JobState.DONE},
    JobState.ENRICHED: {JobState.SCORED, JobState.DONE},
    JobState.SCORED: {JobState.ELIGIBLE, JobState.DONE},
    JobState.ELIGIBLE: {JobState.QUEUED, JobState.DONE},
    JobState.QUEUED: {JobState.DONE},
    JobState.DONE: set(),
}

# Application transaction:
#   NOT_STARTED → APPLYING → {SUBMITTED, FAILED, UNKNOWN, MANUAL_REVIEW}
#   FAILED may be retried (→ APPLYING). UNKNOWN/SUBMITTED are terminal (never
#   auto-retried) to avoid double applications.
_APP_TRANSITIONS = {
    AppStatus.NOT_STARTED: {AppStatus.APPLYING, AppStatus.MANUAL_REVIEW},
    AppStatus.APPLYING: {
        AppStatus.SUBMITTED, AppStatus.FAILED,
        AppStatus.UNKNOWN, AppStatus.MANUAL_REVIEW,
    },
    AppStatus.FAILED: {AppStatus.APPLYING, AppStatus.MANUAL_REVIEW},
    AppStatus.SUBMITTED: set(),
    AppStatus.UNKNOWN: set(),
    AppStatus.MANUAL_REVIEW: set(),
}


def _coerce(value, enum_cls):
    if isinstance(value, enum_cls):
        return value
    try:
        return enum_cls(str(value))
    except ValueError as exc:
        raise ValueError(f"Unknown {enum_cls.__name__}: {value!r}") from exc


def transition(current, event):
    """Return the new state for a valid ``current -> event`` transition.

    ``current`` and ``event`` may be JobState or AppStatus members (or their
    string values). Raises ValueError on an invalid transition.
    """
    for enum_cls, table in ((JobState, _JOB_TRANSITIONS), (AppStatus, _APP_TRANSITIONS)):
        try:
            cur = _coerce(current, enum_cls)
            nxt = _coerce(event, enum_cls)
        except ValueError:
            continue
        if nxt in table.get(cur, set()):
            return nxt
        raise ValueError(f"Invalid transition: {cur.value} -> {nxt.value}")
    raise ValueError(f"Unknown state/event pair: {current!r} -> {event!r}")


def can_apply(job) -> bool:
    """True only when a job is safe to auto-apply.

    Requires ALL of:
      * job_state == ELIGIBLE
      * application_method == ONE_CLICK
      * application_status == NOT_STARTED

    ``job`` may be a dict or sqlite3.Row-like mapping.
    """
    try:
        job_state = job["job_state"] if job["job_state"] is not None else "DISCOVERED"
        method = job["application_method"]
        status = job["application_status"]
    except (KeyError, TypeError, IndexError):
        job_state = (job.get("job_state") if hasattr(job, "get") else None) or "DISCOVERED"
        method = job.get("application_method") if hasattr(job, "get") else None
        status = job.get("application_status") if hasattr(job, "get") else None

    try:
        return (
            _coerce(job_state, JobState) == JobState.ELIGIBLE
            and _coerce(method, AppMethod) == AppMethod.ONE_CLICK
            and _coerce(status, AppStatus) == AppStatus.NOT_STARTED
        )
    except ValueError:
        return False


def checkpoint(store, run_id, job_id, state, attempt=0, error=None):
    """Persist a checkpoint row via the store layer (crash-recovery trail)."""
    state_val = state.value if isinstance(state, Enum) else str(state)
    return store.write_checkpoint(run_id, job_id, state_val, attempt=attempt, error=error)
