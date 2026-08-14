# AI Job Agent — Handover Document

**Owner:** Bismoy Maharana  
**Date:** 2026-08-13  
**Repo:** https://github.com/BismoyM/ai-job-agent  
**Tests:** 72/72 passing  

---

## 1. What This Agent Does

Autonomously searches multiple job portals for **Networking / Network Security test engineering** roles matching Bismoy's CV, scores each job with an evidence-based scorer, and auto-applies to matched jobs via LinkedIn Easy Apply and Naukri 1-click apply.

**Target roles (in priority order):**
- Network Test Engineer / Network QA Engineer
- Network Security Test Engineer
- Network Automation Engineer
- Network Protocol Test / Validation Engineer
- Senior/Lead Test & Automation Engineer — Networking Platforms

**NOT targeted:** Generic SDET, Web QA, App Security (correctly rejected)

---

## 2. Candidate Profile

| Field | Value |
|---|---|
| Name | Bismoy Maharana |
| Email | bismoymaharana95@gmail.com |
| Phone | +91-9040966279 |
| Experience | 5 years (SDET + Networking) |
| Current CTC | 32.2 LPA |
| Expected CTC | 45 LPA |
| Notice Period | 30 days |
| Location | Bengaluru, India |
| CV | `/Users/bismoy.maharana/Downloads/Bismoy_MaharanaSDET.pdf` |
| Preference | Remote (outside India first, India acceptable) |

---

## 3. Project Structure

```
job_agent/
├── agent.py                  # Main orchestrator — run this
├── config/
│   ├── .env                  # Credentials + profile (NEVER commit)
│   └── .env.example          # Safe template
├── scrapers/
│   ├── linkedin_scraper.py   # Easy Apply automation (Selenium)
│   ├── naukri_scraper.py     # 1-click apply automation (Selenium)
│   ├── jobicy_scraper.py     # ★ NEW — international remote jobs API
│   ├── himalayas_scraper.py  # Remote jobs API
│   ├── dice_scraper.py       # US remote jobs API
│   ├── wellfound_scraper.py  # Startup remote jobs
│   ├── weworkremotely_scraper.py
│   ├── remoteok_scraper.py
│   ├── indeed_scraper.py     # Search-only (blocked for apply)
│   └── company_careers_scraper.py  # Cisco, Arista, Fortinet, etc.
├── utils/
│   ├── scorer.py             # ★ Core — evidence-based networking scorer
│   ├── dedup.py              # 3-layer deduplication
│   ├── rate_limiter.py       # Per-portal rate limits
│   └── ...
├── db/
│   ├── store.py              # SQLite helpers
│   └── jobs.db               # Job database (gitignored)
├── tests/
│   └── test_scorer.py        # 72 tests
└── logs/
    └── agent.log             # Full run logs
```

---

## 4. How to Run

### Normal run (applies automatically)
```bash
cd /Users/bismoy.maharana/Documents/Personal/job_agent
python3 agent.py
```

### Dry run (no applications, just score + log)
```bash
python3 agent.py --dry-run
```

### Audit mode (show all stored jobs + scores)
```bash
python3 agent.py --audit
```

### If the agent crashes mid-run (clear lock first)
```bash
sqlite3 db/jobs.db "UPDATE runs SET ended_at=datetime('now'), status='aborted' WHERE ended_at IS NULL;"
python3 agent.py
```

### Check what was applied today
```bash
sqlite3 db/jobs.db "SELECT title, company, portal, application_status, application_submitted_at FROM jobs WHERE application_status='SUBMITTED' ORDER BY application_submitted_at DESC LIMIT 20;"
```

### Check top scoring jobs
```bash
sqlite3 db/jobs.db "SELECT title, company, portal, match_score, eligibility_status, application_status FROM jobs ORDER BY match_score DESC LIMIT 20;"
```

---

## 5. Scorer Logic (Critical — Read Before Changing)

**File:** `utils/scorer.py`

### Dimensions (total = 100 pts)
| Dimension | Max | What it measures |
|---|---|---|
| domain_score | 40 | Networking evidence (HIGH/MED/LOW tier) |
| security_fit | 20 | Network security keywords |
| automation_fit | 15 | Python, pytest, CI/CD |
| testing_system_fit | 10 | Manual/automated testing methods |
| experience_fit | 5 | Seniority match |
| location_fit | 5 | Remote outside India > India remote > onsite |
| career_fit | 5 | Tier 1 role alignment |

### Auto-Apply Gate
```
Tier 1 role + domain_score >= 35 → AUTO_APPLY  (regardless of security score)
total >= 80 + domain_score >= 20 → AUTO_APPLY
total >= 70 + domain_score >= 10 → REVIEW
```

### Tier Classification
- **Tier 1** (Network/Security Test): network* + test/QA in title OR 3+ NET_STRONG hits in description
- **Tier 2** (SDET/Automation): generic SDET, automation engineer
- **Tier 3** (QA/Test): manual QA, generic test
- **Tier 4** (Unrelated): product manager, frontend, etc.

### Key safeguards
- **Negation stripping**: "No network protocol" does NOT trigger networking keywords
- **Web-app security demoted**: OWASP/Burp Suite → Tier 3, not Tier 1
- **Generic SDET always REJECTs**: domain=0, total~22 → REJECT
- **"protocol testing"** only in `testing_system_fit`, NOT in domain HIGH_EVIDENCE

### Verified comparison table (do not break these invariants)
| Job Type | Expected Decision |
|---|---|
| Strong Network Test Engineer (Remote US) | AUTO_APPLY |
| Network Security Test Engineer (Remote UK) | AUTO_APPLY |
| Network Automation Engineer (Remote Canada) | AUTO_APPLY |
| Generic SDET (India) | REJECT |
| Generic QA Automation | REJECT |
| Security QA (OWASP, no networking) | REJECT |
| Infrastructure QA (Terraform/K8s, no networking) | REJECT |

---

## 6. Portal Status

| Portal | Login | Method | Apply? | Notes |
|---|---|---|---|---|
| **LinkedIn** | ✅ Persistent profile | Selenium | ✅ Easy Apply | ~7 jobs/keyword, 20/run max |
| **Naukri** | ✅ Persistent profile | Selenium | ✅ 1-click | 10/run max, session reused |
| **Jobicy** | N/A | REST API | ❌ External link | ★ Best for intl remote networking jobs |
| **Himalayas** | N/A | REST API | ❌ External link | Generic remote jobs |
| **Dice** | N/A | REST API | ❌ External link | US remote tech jobs |
| **Wellfound** | N/A | Page scrape | ❌ External link | Startup remote jobs |
| **WWR** | N/A | RSS | ❌ External link | Remote-first |
| **RemoteOK** | N/A | JSON API | ❌ External link | Remote-first |
| **Indeed** | N/A | HTML scrape | ❌ Blocked (403) | Search-only, always 0 results |
| **Company Careers** | N/A | HTML scrape | ❌ External link | Cisco, Arista, Fortinet, etc. |

**Chrome profiles** (persistent login sessions):
- LinkedIn: `chrome_profiles/linkedin/`
- Naukri: `chrome_profiles/naukri/`

---

## 7. Config (.env)

```
# Credentials
LINKEDIN_EMAIL=bismoymaharana95@gmail.com
LINKEDIN_PASSWORD=Eyelawview@2
NAUKRI_EMAIL=bismoymaharana95@gmail.com
NAUKRI_PASSWORD=Eyelawview@2

# CV
CV_PATH=/Users/bismoy.maharana/Downloads/Bismoy_MaharanaSDET.pdf

# Applicant profile (used in form auto-fill)
APPLICANT_PHONE=+91-9040966279
APPLICANT_CITY=Bengaluru
APPLICANT_EXPERIENCE_YEARS=5
APPLICANT_CURRENT_CTC=32.2
APPLICANT_EXPECTED_CTC=45
APPLICANT_NOTICE_DAYS=30
```

---

## 8. Known Issues & Workarounds

| Issue | Cause | Workaround / Status |
|---|---|---|
| Run lock stuck | Agent killed mid-run | `sqlite3 db/jobs.db "UPDATE runs SET ended_at=datetime('now'), status='aborted' WHERE ended_at IS NULL;"` |
| LinkedIn 0 applications | All jobs already seen as dups | Normal — dups increase over time. New jobs appear daily. |
| Naukri ELIGIBLE job not applied | `is_duplicate()` skips before applying | ✅ Fixed — now checks `ELIGIBLE+NOT_STARTED` dups and retries apply |
| Indeed always 0 | HTTP 403 bot detection | Expected — treat as search-only |
| Dice API key expires | Uses public key | Replace `x-api-key` in `dice_scraper.py` if 403 |
| Wellfound 0 results | Next.js page structure changes | May need selector update |
| Juniper SSL error | Corporate SSL config | Intermittent — no fix needed |
| Broadcom/Zscaler DNS fail | Corporate DNS | URLs may have changed — update in company_careers_scraper.py |
| **Naukri "tab crashed" / "invalid session id"** | Chrome memory pressure crashes tab mid-scrape | ✅ Fixed — `_is_dead_session()` detection + driver restart + re-login recovery added. Also added `--js-flags=--max-old-space-size=512` and `--disable-extensions` to reduce memory. |
| **LinkedIn "no such window: target window already closed"** | Chrome window closes immediately after session reuse (stale window handle after previous crash) | ✅ Fixed — `_is_dead_session()` detection + driver restart + re-login recovery added to the search config loop. |
| WWR / Himalayas SSL EOF errors | Intermittent network SSL handshake failure | Intermittent — retried on next run automatically |

---

## 9. Daily Operation

The agent is designed to be run **once or twice per day**. Each run:

1. Scrapes all portals (~ 15–25 min total)
2. Scores every new job
3. Auto-applies to `decision == AUTO_APPLY` jobs on LinkedIn (Easy Apply) and Naukri (1-click)
4. Stores all jobs in `db/jobs.db` for dedup on next run
5. Logs everything to `logs/agent.log`

**Daily limits** (configurable in `.env`):
- LinkedIn: 20 applications/run, 20/day
- Naukri: 10 applications/run, 10/day
- Total: 30/day across all portals

---

## 10. What's Working vs What Needs Attention

### ✅ Working well
- 72/72 tests passing
- LinkedIn session persistent (no login prompt)
- Naukri session persistent
- Scorer correctly rejects generic SDET/QA
- Scorer correctly identifies Tier 1 networking roles
- Negation stripping ("No network protocol" doesn't trigger)
- Deduplication prevents re-applying to same jobs
- 9 portals/sources actively scraped

### ⚠️ Needs attention
- **Applied: 0 so far** — main reason is most networking test roles on Naukri are onsite India (low volume), LinkedIn has ~7 new jobs per search (mostly dups by 2nd run), and truly remote networking QA roles are rare
- **LinkedIn "Job match is low"** — LinkedIn's AI sees missing keywords on your profile vs the job. Fix: add more networking protocol keywords to LinkedIn profile headline/about/skills (BGP, OSPF, Spirent, network automation, etc.)
- **Dice API** — using a public key that may need rotation if 403 occurs

### 🔧 Recently Fixed (2026-08-13)
- **Naukri "tab crashed" / "invalid session id"** — Chrome would crash mid-scrape, killing all subsequent page loads. Fixed with `_is_dead_session()` + driver restart + re-login in `naukri_scraper.py`
- **LinkedIn "no such window"** — Chrome window closed immediately after login verification. Fixed with same dead-session recovery pattern in `linkedin_scraper.py`
- **Naukri lock files** — Added lock file cleanup (`SingletonLock`, `SingletonCookie`, `SingletonSocket`) before each Chrome start to prevent "profile in use" failures
- **Naukri Chrome memory** — Added `--js-flags=--max-old-space-size=512` and `--disable-extensions` to reduce memory pressure that was causing tab crashes

### 🔜 Recommended next steps
1. **Update LinkedIn profile** — add: BGP, OSPF, TCP/IP, L2/L3, network protocol testing, Spirent, Wireshark, network automation to Skills + About section
2. **Run `python3 agent.py` once daily** — new networking jobs appear daily on Naukri/LinkedIn
3. **Monitor `logs/agent.log`** — look for `SUBMITTED` confirmations
4. **Review external-apply jobs** — Jobicy, Himalayas, Dice found jobs need manual application. Check: `sqlite3 db/jobs.db "SELECT title, company, portal, canonical_url FROM jobs WHERE application_method='EXTERNAL' AND match_score >= 40 ORDER BY match_score DESC LIMIT 20;"`
5. **Inspect these GitHub repos for ideas:**
   - `algsoch/job_agentic` — overall architecture reference
   - `neonwatty/job-apply-plugin` — answer memory / form field reuse
   - `MadsLorentzen/ai-job-search` — profile-driven CV matching

---

## 11. LinkedIn Profile Fix (Manual Action Required)

LinkedIn is showing **"Job match is low"** because your profile doesn't have enough networking keywords matching the job descriptions.

**Add these to your LinkedIn profile:**

**Skills section** (add all):
```
BGP, OSPF, TCP/IP, VLAN, STP, L2/L3 Switching, Routing Protocols,
Network Protocol Testing, Wireshark, Packet Analysis, Spirent,
Network Automation, PyATS, Network Validation, Network Security Testing,
Firewall Testing, Linux Networking, Network Infrastructure
```

**Headline** — change to something like:
```
Senior Network Test & Automation Engineer | BGP/OSPF/TCP-IP | Network Security | Python | 5 Years
```

**About section** — include: network protocol testing, routing/switching validation, L2/L3, Spirent/Ixia, network automation frameworks.

---

## 12. Git & Deployment

```bash
# Current remote
git remote -v
# → origin  git@github.com:BismoyM/ai-job-agent.git

# Push changes
git add -A && git commit -m "your message" && git push origin main

# Run from anywhere
cd /Users/bismoy.maharana/Documents/Personal/job_agent
python3 agent.py
```

---

## 13. Architecture Diagram

```
┌─────────────────────────────────────────────────────────┐
│                     agent.py (orchestrator)              │
└──────────────┬──────────────────────────┬───────────────┘
               │                          │
    ┌──────────▼──────────┐   ┌──────────▼──────────┐
    │   API/RSS Scrapers  │   │  Browser Scrapers    │
    │  (no login needed)  │   │  (Selenium + Chrome) │
    ├─────────────────────┤   ├─────────────────────┤
    │ • Jobicy ★ NEW      │   │ • LinkedIn Easy Apply│
    │ • Himalayas         │   │ • Naukri 1-click     │
    │ • Dice              │   └──────────────────────┘
    │ • Wellfound         │
    │ • WWR (RSS)         │
    │ • RemoteOK          │
    │ • Indeed (blocked)  │
    │ • Company Careers   │
    └──────────┬──────────┘
               │
    ┌──────────▼──────────┐
    │   utils/scorer.py   │
    │  Evidence-based      │
    │  Networking-first    │
    │  7 dimensions/100pts │
    │  72 tests passing    │
    └──────────┬──────────┘
               │
    ┌──────────▼──────────┐
    │    db/jobs.db       │
    │  SQLite — all jobs  │
    │  dedup + state      │
    │  applications table │
    └─────────────────────┘
```

---

*Generated: 2026-08-13. Last scorer rewrite: evidence-based domain scoring with negation stripping. All 72 tests passing. Last fix: Chrome dead-session recovery for LinkedIn + Naukri (2026-08-13).*
