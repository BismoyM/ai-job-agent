"""
Company careers scraper — direct ATS/career pages (best effort).

Many ATS systems block automated scraping. Each company is wrapped in
try/except: on 403/429/blocked/parse-failure we log and continue. For each
page we heuristically extract candidate job titles/links, score them, and
store those with domain_score >= 15. External-apply only; nothing is submitted.

Returns: {"found": int, "applied": int, "dups": int}
"""

import re
import logging
import hashlib
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from utils.scorer import score_job
from utils.dedup import normalize_url, compute_job_hash, is_duplicate
from utils.rate_limiter import RateLimiter, PortalBlocked
import db.store as store

logger = logging.getLogger(__name__)

PORTAL_GROUP = "company_careers"
DOMAIN_MIN = 15

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

TARGET_COMPANIES = [
    {"name": "Palo Alto Networks", "url": "https://jobs.paloaltonetworks.com/en/jobs/?search=network+test&country=&location=remote", "portal": "paloalto"},
    {"name": "Cisco", "url": "https://jobs.cisco.com/jobs/SearchJobs/network%20test%20engineer?3_30_3=JOBFLAGS_30&21_80_3=LI_13", "portal": "cisco"},
    {"name": "Juniper Networks", "url": "https://jobs.juniper.net/careers/SearchJobs/network+qa", "portal": "juniper"},
    {"name": "Arista Networks", "url": "https://www.arista.com/en/careers/job-openings", "portal": "arista"},
    {"name": "Fortinet", "url": "https://jobs.fortinet.com/search/?q=network+test&locationsearch=remote", "portal": "fortinet"},
    {"name": "CrowdStrike", "url": "https://crowdstrike.wd5.myworkdayjobs.com/en-US/crowdstrikecareers/jobs?q=network+test", "portal": "crowdstrike"},
    {"name": "Cloudflare", "url": "https://www.cloudflare.com/careers/jobs/?search=network+test", "portal": "cloudflare"},
    {"name": "Zscaler", "url": "https://jobs.zscaler.com/en/jobs/?search=test+engineer+network", "portal": "zscaler"},
    {"name": "ExtraHop", "url": "https://www.extrahop.com/company/careers/", "portal": "extrahop"},
    {"name": "Vectra AI", "url": "https://www.vectra.ai/about/careers", "portal": "vectra"},
    {"name": "VMware (Broadcom)", "url": "https://careers.broadcom.com/jobs?keywords=network+test+engineer&locations=&remote=true", "portal": "broadcom"},
    {"name": "Keysight", "url": "https://jobs.keysight.com/search/?q=network+test+engineer", "portal": "keysight"},
    {"name": "Spirent", "url": "https://www.spirent.com/careers", "portal": "spirent"},
    {"name": "IXIA / Keysight", "url": "https://jobs.keysight.com/search/?q=qa+automation+network", "portal": "keysight2"},
    {"name": "Netscout", "url": "https://www.netscout.com/about/careers", "portal": "netscout"},
]

# Words that suggest an <a> is an actual job posting.
JOB_HINT_TERMS = ["engineer", "test", "qa", "sdet", "security", "network",
                  "automation", "validation", "developer", "analyst", "sre",
                  "devops", "quality"]


def _looks_like_job_link(text, href):
    if not text or len(text) < 4 or len(text) > 120:
        return False
    low = text.lower()
    if not any(t in low for t in JOB_HINT_TERMS):
        return False
    h = (href or "").lower()
    return any(s in h for s in ["job", "career", "position", "opening", "req", "posting"])


def _extract_jobs(soup, base_url):
    out = []
    seen = set()
    for a in soup.find_all("a", href=True):
        text = a.get_text(" ", strip=True)
        href = a["href"]
        if not _looks_like_job_link(text, href):
            continue
        full = urljoin(base_url, href)
        key = (text, full)
        if key in seen:
            continue
        seen.add(key)
        out.append({"title": text, "url": full})
    return out


def _source_id(url):
    return hashlib.sha1((url or "").encode("utf-8")).hexdigest()[:16]


def _scrape_company(company, limiter):
    """Return (found, dups) for one company. Best effort, never raises."""
    name = company["name"]
    portal = company["portal"]
    url = company["url"]
    found, dups = 0, 0

    try:
        limiter.wait()
    except PortalBlocked:
        logger.warning("company_careers rate cap reached — skipping remaining")
        raise

    try:
        resp = requests.get(url, headers=HEADERS, timeout=20)
    except Exception as e:  # noqa: BLE001
        logger.warning("careers[%s] fetch failed: %s", portal, e)
        store.update_portal_health(portal, login_status="ERROR", inc_error=1)
        return found, dups

    if resp.status_code in (403, 429):
        logger.warning("careers[%s] blocked HTTP %d — skipping", portal, resp.status_code)
        store.update_portal_health(portal, login_status="BLOCKED", inc_error=1)
        return found, dups
    if resp.status_code >= 400:
        logger.warning("careers[%s] HTTP %d — skipping", portal, resp.status_code)
        store.update_portal_health(portal, login_status="ERROR", inc_error=1)
        return found, dups

    try:
        soup = BeautifulSoup(resp.text, "html.parser")
        jobs = _extract_jobs(soup, url)
    except Exception as e:  # noqa: BLE001
        logger.warning("careers[%s] parse failed: %s", portal, e)
        return found, dups

    logger.info("  careers[%s] %s: %d candidate links", portal, name, len(jobs))

    for raw in jobs:
        title = raw["title"]
        job_url = raw["url"].split("?")[0]
        source_id = _source_id(job_url)
        canonical = normalize_url(job_url)
        job_hash = compute_job_hash(portal, name, title)

        dup, reason, _ = is_duplicate(store, portal, source_id, canonical, job_hash)
        if dup:
            dups += 1
            continue

        # Title-only signal (no detail fetch to avoid hammering ATS pages).
        result = score_job(title, title + " network security testing remote", "remote")
        if result["domain_score"] < DOMAIN_MIN:
            continue
        if result["rejection_reasons"]:
            continue

        store.upsert_job({
            "portal": portal,
            "source_job_id": source_id,
            "canonical_url": canonical,
            "company": name,
            "title": title,
            "location": "Remote",
            "remote_type": "REMOTE",
            "description": title,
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

    store.update_portal_health(portal, login_status="OK")
    return found, dups


def run(dry_run=False):
    """Scrape target company careers pages, score, store. Best effort."""
    limiter = RateLimiter(PORTAL_GROUP)
    found, applied, dups = 0, 0, 0
    store.update_portal_health(PORTAL_GROUP, login_status="NA")

    for company in TARGET_COMPANIES:
        try:
            if dry_run:
                logger.info("DRY RUN: would scrape careers %s", company["name"])
                continue
            f, d = _scrape_company(company, limiter)
            found += f
            dups += d
        except PortalBlocked:
            break
        except Exception as e:  # noqa: BLE001
            logger.warning("careers[%s] unexpected error: %s", company.get("portal"), e)
            continue

    store.update_portal_health(PORTAL_GROUP, login_status="OK")
    logger.info("company_careers done — found:%d applied:%d dups:%d", found, applied, dups)
    return {"found": found, "applied": applied, "dups": dups}
