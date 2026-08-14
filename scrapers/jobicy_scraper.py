"""
Jobicy scraper — public REST API (https://jobicy.com/api/v2/remote-jobs).
No login required. Filters by geo + tag for networking/security/QA roles.
International remote jobs only. External-apply only.

API docs: https://jobicy.com/remote-jobs-rss-feed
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

PORTAL = "jobicy"
API_URL = "https://jobicy.com/api/v2/remote-jobs"
DOMAIN_MIN = 10

# (geo, tag) pairs — geo="" means worldwide
SEARCHES = [
    ("",      "network test"),
    ("",      "network qa"),
    ("",      "network security test"),
    ("",      "network automation"),
    ("",      "security test engineer"),
    ("usa",   "network test"),
    ("usa",   "network security"),
    ("uk",    "network test"),
    ("canada","network test"),
    ("",      "network validation"),
    ("",      "protocol test"),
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


def _search(geo: str, tag: str, session: requests.Session,
            limiter: RateLimiter) -> list:
    try:
        limiter.wait()
        params = {"count": 20, "tag": tag}
        if geo:
            params["geo"] = geo
        resp = session.get(API_URL, params=params, headers=HEADERS, timeout=15)
        if resp.status_code != 200:
            logger.warning("Jobicy HTTP %d for geo=%s tag=%s", resp.status_code, geo, tag)
            return []
        data = resp.json()
        return data.get("jobs", [])
    except PortalBlocked:
        raise
    except Exception as e:
        logger.warning("Jobicy error geo=%s tag=%s: %s", geo, tag, e)
        return []


def run(dry_run: bool = False,
        daily_portal_max: int = 30, daily_total_max: int = 50) -> dict:
    found = applied = duplicates = 0
    limiter = RateLimiter("jobicy")

    session = requests.Session()
    session.headers.update(HEADERS)

    seen_ids = set()
    for geo, tag in SEARCHES:
        try:
            jobs = _search(geo, tag, session, limiter)
            logger.info("  Jobicy [geo=%s tag=%s]: %d jobs", geo or "world", tag, len(jobs))
            for job in jobs:
                job_id_ext = str(job.get("id", ""))
                if job_id_ext in seen_ids:
                    duplicates += 1
                    continue
                seen_ids.add(job_id_ext)

                title = job.get("jobTitle", "")
                company = job.get("companyName", "")
                geo_str = job.get("jobGeo", "")
                location = f"Remote, {geo_str}" if geo_str else "Remote"
                desc = _strip_html(job.get("jobDescription") or job.get("jobExcerpt") or "")
                url = job.get("url", "")

                if not title:
                    continue

                result = score_job(title, desc, location)
                if result["dimensions"]["domain_score"]["score"] < DOMAIN_MIN:
                    continue

                canonical = normalize_url(url) if url else url
                job_hash = compute_job_hash(PORTAL, company, title)

                dup, reason, existing = is_duplicate(
                    store, PORTAL, job_id_ext, canonical, job_hash
                )
                if dup:
                    duplicates += 1
                    continue

                db_id = store.upsert_job({
                    "portal": PORTAL,
                    "source_job_id": job_id_ext,
                    "canonical_url": canonical,
                    "title": title,
                    "company": company,
                    "location": location,
                    "description": desc[:5000],
                    "job_hash": job_hash,
                    "application_method": "EXTERNAL",
                    "match_score": result["total"],
                    "match_reasons": result["match_reasons"],
                    "rejection_reasons": result["rejection_reasons"],
                    "eligibility_status": result["eligibility"],
                    "application_status": "NOT_STARTED",
                })
                found += 1
                logger.info("    [jobicy] %s @ %s | %s → score %d (%s)",
                            title, company, location, result["total"], result["decision"])

        except PortalBlocked:
            logger.warning("Jobicy: rate-limited, stopping.")
            break
        except Exception as e:
            logger.warning("Jobicy error: %s", e)

    logger.info("Jobicy done — found:%d applied:%d dups:%d", found, applied, duplicates)
    return {"found": found, "applied": applied, "dups": duplicates}
