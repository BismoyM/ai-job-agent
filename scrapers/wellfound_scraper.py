"""
Wellfound (AngelList Talent) scraper — uses public GraphQL API.
Searches for networking/security/test roles. External-apply only.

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

PORTAL = "wellfound"
BASE_URL = "https://wellfound.com"
GRAPHQL_URL = "https://wellfound.com/graphql"
DOMAIN_MIN = 10

SEARCH_QUERIES = [
    "network test engineer",
    "network qa",
    "security test engineer",
    "network automation",
    "network validation",
    "sdet network",
]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
    "Content-Type": "application/json",
    "Referer": "https://wellfound.com/jobs",
}

_TAG_RE = re.compile(r"<[^>]+>")


def _strip_html(text):
    if not text:
        return ""
    return html.unescape(_TAG_RE.sub(" ", text)).strip()


def _search_jobs(query: str, session: requests.Session, limiter: RateLimiter) -> list:
    """Search Wellfound jobs API via their public search endpoint."""
    jobs = []
    try:
        limiter.wait()
        # Use public search endpoint (no auth required for listing)
        resp = session.get(
            f"{BASE_URL}/role/{query.replace(' ', '-')}",
            headers={**HEADERS, "Accept": "application/json"},
            timeout=15,
        )
        if resp.status_code == 404:
            return jobs
        if resp.status_code != 200:
            logger.warning("Wellfound search HTTP %d for '%s'", resp.status_code, query)
            return jobs

        # Try to parse JSON job listings from the page
        # Wellfound embeds job data in <script id="__NEXT_DATA__">
        text = resp.text
        match = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', text, re.DOTALL)
        if not match:
            logger.debug("Wellfound: no __NEXT_DATA__ for '%s'", query)
            return jobs

        import json
        data = json.loads(match.group(1))
        # Navigate to job listings — structure varies
        page_props = data.get("props", {}).get("pageProps", {})
        job_list = (
            page_props.get("jobs")
            or page_props.get("jobListings")
            or page_props.get("data", {}).get("jobs", {}).get("startups", [])
        )
        if not job_list:
            logger.debug("Wellfound: no jobs in page data for '%s'", query)
            return jobs

        for item in job_list[:20]:
            try:
                # Handle nested startup structure
                if "jobListings" in item:
                    for jl in item.get("jobListings", []):
                        jobs.append(_parse_job(jl, item))
                else:
                    jobs.append(_parse_job(item, {}))
            except Exception:
                continue

    except PortalBlocked:
        raise
    except Exception as e:
        logger.warning("Wellfound search error for '%s': %s", query, e)

    return jobs


def _parse_job(job: dict, company: dict) -> dict:
    comp = company or job.get("startup") or {}
    title = job.get("title") or job.get("jobTitle") or ""
    comp_name = comp.get("name") or job.get("companyName") or ""
    location = job.get("locationNames") or job.get("remote") or ""
    if isinstance(location, list):
        location = ", ".join(location)
    if job.get("remote") is True:
        location = f"Remote, {location}" if location else "Remote"
    desc = _strip_html(job.get("description") or job.get("jobDescription") or "")
    url = job.get("url") or job.get("applyUrl") or ""
    if url and not url.startswith("http"):
        url = f"{BASE_URL}{url}"
    return {
        "title": title,
        "company": comp_name,
        "location": str(location),
        "description": desc,
        "url": url,
        "method": "EXTERNAL",
    }


def run(run_id: str = "", dry_run: bool = False,
        daily_portal_max: int = 20, daily_total_max: int = 30) -> dict:
    found = applied = duplicates = 0
    limiter = RateLimiter("wellfound")

    session = requests.Session()
    session.headers.update(HEADERS)

    seen = set()
    for query in SEARCH_QUERIES:
        try:
            jobs = _search_jobs(query, session, limiter)
            logger.info("  Wellfound [%s]: %d jobs", query, len(jobs))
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
                logger.info("    [%s] %s @ %s → score %d (%s)",
                            PORTAL, title, job.get("company", ""), result["total"], result["decision"])

        except PortalBlocked:
            logger.warning("Wellfound: blocked/rate-limited, stopping.")
            break
        except Exception as e:
            logger.warning("Wellfound error for '%s': %s", query, e)

    logger.info("Wellfound done — found:%d applied:%d dups:%d", found, applied, duplicates)
    return {"found": found, "applied": applied, "dups": duplicates}
