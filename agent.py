"""
Main agent orchestrator (hardened).

Usage:
    python3 agent.py                 # run once
    python3 agent.py --dry-run       # search+score+dedup, NEVER apply/write applications
    python3 agent.py --audit         # print system audit and exit
    python3 agent.py --schedule      # run continuously every N hours
    python3 agent.py --stats         # print stats and exit
    python3 agent.py --headless      # run browsers headlessly

Safety:
    * Run-lock via the `runs` table; refuses to start if a RUNNING run began
      within the last 2 hours (prevents double cron / schedule overlap).
    * atexit handler marks a still-RUNNING run FAILED on crash.
    * Never prints credentials.
"""

import os
import sys
import time
import json
import atexit
import logging
import argparse
import subprocess
from pathlib import Path
from datetime import datetime, timezone

from dotenv import load_dotenv

ROOT = Path(__file__).parent
load_dotenv(ROOT / "config" / ".env")

import db.store as store
import scrapers.linkedin_scraper as linkedin
import scrapers.naukri_scraper as naukri
import scrapers.indeed_scraper as indeed
import scrapers.weworkremotely_scraper as weworkremotely
import scrapers.remoteok_scraper as remoteok
import scrapers.himalayas_scraper as himalayas
import scrapers.company_careers_scraper as company_careers
import scrapers.dice_scraper as dice
import scrapers.wellfound_scraper as wellfound
import scrapers.jobicy_scraper as jobicy

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
log_dir = ROOT / "logs"
log_dir.mkdir(exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    handlers=[logging.StreamHandler(sys.stdout),
              logging.FileHandler(log_dir / "agent.log")],
)
logger = logging.getLogger("agent")

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
def _load_profile():
    try:
        with open(ROOT / "config" / "profile.json") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}

PROFILE = _load_profile()

CV_PATH = os.getenv("CV_PATH", str(Path.home() / "Downloads" / "Bismoy_MaharanaSDET.pdf"))
INTERVAL_HOURS = float(os.getenv("INTERVAL_HOURS", "6"))
# Auto-apply only at high confidence.
MIN_APPLY_SCORE = float(os.getenv("MIN_APPLY_SCORE", "55"))
# Store threshold (keep review-queue + low-score visibility).
MIN_STORE_SCORE = float(os.getenv("MIN_STORE_SCORE", "40"))
MAX_PER_DAY = int(PROFILE.get("schedule", {}).get("max_applications_per_day", 30))

LINKEDIN_EMAIL = os.getenv("LINKEDIN_EMAIL", "")
LINKEDIN_PASSWORD = os.getenv("LINKEDIN_PASSWORD", "")
NAUKRI_EMAIL = os.getenv("NAUKRI_EMAIL", "")
NAUKRI_PASSWORD = os.getenv("NAUKRI_PASSWORD", "")

LINKEDIN_MAX = int(PROFILE.get("portals", {}).get("linkedin", {}).get("max_apply_per_run", 20))
NAUKRI_MAX = int(PROFILE.get("portals", {}).get("naukri", {}).get("max_apply_per_run", 10))

_ACTIVE_RUN_ID = None


def _atexit_mark_failed():
    global _ACTIVE_RUN_ID
    if _ACTIVE_RUN_ID:
        last = store.get_last_run()
        if last and last["run_id"] == _ACTIVE_RUN_ID and last["status"] == "RUNNING":
            store.finish_run(_ACTIVE_RUN_ID, "FAILED")
            logger.warning("atexit: marked run %s FAILED", _ACTIVE_RUN_ID)


atexit.register(_atexit_mark_failed)


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------
def run_once(headless: bool = False, dry_run: bool = False) -> bool:
    """Execute a single run. Returns True on success, False if lock refused."""
    global _ACTIVE_RUN_ID
    store.init_db()
    store.mark_stale_runs_failed(older_than_hours=2.0)

    active = store.active_run_exists(within_hours=2.0)
    if active:
        logger.error(
            "🔒 Another run is active (run_id=%s started %s). Aborting to avoid "
            "double-apply. If this is stale, wait or clear it.",
            active["run_id"], active["started_at"],
        )
        return False

    run_id = store.new_uuid()
    store.create_run(run_id, lock_acquired=True)
    _ACTIVE_RUN_ID = run_id

    mode = "DRY-RUN" if dry_run else "LIVE"
    logger.info("=" * 60)
    logger.info("🤖 Job Agent — run %s (%s)", run_id, mode)
    logger.info("=" * 60)

    counters = dict(
        linkedin_found=0, linkedin_applied=0, linkedin_errors=0,
        naukri_found=0, naukri_applied=0, naukri_errors=0,
        indeed_found=0, total_rejected=0, total_duplicates_prevented=0,
    )
    portal_errors = 0

    # --- Remote-first boards (public APIs/RSS, no login) ---
    # (label, callable, crawl-budget ratio for logging)
    remote_boards = [
        ("We Work Remotely (Remote-first)", weworkremotely.run, 0.35),
        ("Remote OK (Remote-first)", remoteok.run, 0.10),
        ("Himalayas (Remote-first)", himalayas.run, 0.10),
        ("Dice (Remote-first)", dice.run, 0.15),
        ("Wellfound (Remote-first)", wellfound.run, 0.10),
        ("Jobicy (International Remote)", jobicy.run, 0.20),
        ("Company Careers (Direct)", company_careers.run, 0.10),
    ]
    for label, fn, ratio in remote_boards:
        logger.info("▶ %s [budget ~%d%%]...", label, int(ratio * 100))
        try:
            res = fn(dry_run=dry_run)
            logger.info("  %s: found=%d applied=%d dups=%d",
                        label, res.get("found", 0), res.get("applied", 0),
                        res.get("dups", 0))
            counters["total_duplicates_prevented"] += res.get("dups", 0)
        except Exception as e:  # noqa: BLE001
            logger.error("%s failed: %s", label, e)
            portal_errors += 1

    # --- Indeed (search only) ---
    logger.info("▶ Indeed (SEARCH ONLY) [budget ~5%%]...")
    try:
        i_found, _ = indeed.run(min_score=MIN_STORE_SCORE, run_id=run_id)
        counters["indeed_found"] = i_found
    except Exception as e:  # noqa: BLE001
        logger.error("Indeed failed: %s", e)
        portal_errors += 1

    # --- LinkedIn ---
    if LINKEDIN_EMAIL and LINKEDIN_PASSWORD:
        logger.info("▶ LinkedIn (Easy Apply) [budget ~10%%]...")
        for _li_attempt in range(2):
            try:
                f, a, e = linkedin.run(
                    email=LINKEDIN_EMAIL, password=LINKEDIN_PASSWORD,
                    cv_path=CV_PATH, max_apply=LINKEDIN_MAX, min_score=MIN_APPLY_SCORE,
                    headless=headless, run_id=run_id, dry_run=dry_run,
                    daily_portal_max=LINKEDIN_MAX, daily_total_max=MAX_PER_DAY,
                )
                counters.update(linkedin_found=f, linkedin_applied=a, linkedin_errors=e)
                portal_errors += e
                if e > 0 and a == 0 and _li_attempt == 0:
                    logger.info("LinkedIn: errors=%d applied=0 — retrying in 30s...", e)
                    time.sleep(30)
                    continue
                break
            except Exception as e:  # noqa: BLE001
                logger.error("LinkedIn failed (attempt %d/2): %s", _li_attempt + 1, e)
                if _li_attempt == 0:
                    logger.info("LinkedIn: retrying in 30s...")
                    time.sleep(30)
                else:
                    portal_errors += 1
    else:
        logger.warning("LinkedIn credentials not set — skipping.")

    # --- Naukri ---
    if NAUKRI_EMAIL and NAUKRI_PASSWORD:
        logger.info("▶ Naukri (1-click Apply) [budget ~5%%]...")
        try:
            f, a, e = naukri.run(
                email=NAUKRI_EMAIL, password=NAUKRI_PASSWORD,
                cv_path=CV_PATH, max_apply=NAUKRI_MAX, min_score=MIN_APPLY_SCORE,
                headless=headless, run_id=run_id, dry_run=dry_run,
                daily_portal_max=NAUKRI_MAX, daily_total_max=MAX_PER_DAY,
            )
            counters.update(naukri_found=f, naukri_applied=a, naukri_errors=e)
            portal_errors += e
        except Exception as e:  # noqa: BLE001
            logger.error("Naukri failed: %s", e)
            portal_errors += 1
    else:
        logger.warning("Naukri credentials not set — skipping.")

    status = "PARTIAL" if portal_errors else "COMPLETED"
    store.finish_run(run_id, status, **counters)
    _ACTIVE_RUN_ID = None

    _print_run_summary(dry_run)
    return True


def _print_run_summary(dry_run: bool):
    conn = store.get_conn()
    try:
        today = store.today_str()
        total = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        eligible = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE eligibility_status='ELIGIBLE'"
        ).fetchone()[0]
        review = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE eligibility_status='REVIEW'"
        ).fetchone()[0]
        low = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE eligibility_status='LOW_SCORE'"
        ).fetchone()[0]
        hard = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE eligibility_status='HARD_REJECT'"
        ).fetchone()[0]
        submitted = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE application_status='SUBMITTED'"
        ).fetchone()[0]
        unknown = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE application_status='UNKNOWN'"
        ).fetchone()[0]
        indeed_manual = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE application_method='SEARCH_ONLY'"
        ).fetchone()[0]
        auto_candidates = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE eligibility_status='ELIGIBLE' "
            "AND application_method IN ('EASY_APPLY','ONE_CLICK')"
        ).fetchone()[0]
        priority_rows = conn.execute(
            "SELECT title, description, location FROM jobs"
        ).fetchall()
    finally:
        conn.close()

    prio = _priority_breakdown(priority_rows)

    print("\n" + "=" * 60)
    print(f"  {'DRY RUN — ' if dry_run else ''}RUN SUMMARY")
    print("=" * 60)
    print(f"  Jobs found (total in DB)   : {total}")
    print(f"  Eligible (score>=78)       : {eligible}")
    print(f"  Review queue (65-77)       : {review}")
    print(f"  Low score (55-64)          : {low}")
    print(f"  Hard rejected              : {hard}")
    print(f"  Auto-apply candidates      : {auto_candidates}")
    print(f"  Applied (SUBMITTED)        : {submitted}")
    print(f"  Unknown (needs review)     : {unknown}")
    print(f"  Indeed (manual review)     : {indeed_manual}")
    print("-" * 60)
    print("  PRIORITY BREAKDOWN")
    print(f"  P0 Dream Matches (Outside India Remote Network/Security): {prio['P0']}")
    print(f"  P1 Excellent (Network/Security strong match)           : {prio['P1']}")
    print(f"  P2 Good (Network/Security with manual/automation)      : {prio['P2']}")
    print(f"  P3 Fallback (SDET/QA with network overlap)             : {prio['P3']}")
    print(f"  P4 Low Priority (generic QA)                           : {prio['P4']}")
    print(f"  Rejected                                               : {prio['REJECT']}")
    print("=" * 60 + "\n")


def _priority_breakdown(rows):
    """Recompute priority labels for stored jobs from title/description/location."""
    from utils.scorer import score_job
    buckets = {"P0": 0, "P1": 0, "P2": 0, "P3": 0, "P4": 0, "REJECT": 0}
    for r in rows:
        try:
            res = score_job(r["title"] or "", r["description"] or "",
                            r["location"] or "")
        except Exception:  # noqa: BLE001
            buckets["REJECT"] += 1
            continue
        buckets[res.get("priority", "REJECT")] = buckets.get(
            res.get("priority", "REJECT"), 0) + 1
    return buckets


def print_stats():
    stats = store.get_stats()
    print("\n" + "=" * 40)
    print("📊 STATS")
    print(f"   Total jobs found  : {stats['total_jobs_found']}")
    print(f"   Total SUBMITTED   : {stats['total_applied']}")
    for portal, cnt in stats["by_portal"].items():
        print(f"   └─ {portal:<12}: {cnt}")
    print("=" * 40 + "\n")


def schedule_loop(headless: bool):
    logger.info("⏰ Scheduler — every %sh", INTERVAL_HOURS)
    while True:
        run_once(headless=headless)
        logger.info("💤 Sleeping %sh...", INTERVAL_HOURS)
        time.sleep(INTERVAL_HOURS * 3600)


# ---------------------------------------------------------------------------
# Audit mode
# ---------------------------------------------------------------------------
def _cron_entries():
    try:
        out = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=10)
        lines = [l for l in out.stdout.splitlines() if "job_agent" in l or "run_agent" in l]
        return lines
    except Exception:  # noqa: BLE001
        return []


def audit():
    store.init_db()
    print("\n" + "=" * 60)
    print("  JOB AGENT — SYSTEM AUDIT")
    print("=" * 60)

    print("\n[Scheduler]")
    crons = _cron_entries()
    if crons:
        for c in crons:
            print(f"  cron: {c}")
    else:
        print("  no job_agent cron entries found")

    print("\n[Database]")
    counts = store.table_counts()
    for t, n in counts.items():
        print(f"  {t:<14}: {n} rows")

    print("\n[Last run]")
    last = store.get_last_run()
    if last:
        print(f"  run_id     : {last['run_id']}")
        print(f"  started_at : {last['started_at']}")
        print(f"  ended_at   : {last['ended_at']}")
        print(f"  status     : {last['status']}")
        print(f"  linkedin   : found={last['linkedin_found']} applied={last['linkedin_applied']} errors={last['linkedin_errors']}")
        print(f"  naukri     : found={last['naukri_found']} applied={last['naukri_applied']} errors={last['naukri_errors']}")
        print(f"  indeed     : found={last['indeed_found']}")
        print(f"  duplicates prevented: {last['total_duplicates_prevented']}")
    else:
        print("  no runs recorded yet")

    print("\n[Portals]")
    li = bool(LINKEDIN_EMAIL and LINKEDIN_PASSWORD)
    nk = bool(NAUKRI_EMAIL and NAUKRI_PASSWORD)
    health = {h["portal"]: h for h in store.get_portal_health()}
    def _last_ok(p):
        h = health.get(p)
        return f"{h['login_status']} @ {h['last_checked']}" if h else "never"
    print(f"  LinkedIn : login configured={'yes' if li else 'no'} | health={_last_ok('linkedin')}")
    print(f"  Naukri   : login configured={'yes' if nk else 'no'} | health={_last_ok('naukri')}")
    print(f"  Indeed   : SEARCH-ONLY (automation prohibited) | health={_last_ok('indeed')}")
    print("  --- Remote-first boards (no login) ---")
    print(f"  We Work Remotely : RSS (external apply) | health={_last_ok('weworkremotely')}")
    print(f"  Remote OK        : JSON API (external apply) | health={_last_ok('remoteok')}")
    print(f"  Himalayas        : JSON API (external apply) | health={_last_ok('himalayas')}")
    print(f"  Company Careers  : direct ATS (best effort) | health={_last_ok('company_careers')}")

    print("\n[Daily limits]")
    dc = store.get_daily_counts()
    print(f"  date={dc['date']} linkedin={dc['linkedin_applied']} naukri={dc['naukri_applied']} "
          f"total={dc['total_applied']} / max={MAX_PER_DAY}")

    print("\n[Duplicate protection]")
    print(f"  jobs in DB         : {counts.get('jobs')}")
    print(f"  applications in DB : {counts.get('applications')}")

    print("\n[Errors last 24h]")
    errs = store.recent_errors(24)
    print(f"  count: {len(errs)}")
    for e in errs[:5]:
        print(f"   - {e['portal']} job={e['job_id']} {e['status']}: {str(e['error'])[:60]}")

    print("\n[CV]")
    print(f"  path   : {CV_PATH}")
    print(f"  exists : {'yes' if os.path.exists(CV_PATH) else 'no'}")
    print("=" * 60 + "\n")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(description="AI Job Application Agent")
    parser.add_argument("--schedule", action="store_true", help="Run on schedule")
    parser.add_argument("--stats", action="store_true", help="Print stats and exit")
    parser.add_argument("--audit", action="store_true", help="Print system audit and exit")
    parser.add_argument("--dry-run", action="store_true",
                        help="Search+score+dedup only; never apply or write applications")
    parser.add_argument("--headless", action="store_true", help="Headless browsers")
    args = parser.parse_args()

    store.init_db()

    if args.audit:
        audit()
    elif args.stats:
        print_stats()
    elif args.schedule:
        schedule_loop(headless=args.headless)
    else:
        run_once(headless=args.headless, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
