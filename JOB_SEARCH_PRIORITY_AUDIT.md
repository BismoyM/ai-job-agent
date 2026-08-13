# JOB_SEARCH_PRIORITY_AUDIT.md

**Date:** 2026-08-13  
**Purpose:** Audit current search query distribution, role classification, and scoring model  
against the new networking/security-first priority policy. No code has been changed.

---

## 1. CURRENT SEARCH QUERIES

### LinkedIn (`scrapers/linkedin_scraper.py → JOB_TITLES`)
```
"SDET"
"QA Automation Engineer"
"Test Automation Engineer"
"Software Engineer in Test"
"Network QA Engineer"
"Security Test Engineer"
```
**SDET-adjacent: 4/6 (67%) | Networking/Security: 2/6 (33%)**  
**Locations searched:** Not explicitly parameterised — LinkedIn search uses the default feed.  
**International searches:** ❌ None. No "remote outside India", no country variants.

### Naukri (`scrapers/naukri_scraper.py → JOB_TITLES`)
```
"SDET"
"QA Automation Engineer"
"Test Automation Engineer Python"
"Network Test Automation"
"Security QA Engineer"
```
**SDET-adjacent: 3/5 (60%) | Networking/Security: 2/5 (40%)**  
**Locations searched:** `experience=5&remote=1` (India remote only)  
**International searches:** ❌ None.

### Indeed (`scrapers/indeed_scraper.py → JOB_TITLES`)
```
"SDET"
"QA Automation Engineer"
"Test Automation Engineer"
"Software Engineer in Test"
"Network QA Engineer"
"Security QA Engineer"
```
**SDET-adjacent: 4/6 (67%) | Networking/Security: 2/6 (33%)**  
**Locations searched:** `["remote", "India"]` — India-only.  
**International searches:** ❌ None.

---

## 2. CURRENT ROLE DISTRIBUTION (observed from dry-run results)

From the last two dry-run runs (26 jobs total in DB):

| Role Type | Count | % |
|---|---|---|
| SDET / Software Dev Engineer in Test | ~12 | ~46% |
| QA Automation Engineer (generic) | ~9 | ~35% |
| Network/Security related | ~3 | ~12% |
| Other | ~2 | ~8% |

**Networking/security roles: ~12% of results.**  
**Generic SDET/QA: ~81% of results.**

This is the inverse of the desired distribution.

---

## 3. CURRENT SCORING MODEL — PROBLEMS

### Dimension weights (current):

| Dimension | Max Points | Problem |
|---|---|---|
| Role Relevance | 25 | "SDET" scores 25/25 — same as "Network QA Engineer" |
| Automation/Testing Fit | 25 | Heavily favours Python/Selenium/pytest — generic SDET |
| Networking/Security Fit | 15 | **Too low — only 15% of total** |
| Python/API/Linux | 15 | Overlaps with automation — also generic-SDET friendly |
| Experience/Seniority | 10 | Neutral |
| Domain/Env Fit | 5 | Too small to differentiate networking from web-app |
| Location/Work Mode | 5 | **Only 5 points — cannot distinguish outside-India remote** |
| **Total** | **100** | |

### Critical problems:

1. **"SDET" is Tier 1** (same as "Network QA Engineer") → scores 25/25 role relevance.  
   A pure web-UI SDET can score as high as a Network QA Engineer.

2. **Networking/Security is only 15 points** — the candidate's primary differentiator  
   has less weight than Automation (25) and Python (15). A Selenium-heavy SDET role  
   beats a Networking QA role with no automation keywords.

3. **No domain score penalty** for roles that are purely web/UI/mobile.  
   A "SDET — React UI testing" role is not penalised for zero networking content.

4. **Location/work mode is only 5 points** — "remote outside India" provides at most  
   5 extra points. A mediocre India-remote generic SDET can outscore an excellent  
   outside-India network role by having more keyword matches.

5. **No P0/P1/P2/P3/P4 priority labels** — all auto-apply decisions use a single  
   numeric threshold (≥85), with no concept of "dream match" vs "fallback".

6. **Non-network SDET normalisation floor** — when `net_score == 0`, the scorer  
   normalises against a max of 74 (not 100), artificially inflating SDET scores  
   to up to 92. This means a generic SDET with zero networking can score 92.

---

## 4. CURRENT LOCATION STRATEGY — PROBLEMS

| Portal | Locations searched | Outside India? |
|---|---|---|
| LinkedIn | No location parameter set | ❌ |
| Naukri | India + remote only | ❌ |
| Indeed | `remote` + `India` | ❌ |

**Zero international searches** on any portal.  
The candidate's top priority (Outside India + Remote + Networking/Security) is **never searched**.

---

## 5. PROPOSED QUERY DISTRIBUTION

### Budget: 60% networking · 25% security-adjacent · 10% hybrid manual+automation · 5% fallback SDET

**Networking/Security queries (PRIMARY — 60%+):**
```
"Network QA Engineer"
"Network Test Engineer"
"Network Automation Engineer"
"Network Security Test Engineer"
"Network Validation Engineer"
"Network Protocol Test Engineer"
"Network Systems Test Engineer"
"Network Security QA"
"Network Infrastructure Test Engineer"
"Network Verification Engineer"
"Network Automation QA"
"Network Software Test Engineer"
"Security Network Test Engineer"
```

**Location variants to add (outside India first):**
```
remote (default)
US / United States
UK / United Kingdom
Canada
Germany
Netherlands
Ireland
Sweden
Singapore
Australia
UAE
Europe
```

**Security-adjacent queries (25%):**
```
"Security Validation Engineer"
"Cybersecurity Test Engineer"
"Security QA Engineer"
"Product Security Test Engineer"
"Network Security QA remote"
"Security Automation Engineer networking"
```

**Hybrid manual+automation networking (10%):**
```
"Network QA manual automation"
"Network Test Engineer manual"
"Security QA manual automation"
```

**Generic SDET fallback (5% — only when domain overlap detected):**
```
"SDET networking"
"SDET network security"
"Software Engineer in Test network"
```

---

## 6. PROPOSED SCORING MODEL

### New dimension weights (total = 100):

| Dimension | Max Points | Rationale |
|---|---|---|
| **Domain Score** (networking/security) | **40** | Primary differentiator — was 15 |
| **Networking Fit** (protocols, tools, environment) | **25** | Replaces generic automation as top skill |
| **Security Fit** (security testing, network security) | **15** | Was split inside networking |
| **Automation Fit** (Python, pytest, Selenium, API) | **10** | Supporting — was 25 |
| **Remote/Location Fit** | **10** | Was 5 — geographic priority is now major factor |
| Total | **100** | |

### Priority labels (new):

| Label | Criteria |
|---|---|
| **P0 — DREAM MATCH** | Outside India + Remote + Networking/Security + score ≥ 90 |
| **P1 — EXCELLENT** | Networking/Security + strong CV match, score ≥ 80 |
| **P2 — GOOD** | Networking/Security QA with manual/automation mix, score ≥ 70 |
| **P3 — FALLBACK** | Generic SDET/QA with network overlap, score ≥ 60 |
| **P4 — LOW PRIORITY** | Generic SDET/QA, no networking, score ≥ 50 |
| **REJECT** | No networking domain, unrelated role, score < 50 |

### Auto-apply policy (new):
- **P0, P1 → AUTO-APPLY** (score ≥ 80 + networking domain)
- **P2 → REVIEW** (configurable)
- **P3, P4 → STORE only, no auto-apply**
- Generic SDET with no networking → never consumes application quota

### Networking domain normalization fix:
- **Remove** the `net_score == 0` normalisation floor that inflates SDET to 92.
- A role with zero networking relevance is capped at **75** to prevent it  
  from outranking a strong network role.

---

## 7. DASHBOARD GROUPING (proposed)

```
TOP PRIORITY JOBS
  🥇 P0 Dream Matches (Outside India + Remote + Network/Security)
  🥈 P1 Excellent (Network/Security strong match)
  🥉 P2 Good (Network/Security QA, manual+automation mix)

FALLBACK
  P3 Generic SDET/QA with network overlap
  P4 Low-priority generic QA

REJECTED / STORED
```

Per-job show:
- Domain relevance (networking/security score)
- Role type
- Location + country
- Remote status
- Priority label (P0–P4)
- Application status

---

## 8. IMPLEMENTATION PLAN (pending approval)

1. **Query generator** — replace `JOB_TITLES` lists in all 3 scrapers with networking-first  
   queries; add international location variants to LinkedIn and Indeed.
2. **Scorer** — reweight dimensions (domain 40, networking 25, security 15, automation 10,  
   location 10); add tier reclassification so "SDET" without networking = Tier 3 not Tier 1;  
   remove the net_score==0 inflation floor.
3. **Priority labels** — add P0–P4 classification to scorer output.
4. **Geography scoring** — add outside-India detection (country/region in location field).
5. **Dashboard** — add P0/P1/P2/P3/P4 grouping; separate networking score bars.

**Nothing else changes** — application safety, credentials, CAPTCHA handling, dedup,  
run lock, and daily limits are untouched.

---

## STOP — AWAITING APPROVAL BEFORE CODE CHANGES

The above is the audit only. No files have been modified.

Please confirm to proceed with implementation.
