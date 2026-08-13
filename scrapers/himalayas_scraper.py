"""
Himalayas scraper — public jobs API (https://himalayas.app/jobs/api), no login.

Pages through the API, filters for network/security/qa/test relevance in the
title/description, scores with the networking/security-first scorer, and stores
jobs with domain_score >= 10. External-apply only.

Returns: {"found": int, "applied": int, "dups": int}
"""

import re
import html
import logging
import hashlib

import requests

from utils.scorer import score_job
from utils.dedup import normalize_url, compute_job_hash, is_duplicate
from utils.rate_limiter import RateLimiter, PortalBlocked
import db.store as store

logger = logging.getLogger(__name__)

PORTAL = "himalayas"
API_URL = "https://himalayas.app/jobs/api"
DOMAIN_MIN = 10
MAX_PAGES = 5
PAGE_SIZE = 100

# Search queries to send to Himalayas — networking/security first
SEARCH_QUERIES = [
    "network test engineer",
    "network qa engineer",
    "network security test",
    "network automation engineer",
    "security test engineer",
    "network validation engineer",
    "sdet network",
    "qa automation engineer",
]

FILTER_TERMS = ["network", "security", "qa", "test", "sdet", "cyber",
                "devops", "sre", "infrastructure"]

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


def _is_relevant(title, description):
    blob = f"{title} {description}".lower()
    return any(t in blob for t in FILTER_TERMS)


def _source_id(job, url):
    for key in ("slug", "id", "guid"):
        if job.get(key):
            return str(job[key])
    return hashlib.sha1((url or "").encode("utf-8")).hexdigest()[:16]


def _fetch_page(query, offset, limiter):
    limiter.wait()
    resp = requests.get(
        API_URL, headers=HEADERS, timeout=20,
        params={"limit": PAGE_SIZE, "offset": offset, "q": query},
    )
    if limiter.check_status_code(resp.status_code):
        raise PortalBlocked(f"Himalayas HTTP {resp.status_code}")
    return resp.json()


def run(dry_run=False):
    """Search Himalayas API with networking/security queries, score, store."""
    limiter = RateLimiter(PORTAL)
    found, applied, dups = 0, 0, 0
    seen_ids = set()
    store.update_portal_health(PORTAL, login_status="NA")

    for query in SEARCH_QUERIES:
        for page in range(2):  # max 2 pages per query
            offset = page * PAGE_SIZE
            try:
                data = _fetch_page(query, offset, limiter)
            except PortalBlocked as e:
                logger.warning("Himalayas blocked — stopping: %s", e)
                store.update_portal_health(PORTAL, login_status="BLOCKED", inc_error=1)
                return {"found": found, "applied": applied, "dups": dups}
            except Exception as e:  # noqa: BLE001
                logger.warning("Himalayas fetch failed (query=%s offset=%d): %s", query, offset, e)
                store.update_portal_health(PORTAL, inc_error=1)
                break

            jobs = data.get("jobs", []) if isinstance(data, dict) else []
            if not jobs:
                break
            logger.info("  Himalayas [%s]: %d jobs (page %d)", query, len(jobs), page + 1)

            for j in jobs:
                title = j.get("title", "")
                company = ""
                comp = j.get("company")
                if isinstance(comp, dict):
                    company = comp.get("name", "")
                elif isinstance(comp, str):
                    company = comp
                if not company:
                    company = j.get("companyName", "") or "Himalayas"

                url = (j.get("applicationUrl") or j.get("url") or "").split("?")[0]
                description = _strip_html(j.get("description", ""))
                if not title or not url:
                    continue
                if not _is_relevant(title, description):
                    continue

                restrictions = j.get("locationRestrictions", "")
                if isinstance(restrictions, (list, tuple)):
                    restrictions = " ".join(str(x) for x in restrictions)
                location = f"remote {restrictions}".strip()

                source_id = _source_id(j, url)
                if source_id in seen_ids:
                    dups += 1
                    continue
                seen_ids.add(source_id)
                canonical = normalize_url(url)
                job_hash = compute_job_hash(PORTAL, company, title)

                dup, reason, _ = is_duplicate(store, PORTAL, source_id, canonical, job_hash)
                if dup:
                    dups += 1
                    continue

                result = score_job(title, description, location)
                if result["domain_score"] < DOMAIN_MIN:
                    continue
                if result["rejection_reasons"]:
                    continue

                if dry_run:
                    logger.info("DRY RUN: Himalayas would store %s @ %s (score %d, %s)",
                                title, company, result["total"], result["priority"])
                    found += 1
                    continue

                store.upsert_job({
                    "portal": PORTAL,
                    "source_job_id": source_id,
                    "canonical_url": canonical,
                    "company": company,
                    "title": title,
                    "location": location or "Remote",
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
    logger.info("Himalayas done — found:%d applied:%d dups:%d", found, applied, dups)
    return {"found": found, "applied": applied, "dups": dups}
