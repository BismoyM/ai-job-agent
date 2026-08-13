"""
Remote OK scraper — public JSON API (https://remoteok.com/api), no login.

Filters jobs by relevant tags, scores with the networking/security-first
scorer, and stores those with domain_score >= 10. External-apply only.

Returns: {"found": int, "applied": int, "dups": int}
"""

import re
import html
import logging

import requests

from utils.scorer import score_job
from utils.dedup import normalize_url, compute_job_hash, is_duplicate
from utils.rate_limiter import RateLimiter, PortalBlocked
import db.store as store

logger = logging.getLogger(__name__)

PORTAL = "remoteok"
API_URL = "https://remoteok.com/api"
DOMAIN_MIN = 10

# Tag filter — must match at least one of these in the job's tags array
RELEVANT_TAGS = ["network", "security", "devops", "sre", "infrastructure",
                 "qa", "testing", "cyber", "sysadmin", "cloud", "reliability"]
# NOT "test" alone — too generic (matches "Test @ ..." jobs with no tech content)

# Title-based pre-filter — job title must contain at least one of these
TITLE_KEYWORDS = [
    "network", "security", "engineer", "developer", "devops", "sre",
    "infrastructure", "qa", "test", "automation", "platform", "cloud",
    "reliability", "backend", "software", "system", "cyber", "python",
]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}

_TAG_RE = re.compile(r"<[^>]+>")


def _strip_html(text):
    if not text:
        return ""
    return html.unescape(_TAG_RE.sub(" ", text)).strip()


def _is_relevant(tags):
    joined = " ".join(str(t).lower() for t in (tags or []))
    return any(t in joined for t in RELEVANT_TAGS)


def run(dry_run=False):
    """Search Remote OK API, score, store, apply if eligible."""
    limiter = RateLimiter(PORTAL)
    found, applied, dups = 0, 0, 0
    store.update_portal_health(PORTAL, login_status="NA")

    try:
        limiter.wait()
        resp = requests.get(API_URL, headers=HEADERS, timeout=20)
        if limiter.check_status_code(resp.status_code):
            raise PortalBlocked(f"RemoteOK HTTP {resp.status_code}")
        data = resp.json()
    except PortalBlocked as e:
        logger.warning("RemoteOK blocked — stopping: %s", e)
        store.update_portal_health(PORTAL, login_status="BLOCKED", inc_error=1)
        return {"found": 0, "applied": 0, "dups": 0}
    except Exception as e:  # noqa: BLE001
        logger.warning("RemoteOK fetch failed: %s", e)
        store.update_portal_health(PORTAL, login_status="ERROR", inc_error=1)
        return {"found": 0, "applied": 0, "dups": 0}

    # First element is often a legal/metadata notice — skip non-job dicts.
    jobs = [j for j in data if isinstance(j, dict) and (j.get("id") or j.get("position"))]
    logger.info("  RemoteOK: %d jobs returned", len(jobs))

    for j in jobs:
        tags = j.get("tags", [])
        if not _is_relevant(tags):
            continue

        source_id = str(j.get("id", "")).strip()
        title = j.get("position", "") or j.get("title", "")
        # Pre-filter: skip obviously non-tech job titles
        title_lower = title.lower()
        if not any(kw in title_lower for kw in TITLE_KEYWORDS):
            continue
        company = j.get("company", "") or "RemoteOK"
        url = (j.get("url", "") or "").split("?")[0]
        description = _strip_html(j.get("description", ""))
        location = j.get("location", "") or "Remote"
        if not source_id or not title or not url:
            continue

        canonical = normalize_url(url)
        job_hash = compute_job_hash(PORTAL, company, title)

        dup, reason, _ = is_duplicate(store, PORTAL, source_id, canonical, job_hash)
        if dup:
            dups += 1
            continue

        text_loc = f"{location} remote " + " ".join(str(t) for t in tags)
        result = score_job(title, description + " " + " ".join(str(t) for t in tags),
                           text_loc)
        if result["domain_score"] < DOMAIN_MIN:
            continue
        if result["rejection_reasons"]:
            continue

        if dry_run:
            logger.info("DRY RUN: RemoteOK would store %s @ %s (score %d, %s)",
                        title, company, result["total"], result["priority"])
            found += 1
            continue

        store.upsert_job({
            "portal": PORTAL,
            "source_job_id": source_id,
            "canonical_url": canonical,
            "company": company,
            "title": title,
            "location": location,
            "remote_type": "REMOTE",
            "description": description[:5000],
            "skills": result["skills"],
            "job_hash": job_hash,
            "application_method": "EXTERNAL",
            "match_score": result["total"],
            "automation_fit": result["automation_fit"],
            "network_security_fit": result["network_security_fit"],
            "match_reasons": result["match_reasons"],
            "rejection_reasons": result["rejection_reasons"],
            "eligibility_status": result["eligibility"],
            "application_status": "MANUAL_REVIEW",
            "verification_status": "NA",
        })
        found += 1

    store.update_portal_health(PORTAL, login_status="OK")
    logger.info("RemoteOK done — found:%d applied:%d dups:%d", found, applied, dups)
    return {"found": found, "applied": applied, "dups": dups}
