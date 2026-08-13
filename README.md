# 🤖 AI Job Application Agent (Hardened)

Searches LinkedIn, Naukri, and Indeed for SDET / QA / Networking / Security-test
roles matching an SDET (5+ yrs) CV, scores them transparently, deduplicates
aggressively, and — only for high-confidence matches — auto-applies via LinkedIn
Easy Apply / Naukri 1-click, **with verified confirmation**. Indeed is search-only.

See `JOB_AGENT_AUDIT.md`, `JOB_AGENT_ARCHITECTURE.md`, and `JOB_AGENT_TEST_REPORT.md`.

## Setup

```bash
cd job_agent
python3 -m venv .venv && source .venv/bin/activate   # recommended
pip install -r requirements.txt
```

ChromeDriver is auto-managed by Selenium Manager (bundled with Selenium 4.x).

Add credentials to `config/.env` (gitignored):
```
LINKEDIN_EMAIL=...
LINKEDIN_PASSWORD=...
NAUKRI_EMAIL=...
NAUKRI_PASSWORD=...
CV_PATH=/Users/bismoy.maharana/Downloads/Bismoy_MaharanaSDET.pdf
```

## Usage

| Command | Description |
|---|---|
| `python3 agent.py` | Run once |
| `python3 agent.py --dry-run` | Search + score + dedup only; **never applies**, writes no applications |
| `python3 agent.py --audit` | Print system audit (no credentials) and exit |
| `python3 agent.py --headless` | Run browsers headlessly |
| `python3 agent.py --schedule` | Run continuously every N hours |
| `python3 agent.py --stats` | Print stats and exit |
| `streamlit run dashboard.py` | Open the 5-page dashboard |
| `python3 -m pytest tests/ -v` | Run the test suite |

## Safety model

- **Verified applies only** — `SUBMITTED` is recorded *only* after portal
  confirmation text is found; otherwise `UNKNOWN` (never auto-retried). Every
  submit captures a screenshot in `logs/evidence/`.
- **Login verified** — a portal aborts if login can't be verified; other portals
  continue. CAPTCHA/OTP are never bypassed.
- **Never applies twice** — 3-layer dedup: `(portal, source_job_id)` UNIQUE,
  canonical-URL normalization, and a portal-agnostic `company+title` hash for
  cross-portal duplicate prevention, plus a prior-attempt guard.
- **Run-lock** — refuses to start if another run began < 2 h ago (safe under two
  daily cron jobs + `--schedule`); crashes are recovered on next start.
- **Rate limiting** — per-portal randomized delays, session caps, and 429/bot-wall
  detection that stops only the affected portal.
- **Indeed is SEARCH_ONLY** — stored as `MANUAL_REVIEW`, never auto-applied.
- **Auto-apply threshold** — score >= 85 and eligible; 70-84 review queue, 60-69 store-only, <60 or hard-reject skipped.

## Scheduling

`run_agent.sh` is invoked by cron (09:00 and 19:00). The run-lock prevents
overlap. Point cron at a Python that has the dependencies (a `.venv` is preferred).
