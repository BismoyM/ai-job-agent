"""
We Work Remotely scraper — public RSS feeds, no login required.

Parses the WWR RSS feeds, scores each entry with the networking/security-first
scorer, and stores jobs whose domain_score >= 15. WWR is external-apply only,
so nothing is auto-submitted here; jobs are stored for review/manual apply.

Returns: {"found": int, "applied": int, "dups": int}
"""

import re
import html
import logging
import hashlib

import requests

try:  # feedparser is optional; fall back to ElementTree.
    import feedparser  # type: ignore
    _HAS_FEEDPARSER = True
except Exception:  # noqa: BLE001
    import xml.etree.ElementTree as ET
    _HAS_FEEDPARSER = False

from utils.scorer import score_job
from utils.dedup import (
    normalize_url, compute_job_hash, extract_source_job_id, is_duplicate,
)
from utils.rate_limiter import RateLimiter, PortalBlocked
import db.store as store

logger = logging.getLogger(__name__)

PORTAL = "weworkremotely"
DOMAIN_MIN = 15

FEEDS = [
    "https://weworkremotely.com/remote-jobs.rss",
    "https://weworkremotely.com/categories/remote-devops-sysadmin-jobs.rss",
    "https://weworkremotely.com/categories/remote-programming-jobs.rss",
]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/rss+xml, application/xml, text/xml, */*",
}

_TAG_RE = re.compile(r"<[^>]+>")


def _strip_html(text):
    if not text:
        return ""
    return html.unescape(_TAG_RE.sub(" ", text)).strip()


def _split_company_title(raw_title):
    """WWR titles look like 'Company: Position'. Returns (company, title)."""
    raw_title = (raw_title or "").strip()
    if ":" in raw_title:
        company, _, title = raw_title.partition(":")
        return company.strip(), title.strip()
    return "", raw_title


def _entry_id(url, title):
    m = re.search(r"/remote-jobs/([^/?#]+)", url or "")
    if m:
        return m.group(1)
    sid = extract_source_job_id(url or "", PORTAL)
    if sid:
        return sid
    return hashlib.sha1((url + "|" + title).encode("utf-8")).hexdigest()[:16]


def _parse_feed(text):
    """Return list of dicts {title, link, description}."""
    entries = []
    if _HAS_FEEDPARSER:
        parsed = feedparser.parse(text)
        for e in parsed.entries:
            entries.append({
                "title": e.get("title", ""),
                "link": e.get("link", ""),
                "description": e.get("summary", "") or e.get("description", ""),
            })
        return entries
    root = ET.fromstring(text)
    for item in root.iter("item"):
        def _get(tag):
            el = item.find(tag)
            return el.text if el is not None and el.text else ""
        entries.append({
            "title": _get("title"),
            "link": _get("link"),
            "description": _get("description"),
        })
    return entries


def _fetch(url, limiter):
    limiter.wait()
    resp = requests.get(url, headers=HEADERS, timeout=20)
    if limiter.check_status_code(resp.status_code):
        raise PortalBlocked(f"WWR HTTP {resp.status_code}")
    return resp.text


def run(dry_run=False):
    """Search We Work Remotely RSS, score, store, apply if eligible."""
    limiter = RateLimiter(PORTAL)
    found, applied, dups = 0, 0, 0
    store.update_portal_health(PORTAL, login_status="NA")

    for feed_url in FEEDS:
        try:
            text = _fetch(feed_url, limiter)
        except PortalBlocked as e:
            logger.warning("WWR blocked — stopping: %s", e)
            store.update_portal_health(PORTAL, login_status="BLOCKED", inc_error=1)
            break
        except Exception as e:  # noqa: BLE001
            logger.warning("WWR feed failed %s: %s", feed_url, e)
            continue

        try:
            entries = _parse_feed(text)
        except Exception as e:  # noqa: BLE001
            logger.warning("WWR parse failed %s: %s", feed_url, e)
            continue

        logger.info("  WWR: %d entries from %s", len(entries), feed_url)

        for e in entries:
            url = (e.get("link") or "").split("?")[0]
            if not url:
                continue
            company, title = _split_company_title(e.get("title", ""))
            description = _strip_html(e.get("description", ""))
            if not company:
                company = "We Work Remotely"

            source_id = _entry_id(url, title)
            canonical = normalize_url(url)
            job_hash = compute_job_hash(PORTAL, company, title)

            dup, reason, _ = is_duplicate(store, PORTAL, source_id, canonical, job_hash)
            if dup:
                dups += 1
                continue

            result = score_job(title, description, "remote")
            if result["domain_score"] < DOMAIN_MIN:
                continue
            if result["rejection_reasons"]:
                continue

            if dry_run:
                logger.info("DRY RUN: WWR would store %s @ %s (score %d, %s)",
                            title, company, result["total"], result["priority"])
                found += 1
                continue

            store.upsert_job({
                "portal": PORTAL,
                "source_job_id": source_id,
                "canonical_url": canonical,
                "company": company,
                "title": title,
                "location": "Remote",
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
    logger.info("WWR done — found:%d applied:%d dups:%d", found, applied, dups)
    return {"found": found, "applied": applied, "dups": dups}
