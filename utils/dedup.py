"""
Deduplication utilities.

Three-layer dedup strategy (see JOB_AGENT_ARCHITECTURE.md):

  1. Primary   — (portal, source_job_id)  UNIQUE constraint in the jobs table.
  2. Secondary — canonical_url after stripping tracking/query params.
  3. Tertiary  — job_hash = SHA256(portal + company + title)  (cross-portal aware
                 hash uses company+title only so the same role on two portals is
                 recognised; the DB stores a portal-scoped hash too).

A job must NEVER receive a second application because a URL changed, params
changed, it appeared on another portal, the agent restarted, or cron ran twice.
"""

import re
import hashlib
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

# Query params that are pure tracking noise and must be stripped for canonicalization.
TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "trk", "trackingid", "refid", "ref", "src", "source", "recommended",
    "originalsubdomain", "position", "pagenum", "eburi", "algorithm",
    "savedsearchid", "spsrc", "sid", "fromjob", "gclid", "fbclid",
    "origintoken", "sponsored", "campaignid", "ss", "seenreqs",
}


def normalize_url(url: str) -> str:
    """Strip tracking params, lowercase host, drop fragment, remove trailing slash."""
    if not url:
        return ""
    url = url.strip()
    try:
        parts = urlsplit(url)
    except ValueError:
        return url.lower().rstrip("/")
    scheme = (parts.scheme or "https").lower()
    netloc = parts.netloc.lower()
    path = parts.path.rstrip("/")
    kept = [
        (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=False)
        if k.lower() not in TRACKING_PARAMS
    ]
    kept.sort()
    query = urlencode(kept)
    return urlunsplit((scheme, netloc, path, query, ""))


def _norm_text(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").strip().lower())


def compute_job_hash(portal: str, company: str, title: str,
                     source_job_id: str = "") -> str:
    """Portal-AGNOSTIC SHA256 over company+title.

    Rationale: cross-portal dedup ("a job must never get a second application
    because it appeared on another portal") requires the stored job_hash to be
    identical for the same role regardless of portal. We therefore hash only
    company+title. `portal` and `source_job_id` are accepted for call-site
    compatibility but intentionally NOT hashed. (The (portal, source_job_id)
    UNIQUE constraint remains the portal-scoped primary key.)
    """
    basis = f"{_norm_text(company)}|{_norm_text(title)}"
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()


def compute_cross_portal_hash(company: str, title: str) -> str:
    """Portal-agnostic hash (company+title) for cross-portal duplicate detection."""
    basis = f"{_norm_text(company)}|{_norm_text(title)}"
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# source_job_id extraction
# ---------------------------------------------------------------------------
def extract_source_job_id(url: str, portal: str = "") -> str:
    """Extract a stable per-portal source job id from a URL.

    Returns the raw id (no portal prefix); the (portal, source_job_id) pair is
    what the DB uniqueness is built on.
    """
    if not url:
        return ""
    u = url.strip()

    # LinkedIn: /jobs/view/1234567890/  OR  currentJobId=1234567890
    m = re.search(r"/jobs/view/(\d+)", u) or re.search(r"currentJobId=(\d+)", u)
    if m:
        return m.group(1)

    # Naukri: .../job-listings-...-<digits>  OR  jobId=<id>  OR  ?jobId=
    m = re.search(r"jobId[=/-]([0-9a-z]+)", u, re.I)
    if m:
        return m.group(1)
    m = re.search(r"-(\d{6,})(?:$|\?|/)", u)
    if m:
        return m.group(1)

    # Indeed: jk=abc123
    m = re.search(r"[?&]jk=([a-z0-9]+)", u, re.I)
    if m:
        return m.group(1)

    # Fallback: stable hash of the normalized URL.
    return "u" + hashlib.sha256(normalize_url(u).encode()).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Duplicate decision
# ---------------------------------------------------------------------------
def is_duplicate(store, portal: str, source_job_id: str, canonical_url: str,
                 job_hash: str, cross_portal: bool = True):
    """Return (is_dup: bool, reason: str, existing_job: dict|None).

    `store` is the db.store module (dependency-injected so tests can pass a fake).
    Checks, in order:
      1. (portal, source_job_id) exists
      2. canonical_url matches an existing job
      3. job_hash matches (same portal role) — or cross-portal company+title
    """
    if store.job_exists(portal, source_job_id):
        return True, "SAME_PORTAL_SOURCE_ID", None

    existing = store.find_job_by_canonical(canonical_url)
    if existing:
        return True, "SAME_CANONICAL_URL", existing

    existing = store.find_job_by_hash(job_hash)
    if existing:
        reason = "CROSS_PORTAL_HASH" if existing.get("portal") != portal else "SAME_HASH"
        return True, reason, existing

    return False, "", None


def already_applied(store, job_id) -> bool:
    """True if a prior non-FAILED application exists for this job id."""
    return store.has_prior_application(job_id)
