"""
Dice.com scraper — uses Dice public search API (no login required).
Searches for networking/security/test roles. External-apply only.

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

PORTAL = "dice"
API_URL = "https://job-search-api.svc.dhigroupinc.com/v1/dice/jobs/search"
DOMAIN_MIN = 10

SEARCH_QUERIES = [
    "Network Test Engineer",
    "Network QA Engineer",
    "Network Security Test Engineer",
    "Network Automation Engineer",
    "Network Validation Engineer",
    "Security Test Engineer",
    "Network Protocol Test Engineer",
]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
    "x-api-key": "1YAt0R9wBg4WfsF9VB2778F5CHLAPMVW3WAZcKd8",
}

_TAG_RE = re.compile(r"<[^>]+>")


def _strip_html(text):
    if not text:
        return ""
    return html.unescape(_TAG_RE.sub(" ", text)).strip()


def _search(query: str, session: requests.Session, limiter: RateLimiter) -> list:
    jobs = []
    try:
        limiter.wait()
        params = {
            "q": query,
            "countryCode2": "US",
            "radius": "30",
            "radiusUnit": "mi",
            "page": 1,
            "pageSize": 20,
            "facets": "employmentType|postedDate|workplaceTypes|employerType|easyApply|isRemote",
            "fields": "id,guid,summary,title,postedDate,modifiedDate,jobLocation.displayName,detailsPageUrl,salary,clientBrandId,companyPageUrl,companyLogoUrl,positionId,companyName,employmentType,isHighlighted,score,easyApply,employerType,workplaceTypes,isRemote",
            "filters.workplaceTypes": "Remote",
            "filters.isRemote": "true",
            "culture.language": "en",
            "recommendations": "true",
            "interactionId": 0,
            "fj": "true",
            "includeRemote": "true",
        }
        resp = session.get(API_URL, params=params, headers=HEADERS, timeout=15)
        if resp.status_code == 403:
            logger.warning("Dice: 403 forbidden — may need API key rotation")
            return jobs
        if resp.status_code != 200:
            logger.warning("Dice search HTTP %d for '%s'", resp.status_code, query)
            return jobs

        data = resp.json()
        for item in data.get("data", []):
            title = item.get("title", "")
            company = item.get("companyName", "")
            location_obj = item.get("jobLocation", {})
            location = location_obj.get("displayName", "") if isinstance(location_obj, dict) else str(location_obj)
            if item.get("isRemote") or item.get("workplaceTypes") == "Remote":
                location = f"Remote, {location}" if location else "Remote"
            desc = _strip_html(item.get("summary", ""))
            url = item.get("detailsPageUrl", "")
            if url and not url.startswith("http"):
                url = f"https://www.dice.com{url}"
            jobs.append({
                "title": title,
                "company": company,
                "location": location,
                "description": desc,
                "url": url,
                "method": "EXTERNAL",
            })
    except PortalBlocked:
        raise
    except Exception as e:
        logger.warning("Dice search error for '%s': %s", query, e)
    return jobs


def run(run_id: str = "", dry_run: bool = False,
        daily_portal_max: int = 20, daily_total_max: int = 30) -> dict:
    found = applied = duplicates = 0
    limiter = RateLimiter("dice")

    session = requests.Session()
    session.headers.update(HEADERS)

    seen = set()
    for query in SEARCH_QUERIES:
        try:
            jobs = _search(query, session, limiter)
            logger.info("  Dice [%s]: %d jobs", query, len(jobs))
            for job in jobs:
                title = job.get("title", "")
                desc = job.get("description", "")
                location = job.get("location", "")
                url = job.get("url", "")

                if not title:
                    continue

                result = score_job(title, desc, location)
                if result["dimensions"]["domain_score"]["score"] < DOMAIN_MIN:
                    continue

                canonical = normalize_url(url) if url else url
                job_hash = compute_job_hash(PORTAL, job.get("company", ""), title)
                if job_hash in seen:
                    duplicates += 1
                    continue
                seen.add(job_hash)

                job_id = store.upsert_job({
                    "portal": PORTAL,
                    "source_job_id": job_hash[:16],
                    "canonical_url": canonical,
                    "title": title,
                    "company": job.get("company", ""),
                    "location": location,
                    "description": desc,
                    "job_hash": job_hash,
                    "application_method": job.get("method", "EXTERNAL"),
                    "match_score": result["total"],
                    "match_reasons": result["match_reasons"],
                    "rejection_reasons": result["rejection_reasons"],
                    "eligibility_status": result["eligibility"],
                    "application_status": "NOT_STARTED",
                })

                if is_duplicate(store, job_id, job_hash):
                    duplicates += 1
                    continue

                found += 1
                logger.info("    [dice] %s @ %s → score %d (%s)",
                            title, job.get("company", ""), result["total"], result["decision"])

        except PortalBlocked:
            logger.warning("Dice: blocked, stopping.")
            break
        except Exception as e:
            logger.warning("Dice error for '%s': %s", query, e)

    logger.info("Dice done — found:%d applied:%d dups:%d", found, applied, duplicates)
    return {"found": found, "applied": applied, "dups": duplicates}
