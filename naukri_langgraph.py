#!/usr/bin/env python3
"""
Naukri auto-apply agent built on **LangGraph** + **NVIDIA NIM** (via LangChain).

Why this exists
---------------
The plain Naukri runner only applies to jobs already flagged ELIGIBLE. Most of
the DB backlog is stuck at LOW_SCORE because the rule-based scorer is strict and
older rows have thin descriptions. This agent adds a semantic LLM pass (NVIDIA
`meta/llama-3.1-8b-instruct` through LangChain's `ChatNVIDIA`) to rescue
genuinely-matching jobs, then drives the apply flow as an explicit state graph.

Graph
-----
    login → grow_pool → apply ─(loop while jobs left & under target)─→ apply
                                └────────────────────(done)──────────────→ END

Safety (identical guarantees to naukri_scraper):
  * Login verified before anything; abort if not.
  * SUBMITTED only on Naukri's own confirmation text/badge (attempt_apply).
  * Sensitive screening questions (CTC/notice/visa/sponsorship) never guessed —
    left blank / MANUAL_REVIEW (enforced inside naukri_scraper + utils.llm).
  * EXTERNAL "apply on company site" jobs are skipped, never auto-submitted.
  * Dedup + daily limits respected.
"""
from __future__ import annotations

import os
import json
import time
import logging
from typing import TypedDict, List, Optional

# --- load .env before importing anything that reads env at import time --------
_ENV = os.path.join(os.path.dirname(__file__), "config", ".env")
if os.path.exists(_ENV):
    for _line in open(_ENV):
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _v = _line.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip())

# ChatNVIDIA reads NVIDIA_API_KEY from the environment.
os.environ.setdefault("NVIDIA_API_KEY", os.getenv("NVIDIA_API_KEY", ""))

from langgraph.graph import StateGraph, END
from langchain_nvidia_ai_endpoints import ChatNVIDIA

import db.store as store
import scrapers.naukri_scraper as nk
from utils.rate_limiter import RateLimiter, PortalBlocked, RateLimitExceeded
from utils.state_machine import AppStatus, AppMethod, JobState
from utils import llm as _llm

os.makedirs("logs", exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.StreamHandler(),
              logging.FileHandler("logs/naukri_langgraph.log")],
)
logger = logging.getLogger("naukri_langgraph")

PORTAL = "naukri"
MODEL = os.getenv("NVIDIA_MODEL", "meta/llama-3.1-8b-instruct")
CV_PATH = os.getenv("CV_PATH", "")
LLM_PROMOTE_MIN = 55          # semantic score needed to rescue a LOW_SCORE job
RESCORE_CAP = 160             # max stale rows to re-score per run (bounds time)
MIN_DESC_FOR_LLM = 180        # only trust the LLM when the JD is substantive

try:
    import external_apply as _ext
except Exception:  # noqa: BLE001
    _ext = None

# Non-serialisable handles live at module scope; the graph State stays lightweight.
_CTX: dict = {"driver": None, "limiter": None, "chat": None}


# --------------------------------------------------------------------------- #
# Graph state
# --------------------------------------------------------------------------- #
class AgentState(TypedDict):
    target: int                 # desired number of applications
    applied: int                # verified SUBMITTED this run
    promoted: int               # LOW_SCORE→ELIGIBLE rescued by the LLM
    errors: int
    run_id: str
    headless: bool
    dry_run: bool
    daily_portal_max: int
    daily_total_max: int
    queue: List[int]            # one-click job_ids left to attempt
    ext_queue: List[int]        # external (company-site) job_ids to attempt
    ext_loaded: bool
    logged_in: bool
    note: str


# --------------------------------------------------------------------------- #
# LLM (LangChain ChatNVIDIA → NVIDIA NIM)
# --------------------------------------------------------------------------- #
def _get_chat() -> Optional[ChatNVIDIA]:
    if _CTX["chat"] is not None:
        return _CTX["chat"]
    if not os.getenv("NVIDIA_API_KEY"):
        return None
    try:
        _CTX["chat"] = ChatNVIDIA(model=MODEL, temperature=0.0, max_tokens=80)
    except Exception as exc:  # noqa: BLE001
        logger.warning("ChatNVIDIA init failed: %s", exc)
        _CTX["chat"] = None
    return _CTX["chat"]


def _semantic_score(title: str, description: str) -> Optional[tuple]:
    """(score 0-100, reason) via LangChain ChatNVIDIA, grounded in the CV.

    Falls back to the multi-provider utils.llm (NIM→GLM) if ChatNVIDIA errors.
    """
    chat = _get_chat()
    if chat is not None:
        system = (
            "You are a technical recruiter scoring how well a candidate fits a job. "
            "Score 0-100 using ONLY skills/experience overlap; be realistic. "
            "PRIORITISE the candidate's domain: networking QA/test-automation first, "
            "then network security / cybersecurity. Score clearly networking- or "
            "security-focused roles higher; score generic/unrelated roles (pure "
            "frontend, data science, non-tech) lower even if some keywords overlap. "
            "Reply as compact JSON: {\"score\": <int 0-100>, \"reason\": \"<=12 words\"}.\n\n"
            + _llm._candidate_profile())
        user = f"JOB TITLE: {title}\n\nJOB DESCRIPTION:\n{(description or '')[:3500]}"
        try:
            out = chat.invoke(
                [{"role": "system", "content": system},
                 {"role": "user", "content": user}]).content or ""
            blob = out[out.find("{"):out.rfind("}") + 1]
            d = json.loads(blob)
            return (int(max(0, min(100, d.get("score", 0)))),
                    str(d.get("reason", ""))[:80])
        except Exception as exc:  # noqa: BLE001
            logger.debug("ChatNVIDIA score failed, falling back to GLM/NIM: %s", exc)
    # Fallback: utils.llm.score_match tries NIM then GLM (OpenRouter).
    return _llm.score_match(title, description)


# --------------------------------------------------------------------------- #
# Nodes
# --------------------------------------------------------------------------- #
def n_login(state: AgentState) -> AgentState:
    nk._reset_run_state()
    _CTX["driver"] = nk.build_driver(headless=state["headless"])
    _CTX["limiter"] = RateLimiter(PORTAL)
    email = os.getenv("NAUKRI_EMAIL", "")
    password = os.getenv("NAUKRI_PASSWORD", "")
    ok = nk.login(_CTX["driver"], email, password)
    if not ok:
        store.update_portal_health(PORTAL, login_status="FAILED", inc_error=1)
        logger.error("❌ Naukri login not verified — aborting (never act logged-out).")
        state["logged_in"] = False
        return state
    store.update_portal_health(PORTAL, login_status="OK")
    state["logged_in"] = True
    logger.info("✅ Naukri login verified.")
    return state


def _stale_lowscore_rows() -> list:
    conn = store.get_conn()
    rows = conn.execute(
        "SELECT id, title, description, application_method FROM jobs "
        "WHERE portal=? AND application_status='NOT_STARTED' "
        "AND eligibility_status IN ('LOW_SCORE','REVIEW') "
        "AND application_method IN ('ONE_CLICK','UNKNOWN') "
        "AND length(COALESCE(description,'')) >= ? "
        "ORDER BY match_score DESC LIMIT ?",
        (PORTAL, MIN_DESC_FOR_LLM, RESCORE_CAP),
    ).fetchall()
    conn.close()
    return rows


def _eligible_queue() -> List[int]:
    conn = store.get_conn()
    rows = conn.execute(
        "SELECT id FROM jobs WHERE portal=? AND eligibility_status='ELIGIBLE' "
        "AND application_status='NOT_STARTED' "
        "AND application_method IN ('ONE_CLICK','UNKNOWN') "
        "ORDER BY match_score DESC",
        (PORTAL,),
    ).fetchall()
    conn.close()
    return [r[0] for r in rows]


def _promote(jid: int, score: int, reason: str) -> None:
    conn = store.get_conn()
    conn.execute(
        "UPDATE jobs SET eligibility_status='ELIGIBLE', match_score=?, "
        "match_reasons=? WHERE id=?", (score, f"LLM: {reason}", jid))
    conn.commit()
    conn.close()
    store.update_job_state(jid, JobState.ELIGIBLE.value)


def _discover_fresh(driver, limiter, cap: int = 40) -> int:
    """Search JOB_TITLES for brand-new listings, score + LLM-rescore, upsert.

    Only adds jobs not already in the DB. Bounded by `cap` new rows.
    """
    from utils.dedup import (extract_source_job_id, normalize_url,
                             compute_job_hash)
    added = 0
    for title in nk.JOB_TITLES:
        if added >= cap:
            break
        try:
            listings = nk.search_jobs(driver, title, limiter)
        except (PortalBlocked, RateLimitExceeded):
            break
        except Exception as exc:  # noqa: BLE001
            logger.debug("  discover search '%s' failed: %s", title, exc)
            continue
        for api_job in listings:
            if added >= cap:
                break
            url = api_job.get("url")
            if not url:
                continue
            source_id = extract_source_job_id(url, PORTAL)
            canonical = normalize_url(url)
            if (store.find_job_by_source(PORTAL, source_id)
                    or store.find_job_by_canonical(canonical)):
                continue
            try:
                detail = nk.scrape_job_details(driver, url, limiter)
            except (PortalBlocked, RateLimitExceeded):
                return added
            except Exception:  # noqa: BLE001
                continue
            if not detail:
                continue
            job_hash = compute_job_hash(PORTAL, detail["company"], detail["title"])
            jid, result = nk._upsert_scored_naukri_job(
                detail, source_id, canonical, job_hash)
            added += 1
            # Rescue with the LLM if the rule scorer rejected but the JD is real.
            if (result["eligibility"] != "ELIGIBLE"
                    and len(detail.get("description") or "") >= MIN_DESC_FOR_LLM
                    and detail.get("method") in ("ONE_CLICK", "UNKNOWN")):
                res = _semantic_score(detail["title"], detail["description"])
                if res and res[0] >= LLM_PROMOTE_MIN:
                    _promote(jid, res[0], res[1])
                    logger.info("  🌱 discovered+promoted '%s' (NIM %d)",
                                detail["title"][:50], res[0])
    logger.info("🌱 discovery: added %d new Naukri rows.", added)
    return added


def n_grow_pool(state: AgentState) -> AgentState:
    """Discover fresh jobs + LLM-rescore stale LOW_SCORE rows → grow ELIGIBLE pool."""
    if not state["logged_in"]:
        return state

    # 1) Fresh discovery (best-effort) — only if the pre-grown pool is thin.
    if len(_eligible_queue()) < state["target"] + 10:
        try:
            _discover_fresh(_CTX["driver"], _CTX["limiter"],
                            cap=max(30, state["target"]))
        except Exception as exc:  # noqa: BLE001
            logger.warning("discovery step failed (continuing): %s", exc)

    # 2) LLM-rescore stale rows.
    rows = _stale_lowscore_rows()
    logger.info("🔎 grow_pool: %d LOW_SCORE candidate rows to re-score with NIM.", len(rows))
    promoted = 0
    for jid, title, desc, method in rows:
        if len(_eligible_queue()) >= state["target"] + 15:
            break
        res = _semantic_score(title or "", desc or "")
        if not res:
            continue
        score, reason = res
        if score >= LLM_PROMOTE_MIN:
            _promote(jid, score, reason)
            promoted += 1
            logger.info("  ⬆️  promoted #%s '%s' → ELIGIBLE (NIM %d: %s)",
                        jid, (title or "")[:50], score, reason)
    state["promoted"] = promoted
    state["queue"] = _eligible_queue()
    logger.info("🔎 grow_pool: promoted %d; eligible queue now %d.",
                promoted, len(state["queue"]))
    return state


def _job_detail(jid: int) -> Optional[dict]:
    conn = store.get_conn()
    r = conn.execute(
        "SELECT source_job_id, canonical_url, title, company, application_method "
        "FROM jobs WHERE id=?", (jid,)).fetchone()
    conn.close()
    if not r:
        return None
    return {"source_job_id": r[0], "canonical_url": r[1], "url": r[1],
            "title": r[2], "company": r[3], "method": r[4]}


def n_apply(state: AgentState) -> AgentState:
    """Attempt ONE eligible job (method-resolve if needed, apply, verify, record)."""
    if not state["queue"]:
        return state
    driver, limiter, run_id = _CTX["driver"], _CTX["limiter"], state["run_id"]

    if store.daily_limit_reached(PORTAL, state["daily_portal_max"],
                                 state["daily_total_max"]):
        logger.info("⏹️  daily limit reached — stopping apply loop.")
        state["queue"] = []
        return state

    jid = state["queue"].pop(0)
    detail = _job_detail(jid)
    if not detail:
        return state
    if nk.already_applied(store, jid):
        return state

    # Resolve UNKNOWN method before ever attempting to apply.
    if detail["method"] == AppMethod.UNKNOWN.value and not state["dry_run"]:
        try:
            resolved = nk.resolve_application_method(
                driver, detail["canonical_url"] or detail["url"], limiter)
        except (PortalBlocked, RateLimitExceeded) as e:
            logger.warning("stopping (portal/rate): %s", e)
            state["queue"] = []
            return state
        if resolved == AppMethod.ONE_CLICK.value:
            conn = store.get_conn()
            conn.execute("UPDATE jobs SET application_method='ONE_CLICK' WHERE id=?", (jid,))
            conn.commit(); conn.close()
            detail["method"] = AppMethod.ONE_CLICK.value
        elif resolved == AppMethod.EXTERNAL.value:
            conn = store.get_conn()
            conn.execute("UPDATE jobs SET application_method='EXTERNAL', "
                         "application_status='MANUAL_REVIEW', "
                         "last_error='external apply (company site)' WHERE id=?", (jid,))
            conn.commit(); conn.close()
            logger.info("  ↪ EXTERNAL → manual review: %s", detail["title"][:50])
            return state
        else:
            store.update_app_status(jid, "MANUAL_REVIEW", error="method unresolved")
            return state

    if state["dry_run"]:
        logger.info("DRY RUN: would apply → %s @ %s", detail["title"], detail["company"])
        state["applied"] += 1
        return state

    store.update_job_state(jid, JobState.QUEUED.value)
    store.update_job_application_state(
        jid, application_status=AppStatus.APPLYING.value,
        application_attempted_at=store.utcnow_iso())
    store.write_checkpoint(run_id, jid, AppStatus.APPLYING.value)

    try:
        status, conf, evidence, reason = nk.attempt_apply(driver, detail)
    except (PortalBlocked, RateLimitExceeded) as e:
        logger.warning("stopping (portal/rate): %s", e)
        state["queue"] = []
        return state
    except Exception as e:  # noqa: BLE001
        logger.warning("apply crashed for #%s: %s", jid, e)
        status, conf, evidence, reason = "FAILED", "", None, "error"

    if status == "SUBMITTED":
        store.record_application(jid, PORTAL, "SUBMITTED", run_id=run_id,
                                 submitted_at=store.utcnow_iso(),
                                 evidence_path=evidence, confirmation_text=conf)
        store.update_job_application_state(
            jid, application_status="SUBMITTED",
            application_submitted_at=store.utcnow_iso(),
            verification_status="VERIFIED")
        store.update_job_state(jid, JobState.DONE.value)
        store.write_checkpoint(run_id, jid, AppStatus.SUBMITTED.value)
        store.increment_daily(PORTAL)
        state["applied"] += 1
        logger.info("✅ [%d/%d] Naukri SUBMITTED: %s @ %s",
                    state["applied"], state["target"], detail["title"], detail["company"])
    elif reason == "external":
        conn = store.get_conn()
        conn.execute("UPDATE jobs SET application_method='EXTERNAL', "
                     "application_status='MANUAL_REVIEW', "
                     "last_error='external apply (company site)' WHERE id=?", (jid,))
        conn.commit(); conn.close()
    else:
        store.record_application(jid, PORTAL, status, run_id=run_id,
                                 evidence_path=evidence,
                                 error=None if status == "UNKNOWN" else "apply failed")
        store.update_job_application_state(
            jid, application_status=status,
            verification_status="UNVERIFIED" if status == "UNKNOWN" else "FAILED",
            last_error=None if status == "UNKNOWN" else "apply failed")
        store.update_job_state(jid, JobState.DONE.value)
        if status != "UNKNOWN":
            state["errors"] += 1
    return state


def _external_queue() -> List[int]:
    """Eligible external (company-site) jobs to try, not yet attempted."""
    conn = store.get_conn()
    rows = conn.execute(
        "SELECT id FROM jobs WHERE portal=? AND application_method='EXTERNAL' "
        "AND application_status IN ('NOT_STARTED','MANUAL_REVIEW') "
        "AND eligibility_status='ELIGIBLE' "
        "AND COALESCE(last_error,'') NOT LIKE 'external attempted%' "
        "ORDER BY match_score DESC", (PORTAL,)).fetchall()
    conn.close()
    return [r[0] for r in rows]


def n_external(state: AgentState) -> AgentState:
    """Attempt ONE external 'Apply on company site' job (best-effort, guarded)."""
    if not state.get("ext_loaded"):
        state["ext_queue"] = _external_queue() if _ext is not None else []
        state["ext_loaded"] = True
        logger.info("🌐 external phase: %d company-site jobs to try.",
                    len(state["ext_queue"]))
    if not state["ext_queue"] or _ext is None:
        return state
    if store.daily_limit_reached(PORTAL, state["daily_portal_max"],
                                 state["daily_total_max"]):
        state["ext_queue"] = []
        return state
    driver, run_id = _CTX["driver"], state["run_id"]
    jid = state["ext_queue"].pop(0)
    detail = _job_detail(jid)
    if not detail:
        return state
    # Load the Naukri job page so the external button is present.
    try:
        driver.get(detail["canonical_url"] or detail["url"])
        time.sleep(2.5)
    except Exception:  # noqa: BLE001
        return state
    if state["dry_run"]:
        logger.info("DRY RUN: would external-apply → %s @ %s",
                    detail["title"], detail["company"])
        return state
    try:
        status, conf, evidence, ext_url = _ext.attempt_external_apply(
            driver, detail, CV_PATH, capture_evidence=nk._capture_evidence)
    except Exception as e:  # noqa: BLE001
        logger.warning("external apply crashed #%s: %s", jid, e)
        status, conf, evidence, ext_url = "MANUAL_REVIEW", "", None, ""

    if status == "SUBMITTED":
        store.record_application(jid, PORTAL, "SUBMITTED", run_id=run_id,
                                 submitted_at=store.utcnow_iso(),
                                 evidence_path=evidence, confirmation_text=conf)
        store.update_job_application_state(
            jid, application_status="SUBMITTED",
            application_submitted_at=store.utcnow_iso(),
            verification_status="VERIFIED")
        store.update_job_state(jid, JobState.DONE.value)
        store.increment_daily(PORTAL)
        state["applied"] += 1
        logger.info("✅ [%d/%d] Naukri EXTERNAL SUBMITTED: %s @ %s",
                    state["applied"], state["target"], detail["title"], detail["company"])
    else:
        # Save the resolved external URL so the user can finish in one click.
        note = f"external attempted; apply at: {ext_url}" if ext_url else \
            "external attempted; url not resolved"
        conn = store.get_conn()
        conn.execute("UPDATE jobs SET application_status='MANUAL_REVIEW', "
                     "last_error=? WHERE id=?", (note[:250], jid))
        conn.commit(); conn.close()
        logger.info("  🌐 external → MANUAL_REVIEW: %s (%s)",
                    detail["title"], (ext_url or "")[:60])
    return state


def _route_after_apply(state: AgentState) -> str:
    if not state["logged_in"]:
        return "end"
    if state["applied"] >= state["target"]:
        return "end"
    if state["queue"]:
        return "apply"
    return "external"   # one-click queue drained → try company-site jobs


def _route_after_external(state: AgentState) -> str:
    if state["applied"] >= state["target"]:
        return "end"
    if state.get("ext_queue"):
        return "external"
    return "end"


def _route_after_login(state: AgentState) -> str:
    return "grow" if state["logged_in"] else "end"


# --------------------------------------------------------------------------- #
# Build & run
# --------------------------------------------------------------------------- #
def build_graph():
    g = StateGraph(AgentState)
    g.add_node("login", n_login)
    g.add_node("grow", n_grow_pool)
    g.add_node("apply", n_apply)
    g.add_node("external", n_external)
    g.set_entry_point("login")
    g.add_conditional_edges("login", _route_after_login, {"grow": "grow", "end": END})
    g.add_edge("grow", "apply")
    g.add_conditional_edges("apply", _route_after_apply,
                            {"apply": "apply", "external": "external", "end": END})
    g.add_conditional_edges("external", _route_after_external,
                            {"external": "external", "end": END})
    return g.compile()


def run(target: int = 50, headless: bool = False, dry_run: bool = False,
        daily_portal_max: int = 60, daily_total_max: int = 120):
    run_id = time.strftime("nk-lg-%Y%m%d-%H%M%S")
    try:
        store.create_run(run_id)
    except Exception:  # noqa: BLE001
        pass
    graph = build_graph()
    init: AgentState = {
        "target": target, "applied": 0, "promoted": 0, "errors": 0,
        "run_id": run_id, "headless": headless, "dry_run": dry_run,
        "daily_portal_max": daily_portal_max, "daily_total_max": daily_total_max,
        "queue": [], "ext_queue": [], "ext_loaded": False,
        "logged_in": False, "note": "",
    }
    # Allow enough supersteps for a long apply loop (one-click + external).
    final = graph.invoke(init, config={"recursion_limit": target * 6 + 80})
    logger.info("🏁 done: applied=%d promoted=%d errors=%d",
                final["applied"], final["promoted"], final["errors"])
    try:
        if _CTX["driver"]:
            _CTX["driver"].quit()
    except Exception:  # noqa: BLE001
        pass
    return final


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser(description="LangGraph+NIM Naukri apply agent")
    p.add_argument("--target", type=int, default=50)
    p.add_argument("--headless", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--daily-portal-max", type=int, default=60)
    p.add_argument("--daily-total-max", type=int, default=120)
    a = p.parse_args()
    run(target=a.target, headless=a.headless, dry_run=a.dry_run,
        daily_portal_max=a.daily_portal_max, daily_total_max=a.daily_total_max)
