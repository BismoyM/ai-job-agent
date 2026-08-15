"""
LLM helper backed by NVIDIA NIM (OpenAI-compatible endpoint).

Two jobs:
  1. answer_question()  -> grounded, truthful answers to free-text / choice
     screening questions in Easy Apply forms (never sensitive fields).
  2. score_match()      -> semantic 0-100 fit of the candidate to a job.

Design rules:
  * Fully fail-safe: any network/parse error returns None so callers fall back
    to their existing rule-based behaviour. Never raises to the caller.
  * Never fabricates sensitive info (salary/CTC/visa/sponsorship/etc.) — those
    are guarded here AND at the call sites and route to MANUAL_REVIEW.
  * Grounds every answer in the real CV text + profile so nothing is invented.
"""
import os
import json
import time
import urllib.request
import urllib.error
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_API_KEY = os.getenv("NVIDIA_API_KEY", "").strip()
_BASE_URL = os.getenv("NVIDIA_BASE_URL", "https://integrate.api.nvidia.com/v1").rstrip("/")
_MODEL = os.getenv("NVIDIA_MODEL", "meta/llama-3.3-70b-instruct").strip()

# Optional second provider: GLM (Zhipu AI) via OpenRouter, OpenAI-compatible.
# Used automatically as a fallback whenever NIM is unavailable or errors.
_GLM_KEY = os.getenv("GLM_KEY", "").strip()
_GLM_BASE_URL = os.getenv("GLM_BASE_URL", "https://openrouter.ai/api/v1").rstrip("/")
_GLM_MODEL = os.getenv("GLM_MODEL", "z-ai/glm-4.5-air").strip()

# Disable the LLM after this many consecutive failures (avoids stalling a run).
_MAX_FAILS = 4
_fails = 0
_cache = {}

# Questions that must never be answered by the model — kept in sync with the
# scraper's _SENSITIVE list. These route to MANUAL_REVIEW instead.
_SENSITIVE = [
    "ctc", "salary", "compensation", "current annual", "expected annual",
    "notice period", "sponsor", "visa", "work authorization", "authoriz",
    "date of birth", "gender", "disability", "race", "ethnicity", "veteran",
    "citizenship", "nationality", "aadhaar", "pan ", "passport",
]


def available():
    return bool(_API_KEY or _GLM_KEY) and _fails < _MAX_FAILS


def is_sensitive(text):
    t = (text or "").lower()
    return any(k in t for k in _SENSITIVE)


def _candidate_profile(max_chars=3500):
    """Concise grounding context: CV text + key profile facts."""
    parts = []
    cv = _ROOT / "config" / "cv_text.txt"
    if cv.exists():
        parts.append("CV:\n" + cv.read_text(errors="ignore")[:max_chars])
    prof = _ROOT / "config" / "profile.json"
    if prof.exists():
        try:
            d = json.loads(prof.read_text())
            p = d.get("personal", {})
            js = d.get("job_search", {})
            parts.append(
                "FACTS: name=%s; total_experience_years=%s; location=%s; "
                "target_roles=%s; core_skills=%s; open_to_remote_and_relocation=yes"
                % (p.get("name"), js.get("experience_years", 5),
                   p.get("location"), ", ".join(js.get("titles", [])[:5]),
                   ", ".join(js.get("keywords_must", [])))
            )
        except Exception:
            pass
    return "\n\n".join(parts)


def _post(base_url, api_key, model, messages, max_tokens, temperature, timeout,
          extra_headers=None):
    """Single OpenAI-compatible chat call. Returns text or None on any failure."""
    body = json.dumps({
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "top_p": 0.9,
    }).encode()
    headers = {"Authorization": "Bearer " + api_key,
               "Content-Type": "application/json",
               "Accept": "application/json"}
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(base_url + "/chat/completions", data=body,
                                 headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read().decode())
    return (data["choices"][0]["message"]["content"] or "").strip()


def _chat(messages, max_tokens=256, temperature=0.2, timeout=25):
    """Low-level call. Tries NIM first, then GLM (OpenRouter) as fallback.

    Returns assistant text or None only if every configured provider fails.
    """
    global _fails
    if not available():
        return None
    providers = []
    if _API_KEY:
        providers.append(("NIM", _BASE_URL, _API_KEY, _MODEL, None))
    if _GLM_KEY:
        providers.append(("GLM", _GLM_BASE_URL, _GLM_KEY, _GLM_MODEL,
                          {"HTTP-Referer": "https://github.com/job-agent",
                           "X-Title": "job-agent"}))
    last_err = None
    for name, base, key, model, extra in providers:
        try:
            out = _post(base, key, model, messages, max_tokens, temperature,
                        timeout, extra_headers=extra)
            _fails = 0
            return out
        except Exception as e:  # noqa: BLE001
            last_err = f"{name}: {str(e)[:60]}"
            continue
    _fails += 1
    print(f"  [llm] all providers failed ({last_err}) — fails={_fails}")
    return None


def answer_question(question, options=None, max_len=280):
    """Grounded answer to a screening question.

    Returns:
      * one of `options` (exact text) when options are provided, else free text
      * None if sensitive, unanswerable, or the LLM is unavailable
    """
    q = (question or "").strip()
    if not q or is_sensitive(q) or not available():
        return None
    key = ("ans", q, tuple(options or ()))
    if key in _cache:
        return _cache[key]

    if options:
        opts = "\n".join(f"- {o}" for o in options if str(o).strip())
        user = (f"Screening question: {q}\n\nChoose the single best option for "
                f"this candidate. Reply with ONLY the exact option text.\n"
                f"Options:\n{opts}")
        sys_extra = "Return exactly one of the provided options, verbatim."
        max_tokens = 40
    else:
        user = (f"Screening question: {q}\n\nAnswer briefly as the candidate "
                f"(first person), truthfully and grounded ONLY in the CV/facts. "
                f"Max 2 sentences. If it asks for years of experience, answer "
                f"with the number. Do not invent employers, dates, or figures.")
        sys_extra = f"Keep answers under {max_len} characters."

    system = (
        "You are helping a real job applicant fill Easy Apply screening "
        "questions. Only state facts supported by the CV/FACTS below. Never "
        "invent salary, notice period, visa, sponsorship, or personal legal "
        "details — if asked, reply exactly 'MANUAL_REVIEW'. Be concise and "
        "professional. " + sys_extra + "\n\n" + _candidate_profile())

    out = _chat([{"role": "system", "content": system},
                 {"role": "user", "content": user}],
                max_tokens=max_tokens if options else 160)
    if not out:
        return None
    out = out.strip().strip('"').strip()
    if "MANUAL_REVIEW" in out.upper() or is_sensitive(out):
        _cache[key] = None
        return None

    if options:
        # Snap the reply to the closest real option.
        low = out.lower()
        match = next((o for o in options if o and o.lower() == low), None)
        if not match:
            match = next((o for o in options if o and (o.lower() in low or low in o.lower())), None)
        out = match  # may be None if the model went off-script
    else:
        out = out[:max_len]
    _cache[key] = out
    return out


def score_match(title, description, extra=""):
    """Semantic 0-100 fit of the candidate to a job. Returns (score, reason) or None."""
    if not available():
        return None
    desc = (description or "")[:3500]
    key = ("score", (title or "")[:80], len(desc))
    if key in _cache:
        return _cache[key]
    system = (
        "You are a technical recruiter scoring how well a candidate fits a job. "
        "Score 0-100 based ONLY on skills/experience overlap. Be realistic. "
        "Reply as compact JSON: {\"score\": <int 0-100>, \"reason\": \"<=12 words\"}."
        "\n\n" + _candidate_profile())
    user = f"JOB TITLE: {title}\n\nJOB DESCRIPTION:\n{desc}\n{extra}"
    out = _chat([{"role": "system", "content": system},
                 {"role": "user", "content": user}],
                max_tokens=60, temperature=0.0)
    if not out:
        return None
    try:
        s = out[out.find("{"):out.rfind("}") + 1]
        d = json.loads(s)
        score = int(max(0, min(100, d.get("score", 0))))
        reason = str(d.get("reason", ""))[:80]
        _cache[key] = (score, reason)
        return score, reason
    except Exception:
        return None
