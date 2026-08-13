"""
Indeed scraper — SEARCH ONLY.

Indeed blocks automation (Cloudflare / bot walls) and its ToS prohibits
automated applications. Therefore this module NEVER attempts to apply.

Every Indeed job is stored with:
    application_method = SEARCH_ONLY
    application_status = MANUAL_REVIEW

so it is visible on the dashboard for manual, human review only.
"""

import logging
import requests
from bs4 import BeautifulSoup

from utils.scorer import score_job
from utils.dedup import (
    normalize_url, compute_job_hash, extract_source_job_id, is_duplicate,
)
from utils.rate_limiter import RateLimiter, PortalBlocked
import db.store as store

logger = logging.getLogger(__name__)

PORTAL = "indeed"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

JOB_TITLES = [
    "Network Test Engineer",
    "Network QA Engineer",
    "Network Security Test Engineer",
    "Security Validation Engineer",
    "Network Automation Engineer",
]
LOCATIONS = ["remote", "United States", "United Kingdom", "Canada", "Germany",
             "Singapore", "Australia"]


def _parse_cards(soup, location):
    cards = (
        soup.select("div.job_seen_beacon")
        or soup.select("div.jobsearch-SerpJobCard")
        or soup.select("div[data-testid='slider_item']")
    )
    out = []
    for card in cards:
        title_el = (
            card.select_one("h2.jobTitle a")
            or card.select_one("[data-testid='job-title'] a")
            or card.select_one("h2 a")
        )
        if not title_el:
            continue
        href = title_el.get("href", "")
        job_url = f"https://in.indeed.com{href}" if href.startswith("/") else href
        job_title = title_el.get_text(strip=True)
        company_el = card.select_one("span.companyName") or card.select_one("[data-testid='company-name']")
        loc_el = card.select_one("div.companyLocation") or card.select_one("[data-testid='text-location']")
        desc_el = card.select_one("div.job-snippet") or card.select_one("[data-testid='job-insight-text']")
        out.append({
            "title": job_title,
            "url": job_url,
            "company": company_el.get_text(strip=True) if company_el else "",
            "location": loc_el.get_text(strip=True) if loc_el else location,
            "description": desc_el.get_text(strip=True) if desc_el else "",
        })
    return out


def search_jobs(title, location, limiter):
    query = title.replace(" ", "+")
    loc = location.replace(" ", "+")
    url = f"https://in.indeed.com/jobs?q={query}&l={loc}&sort=date&fromage=7"
    try:
        limiter.wait()
        resp = requests.get(url, headers=HEADERS, timeout=15)
        if limiter.check_status_code(resp.status_code):
            raise PortalBlocked(f"Indeed HTTP {resp.status_code}")
        if limiter.check_response_text(resp.text[:5000]):
            raise PortalBlocked("Indeed bot wall")
        soup = BeautifulSoup(resp.text, "html.parser")
        return _parse_cards(soup, location)
    except PortalBlocked:
        raise
    except Exception as e:  # noqa: BLE001
        logger.warning("Indeed fetch failed '%s' @ '%s': %s", title, location, e)
        return []


def run(min_score=40, max_store=50, run_id=None):
    """Search Indeed and store jobs for MANUAL review only. Never applies."""
    limiter = RateLimiter(PORTAL)
    found = 0
    duplicates = 0
    store.update_portal_health(PORTAL, login_status="NA")

    try:
        for title in JOB_TITLES:
            for location in LOCATIONS:
                try:
                    jobs = search_jobs(title, location, limiter)
                except PortalBlocked as e:
                    logger.warning("Indeed blocked — stopping Indeed: %s", e)
                    store.update_portal_health(PORTAL, login_status="BLOCKED", inc_error=1)
                    return found, 0
                logger.info("  Indeed found %d for '%s' @ '%s'", len(jobs), title, location)

                for raw in jobs:
                    canonical = normalize_url(raw["url"])
                    source_id = extract_source_job_id(raw["url"], PORTAL)
                    job_hash = compute_job_hash(PORTAL, raw["company"], raw["title"])

                    dup, reason, _ = is_duplicate(
                        store, PORTAL, source_id, canonical, job_hash
                    )
                    if dup:
                        duplicates += 1
                        continue

                    result = score_job(raw["title"], raw["description"], raw["location"])
                    if result["total"] < min_score and result["eligibility"] != "REVIEW":
                        continue

                    store.upsert_job({
                        "portal": PORTAL,
                        "source_job_id": source_id,
                        "canonical_url": canonical,
                        "company": raw["company"],
                        "title": raw["title"],
                        "location": raw["location"],
                        "remote_type": "REMOTE" if "remote" in raw["location"].lower() else "UNKNOWN",
                        "description": raw["description"][:5000],
                        "skills": result["skills"],
                        "job_hash": job_hash,
                        # Indeed blocks automation; manual apply required.
                        "application_method": "SEARCH_ONLY",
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
                    if found >= max_store:
                        logger.info("Indeed max_store reached")
                        store.update_portal_health(PORTAL, login_status="OK")
                        return found, 0
    finally:
        store.update_portal_health(PORTAL, login_status="OK")

    logger.info("Indeed done — stored %d (manual review), duplicates skipped %d",
                found, duplicates)
    return found, 0
