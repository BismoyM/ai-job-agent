"""
Streamlit dashboard (hardened) — 5 pages.

Run: streamlit run dashboard.py

Golden rule: UNKNOWN is NEVER shown as ✅. Only VERIFIED SUBMITTED counts as applied.
"""

import sqlite3
import pandas as pd
import streamlit as st

from db.store import DB_PATH, today_str

st.set_page_config(page_title="Job Agent", page_icon="🤖", layout="wide")


def q(sql, params=()):
    conn = sqlite3.connect(DB_PATH)
    try:
        return pd.read_sql(sql, conn, params=params)
    finally:
        conn.close()


def scalar(sql, params=()):
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute(sql, params).fetchone()
        return row[0] if row else 0
    finally:
        conn.close()


STATUS_EMOJI = {
    "SUBMITTED": "✅ SUBMITTED",
    "UNKNOWN": "⚠️ UNKNOWN",
    "FAILED": "❌ FAILED",
    "MANUAL_REVIEW": "📋 MANUAL_REVIEW",
    "IN_PROGRESS": "⏳ IN_PROGRESS",
    "NOT_STARTED": "• NOT_STARTED",
}


def fmt_status(s):
    return STATUS_EMOJI.get(s, s)


st.sidebar.title("🤖 Job Agent")
page = st.sidebar.radio(
    "Navigate",
    ["TODAY", "APPLICATIONS", "PRIORITY JOBS", "TOP MATCHES", "PORTAL HEALTH",
     "ERRORS"],
)

# ---------------------------------------------------------------------------
# Page 1 — TODAY
# ---------------------------------------------------------------------------
if page == "TODAY":
    st.title("📅 Today")
    today = today_str()
    like = today + "%"

    discovered = scalar("SELECT COUNT(*) FROM jobs WHERE discovered_at LIKE ?", (like,))
    eligible = scalar("SELECT COUNT(*) FROM jobs WHERE eligibility_status='ELIGIBLE'")
    rejected = scalar("SELECT COUNT(*) FROM jobs WHERE eligibility_status='HARD_REJECT'")
    # Applied = VERIFIED SUBMITTED only.
    applied = scalar("SELECT COUNT(*) FROM jobs WHERE application_status='SUBMITTED' "
                     "AND verification_status='VERIFIED'")
    unknown = scalar("SELECT COUNT(*) FROM jobs WHERE application_status='UNKNOWN'")
    manual = scalar("SELECT COUNT(*) FROM jobs WHERE application_status='MANUAL_REVIEW'")

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Discovered today", discovered)
    c2.metric("Eligible (≥78)", eligible)
    c3.metric("Rejected", rejected)
    c4.metric("Applied ✅ (verified)", applied)

    c5, c6, c7 = st.columns(3)
    c5.metric("Unknown ⚠️", unknown)
    c6.metric("Manual review 📋 (Indeed)", manual)
    dc = q("SELECT * FROM daily_limits WHERE date=?", (today,))
    total_today = int(dc["total_applied"].iloc[0]) if not dc.empty else 0
    c7.metric("Applications today", total_today)

    if unknown:
        st.warning(f"⚠️ {unknown} application(s) are UNKNOWN — verify manually before any retry.")

    st.subheader("New jobs discovered today")
    df = q("""
        SELECT title, company, portal, match_score AS score, eligibility_status,
               application_status, application_method, canonical_url AS link
        FROM jobs WHERE discovered_at LIKE ?
        ORDER BY match_score DESC
    """, (like,))
    if df.empty:
        st.info("No jobs discovered today yet. Run `python3 agent.py`.")
    else:
        df["application_status"] = df["application_status"].map(fmt_status)
        st.dataframe(df, use_container_width=True,
                     column_config={"link": st.column_config.LinkColumn("Link"),
                                    "score": st.column_config.ProgressColumn(
                                        "Score", min_value=0, max_value=100)})

# ---------------------------------------------------------------------------
# Page 2 — APPLICATIONS
# ---------------------------------------------------------------------------
elif page == "APPLICATIONS":
    st.title("📨 Applications")
    st.caption("Immutable, append-only history. UNKNOWN is never shown as ✅.")

    df = q("""
        SELECT a.attempted_at AS Date, j.title AS Job, j.company AS Company,
               a.portal AS Portal, j.match_score AS Score, a.status AS Status,
               a.confirmation_text AS Confirmation, a.evidence_path AS Evidence
        FROM applications a
        LEFT JOIN jobs j ON a.job_id = j.id
        ORDER BY a.id DESC
    """)
    if df.empty:
        st.info("No application attempts recorded yet.")
    else:
        df["Status"] = df["Status"].map(fmt_status)

        def _style(row):
            s = row["Status"]
            color = ""
            if "SUBMITTED" in s:
                color = "background-color: #1e4620; color: #b7f7c2"
            elif "UNKNOWN" in s:
                color = "background-color: #4a3a10; color: #ffe08a"
            elif "FAILED" in s:
                color = "background-color: #4a1616; color: #ffb3b3"
            elif "MANUAL_REVIEW" in s:
                color = "background-color: #16304a; color: #a9d3ff"
            return [color] * len(row)

        st.dataframe(df.style.apply(_style, axis=1), use_container_width=True)

        counts = df["Status"].value_counts().to_dict()
        cols = st.columns(len(counts) or 1)
        for i, (k, v) in enumerate(counts.items()):
            cols[i].metric(k, v)

# ---------------------------------------------------------------------------
# Page — PRIORITY JOBS (Network Security — International Remote)
# ---------------------------------------------------------------------------
elif page == "PRIORITY JOBS":
    from utils.scorer import score_job

    st.title("🌐 Network Security — International Remote")
    st.caption("Priority-ranked network/security test roles. P0 = dream match "
               "(outside-India remote, strong networking).")

    raw = q("""
        SELECT title, company, location, description, portal,
               match_score, automation_fit, network_security_fit,
               eligibility_status, application_status, canonical_url
        FROM jobs
    """)

    if raw.empty:
        st.info("No jobs scored yet. Run `python3 agent.py`.")
    else:
        recs = []
        for _, row in raw.iterrows():
            res = score_job(row.get("title") or "", row.get("description") or "",
                            row.get("location") or "")
            dims = res["dimensions"]
            recs.append({
                "Priority": res["priority"],
                "Score": res["total"],
                "Domain": dims["domain_score"]["score"],
                "Network": dims["networking_fit"]["score"],
                "Security": dims["security_fit"]["score"],
                "Automation": dims["automation_fit"]["score"],
                "Location": dims["location_fit"]["score"],
                "Geography": res["geography"],
                "Title": row.get("title"),
                "Company": row.get("company"),
                "Portal": row.get("portal"),
                "Status": fmt_status(row.get("application_status")),
                "Link": row.get("canonical_url"),
            })
        pdf = pd.DataFrame(recs)

        col_cfg = {
            "Link": st.column_config.LinkColumn("Link"),
            "Score": st.column_config.ProgressColumn("Score", min_value=0, max_value=100),
            "Domain": st.column_config.ProgressColumn("Domain", min_value=0, max_value=40),
            "Network": st.column_config.ProgressColumn("Network", min_value=0, max_value=25),
            "Security": st.column_config.ProgressColumn("Security", min_value=0, max_value=15),
            "Automation": st.column_config.ProgressColumn("Automation", min_value=0, max_value=10),
            "Location": st.column_config.ProgressColumn("Location", min_value=0, max_value=10),
        }

        def _section(emoji, label, prio):
            sub = pdf[pdf["Priority"] == prio].sort_values("Score", ascending=False)
            st.subheader(f"{emoji} {label} ({len(sub)})")
            if sub.empty:
                st.caption("— none —")
            else:
                st.dataframe(sub.drop(columns=["Priority"]),
                             use_container_width=True, column_config=col_cfg)

        _section("🥇", "P0 Dream Matches", "P0")
        _section("🥈", "P1 Excellent", "P1")
        _section("🥉", "P2 Good", "P2")

        st.markdown("---")
        col_a, col_b = st.columns(2)
        with col_a:
            _section("▫️", "P3 Fallback (SDET/QA w/ overlap)", "P3")
        with col_b:
            _section("▪️", "P4 Low Priority (generic QA)", "P4")

# ---------------------------------------------------------------------------
# Page 3 — TOP MATCHES
# ---------------------------------------------------------------------------
elif page == "TOP MATCHES":
    st.title("🏆 Network Security — International Remote (score ≥ 65)")
    df = q("""
        SELECT match_score AS "Overall Score",
               automation_fit AS "Automation Fit",
               network_security_fit AS "Network/Security Fit",
               title AS Title, company AS Company,
               location AS Location, eligibility_status AS Eligibility,
               application_status AS Status, portal AS Portal,
               canonical_url AS Link
        FROM jobs WHERE match_score >= 65
        ORDER BY match_score DESC
    """)
    if df.empty:
        st.info("No jobs scoring ≥ 65 yet.")
    else:
        df["Status"] = df["Status"].map(fmt_status)
        st.caption("Sub-scores reveal whether a job is a generic QA match or a "
                   "high-value SDET / network-security match.")
        st.dataframe(df, use_container_width=True,
                     column_config={
                         "Link": st.column_config.LinkColumn("Link"),
                         "Overall Score": st.column_config.ProgressColumn(
                             "Overall Score", min_value=0, max_value=100),
                         "Automation Fit": st.column_config.ProgressColumn(
                             "Automation Fit", min_value=0, max_value=25),
                         "Network/Security Fit": st.column_config.ProgressColumn(
                             "Network/Security Fit", min_value=0, max_value=40),
                     })

# ---------------------------------------------------------------------------
# Page 4 — PORTAL HEALTH
# ---------------------------------------------------------------------------
elif page == "PORTAL HEALTH":
    st.title("🩺 Portal Health")
    health = q("SELECT * FROM portal_health")
    last_run = q("SELECT * FROM runs ORDER BY started_at DESC LIMIT 1")

    for portal in ["linkedin", "naukri", "indeed"]:
        st.subheader(portal.capitalize())
        h = health[health["portal"] == portal]
        found = applied = errors = 0
        if not last_run.empty:
            r = last_run.iloc[0]
            if portal in ("linkedin", "naukri"):
                found = int(r[f"{portal}_found"])
                applied = int(r[f"{portal}_applied"])
                errors = int(r[f"{portal}_errors"])
            else:
                found = int(r["indeed_found"])
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Login", h["login_status"].iloc[0] if not h.empty else "—")
        c2.metric("Found (last run)", found)
        c3.metric("Applied (last run)", applied)
        c4.metric("Errors", int(h["error_count"].iloc[0]) if not h.empty else errors)
        if not h.empty:
            st.caption(f"Last checked: {h['last_checked'].iloc[0]}")

# ---------------------------------------------------------------------------
# Page 5 — ERRORS
# ---------------------------------------------------------------------------
elif page == "ERRORS":
    st.title("🐞 Errors")
    runs = q("""
        SELECT run_id, started_at, ended_at, status,
               linkedin_errors, naukri_errors
        FROM runs ORDER BY started_at DESC LIMIT 50
    """)
    st.subheader("Runs")
    st.dataframe(runs, use_container_width=True)

    app_errors = q("""
        SELECT a.attempted_at AS Date, a.portal AS Portal, j.title AS Job,
               a.status AS Status, a.error AS Error
        FROM applications a LEFT JOIN jobs j ON a.job_id=j.id
        WHERE a.error IS NOT NULL AND a.error != ''
        ORDER BY a.id DESC LIMIT 100
    """)
    st.subheader("Application errors")
    if app_errors.empty:
        st.success("No application errors recorded.")
    else:
        st.dataframe(app_errors, use_container_width=True)
