"""
Networking / security-first, tier-aware, explainable job scorer.

The candidate targets international-remote network / security test-engineering
roles. This scorer models that priority explicitly across seven dimensions
(total 100):

    DOMAIN SCORE (network/domain fit)                       40
    SECURITY FIT (network security testing)                  20
    AUTOMATION FIT (Python, pytest, Selenium, API, CI)       15
    TESTING/SYSTEM FIT (methodology, manual QA, system)      10
    EXPERIENCE/SENIORITY FIT                                  5
    REMOTE/LOCATION FIT (outside India > India > on-site)     5
    OVERALL CAREER FIT                                         5
    ------------------------------------------------------------
    TOTAL                                                    100

Roles are classified into four tiers. Tier 4 is a HARD REJECT.

Public API:
    classify_tier(title, description) -> (tier:int, label:str, multiplier:float)
    score_job(title, description, location="", experience_text="") -> dict
    extract_job_id(url) -> str   (backwards-compat shim)
"""

import re
from typing import List, Optional, Tuple

from utils.dedup import extract_source_job_id

# ---------------------------------------------------------------------------
# Decision thresholds
# ---------------------------------------------------------------------------
AUTO_APPLY_MIN = 80   # P0 + P1 — score >= 80 + strong networking/security
REVIEW_MIN = 70       # P2 — score 70-79
STORE_MIN = 55        # P3 — fallback SDET with network overlap

# ---------------------------------------------------------------------------
# Tier classification
# ---------------------------------------------------------------------------
TIER1_TITLES = [
    "network qa engineer", "network test engineer", "network automation engineer",
    "network validation engineer", "network security test engineer",
    "network security qa", "network protocol test engineer",
    "network systems test engineer", "network infrastructure test engineer",
    "security network test engineer", "network reliability test engineer",
    "network verification engineer", "security validation engineer",
    "cybersecurity test engineer", "security test engineer",
    "network software test engineer",
]
TIER2_TITLES = [
    "sdet", "software engineer in test", "software development engineer in test",
    "qa automation engineer", "test automation engineer",
    "automation test engineer", "python automation engineer",
    "platform test engineer", "system test engineer",
    "integration test engineer", "infrastructure qa", "devops test engineer",
    "cloud qa", "api test engineer",
]
TIER3_TITLES = [
    "qa engineer", "quality engineer", "software test engineer", "qa analyst",
    "test engineer", "manual + automation qa", "manual and automation qa",
    "backend qa",
]
TIER4_TITLES = [
    "frontend developer", "front-end developer", "front end developer",
    "java developer", ".net developer", "dotnet developer", "sap consultant",
    "sap functional consultant", "business analyst", "product manager",
    "data scientist", "ml engineer", "machine learning engineer",
    "android developer", "ios developer", "ui developer", "ux designer",
    "fullstack developer", "full stack developer", "software developer",
]

TIER_LABELS = {
    1: "Network/Security Test",
    2: "SDET/Automation",
    3: "Generic QA",
    4: "Unrelated",
}
# Fraction of the DOMAIN dimension (40 pts) a tier may earn.
TIER_DOMAIN_MULT = {1: 1.0, 2: 0.80, 3: 0.55, 4: 0.0}

TEST_ROLE_TOKENS = ["test", "qa", "quality", "automation", "sdet", "engineer in test"]


def _contains_any(text, phrases):
    for p in phrases:
        if p in text:
            return p
    return None


def classify_tier(title, description=""):
    t = (title or "").lower()
    d = (description or "").lower()

    is_test_titled = any(tok in t for tok in ["test", "sdet", " qa", "qa ", "quality"])

    # Explicit unrelated roles => tier 4 (unless clearly a test-titled role).
    for kw in TIER4_TITLES:
        if kw in t and not is_test_titled:
            return 4, TIER_LABELS[4], TIER_DOMAIN_MULT[4]

    if _contains_any(t, TIER1_TITLES):
        return 1, TIER_LABELS[1], TIER_DOMAIN_MULT[1]

    # Title has networking keywords even if not in TIER1_TITLES list
    NET_TITLE_SIGNALS = [
        "network", "networking", "network platform", "network protocol",
        "l2/l3", "l2 l3", "routing", "switching", "security test",
        "security qa", "security validation", "cybersecurity",
    ]
    if is_test_titled and _contains_any(t, NET_TITLE_SIGNALS):
        return 1, TIER_LABELS[1], TIER_DOMAIN_MULT[1]

    if _contains_any(t, TIER2_TITLES):
        # Upgrade to tier 1 if description has strong networking content
        net_desc_hits = sum(1 for kw in NET_STRONG if kw in d)
        if net_desc_hits >= 3:
            return 1, TIER_LABELS[1], TIER_DOMAIN_MULT[1]
        return 2, TIER_LABELS[2], TIER_DOMAIN_MULT[2]

    if _contains_any(t, TIER3_TITLES):
        # Upgrade to tier 1 if description has strong networking content
        net_desc_hits = sum(1 for kw in NET_STRONG if kw in d)
        if net_desc_hits >= 3:
            return 1, TIER_LABELS[1], TIER_DOMAIN_MULT[1]
        return 3, TIER_LABELS[3], TIER_DOMAIN_MULT[3]

    # No title match: infer from content, else unrelated.
    full = f"{t} {d}"
    if any(tok in full for tok in TEST_ROLE_TOKENS):
        net_desc_hits = sum(1 for kw in NET_STRONG if kw in d)
        if net_desc_hits >= 3:
            return 1, TIER_LABELS[1], TIER_DOMAIN_MULT[1]
        return 3, TIER_LABELS[3], TIER_DOMAIN_MULT[3]
    return 4, TIER_LABELS[4], TIER_DOMAIN_MULT[4]


# ---------------------------------------------------------------------------
# Keyword pools
# ---------------------------------------------------------------------------
NET_STRONG = [
    "tcp/ip", "udp", "dns", "dhcp", "ospf", "bgp", "vlan", "routing", "switching",
    "packet analysis", "wireshark", "network protocol", "network appliance",
    "network security", "firewall", "ips/ids", "ips", "ids", "proxy", "icap",
    "ndr", "netconf", "yang", "snmp", "network controller", "sd-wan", "sase",
    "network telemetry", "traffic generation", "packet replay",
    "linux networking", "network infrastructure",
]
SEC_SIGNALS = [
    "network security", "security testing", "security appliance",
    "firewall testing", "threat detection", "security validation",
    "cybersecurity testing", "security gateway", "ndr", "siem",
    "packet inspection",
]
WEB_UI_MOBILE = ["react", "angular", "vue", "ios testing", "android testing",
                 "mobile testing", "ui automation"]

# Networking fit pools (25 pts).
NETFIT_HIGH = ["tcp/ip", "network protocol", "ospf", "bgp", "pcap", "wireshark",
               "routing", "switching", "firewall", "ips/ids", "ips", "ids",
               "network security", "packet analysis"]
NETFIT_MED = ["vlan", "dhcp", "dns", "linux networking", "snmp", "netconf",
              "yang", "network appliance"]
NETFIT_LOW = ["linux", "rest api", "http/https", "http", "https", "infrastructure",
              "distributed systems"]

# Security fit pools (15 pts).
SECFIT_HIGH = ["network security testing", "security validation", "firewall testing",
               "ips/ids testing", "threat detection", "ndr", "security appliance",
               "network security", "security appliance testing", "security product"]
SECFIT_MED = ["cybersecurity", "security testing", "penetration testing",
              "vulnerability", "siem", "security qa", "security verification"]
SECFIT_LOW = ["security", "authentication", "encryption"]

# Automation fit pools (10 pts).
AUTO_PYTHON = ["python"]
AUTO_TESTFRAME = ["pytest", "unittest"]
AUTO_SELENIUM = ["selenium", "api automation", "rest assured", "postman"]
AUTO_CICD = ["jenkins", "github actions", "gitlab ci", "ci/cd"]
AUTO_DOCKER = ["docker", "container", "kubernetes"]

OUTSIDE_INDIA = ["usa", "us-based", "united states", "uk", "united kingdom",
                 "canada", "germany", "netherlands", "ireland", "sweden",
                 "singapore", "australia", "uae", "europe", "global",
                 "worldwide", "international", "anywhere"]

CANDIDATE_SKILLS = [
    "python", "pytest", "unittest", "selenium", "rest api", "api automation",
    "linux", "redis", "sql", "git", "ci/cd", "pyats", "wireshark", "docker",
    "tcpdump", "pcap", "networking", "tcp/ip", "security testing", "firewall",
    "bgp", "ospf", "snmp", "netconf",
]
UNRELATED_SKILLS = ["java", ".net", "c#", "spring boot", "hibernate", "angular",
                    "react", "android", "kotlin", "swift", "php", "vue"]


def _matches(text, keywords):
    out = []
    for kw in keywords:
        if re.search(r"[^a-z0-9]", kw) or len(kw) > 12:
            if kw in text:
                out.append(kw)
        elif re.search(r"(?<![a-z0-9])" + re.escape(kw) + r"(?![a-z0-9])", text):
            out.append(kw)
    return out


# ---------------------------------------------------------------------------
# Experience (junior hard-reject only)
# ---------------------------------------------------------------------------
JUNIOR_PATTERNS = [r"\b0\s*[-to]{1,3}\s*1\s*year", r"\bfresher", r"\bintern",
                   r"\btrainee", r"\bgraduate program"]


def _is_junior(text):
    return any(re.search(p, text) for p in JUNIOR_PATTERNS)


# ---------------------------------------------------------------------------
# Dimension scorers
# ---------------------------------------------------------------------------
def _domain_score(text, tier, mult):
    """DOMAIN dimension (max 40). Networking/security signal, tier-gated."""
    net_hits = _matches(text, NET_STRONG)
    sec_hits = _matches(text, SEC_SIGNALS)
    matched = sorted(set(net_hits + sec_hits))

    raw = 0
    raw += min(40, len(net_hits) * 10)        # strong networking: +10 each
    raw += min(15, len(sec_hits) * 5)         # security: +5 each
    raw = min(40, raw)

    # Pure web/UI/mobile with zero networking signal => cap at 10.
    web_hits = _matches(text, WEB_UI_MOBILE)
    if web_hits and not net_hits:
        raw = min(raw, 10)

    # Tier gate: a tier's max achievable domain share.
    capped = int(round(min(raw, 40 * mult)))
    # Give adjacent/generic tiers a small floor so they are not zeroed out
    # purely for lacking network keywords (their tier still qualifies them).
    if tier in (2, 3):
        floor = int(round(40 * mult * 0.5))
        if capped < floor:
            capped = floor
    return capped, matched


def _pool_points(text, pools_pts):
    """pools_pts: list of (points_each, keyword_list). Returns (score, matched)."""
    total = 0
    matched = []
    for pts, kws in pools_pts:
        hits = _matches(text, kws)
        if hits:
            total += pts * len(hits)
            matched.extend(hits)
    return total, sorted(set(matched))


def _networking_fit(text):
    total, matched = _pool_points(text, [
        (8, NETFIT_HIGH), (4, NETFIT_MED), (2, NETFIT_LOW),
    ])
    return min(25, total), matched


def _security_fit(text):
    total, matched = _pool_points(text, [
        (5, SECFIT_HIGH), (3, SECFIT_MED), (1, SECFIT_LOW),
    ])
    return min(20, total), matched


def _automation_fit(text):
    matched = []
    score = 0
    if _matches(text, AUTO_PYTHON):
        score += 4
        matched.append("python")
    if _matches(text, AUTO_TESTFRAME):
        score += 3
        matched.extend(_matches(text, AUTO_TESTFRAME))
    if _matches(text, AUTO_SELENIUM):
        score += 3
        matched.extend(_matches(text, AUTO_SELENIUM))
    if _matches(text, AUTO_CICD):
        score += 3
        matched.extend(_matches(text, AUTO_CICD))
    if _matches(text, AUTO_DOCKER):
        score += 2
        matched.extend(_matches(text, AUTO_DOCKER))
    return min(15, score), sorted(set(matched))


def _geography(text):
    is_remote = "remote" in text
    is_hybrid = "hybrid" in text
    outside = bool(_matches(text, OUTSIDE_INDIA))
    in_india = ("india" in text or "bengaluru" in text or "bangalore" in text
                or "gurgaon" in text or "noida" in text or "pune" in text
                or "hyderabad" in text or "chennai" in text or "mumbai" in text)
    if is_remote and outside:
        return "outside_india_remote"
    if is_remote and in_india:
        return "india_remote"
    if is_remote:
        return "remote_unclear"
    if is_hybrid and outside:
        return "hybrid_outside_india"
    if is_hybrid and in_india:
        return "hybrid_india"
    if is_hybrid:
        return "hybrid"
    if outside:
        return "onsite_outside_india"
    if in_india:
        return "onsite_india"
    return "unknown"


GEO_POINTS = {
    "outside_india_remote": 5,
    "india_remote": 4,
    "remote_unclear": 3,
    "hybrid_outside_india": 3,
    "hybrid_india": 2,
    "hybrid": 2,
    "onsite_outside_india": 2,
    "onsite_india": 1,
    "unknown": 2,
}


def _location_fit(text):
    geo = _geography(text)
    return min(5, GEO_POINTS.get(geo, 2)), geo


# Testing/system fit (max 10) — manual QA is acceptable, never penalised
_TEST_SYS_TERMS = [
    "manual testing", "regression testing", "functional testing",
    "integration testing", "system testing", "exploratory testing",
    "end-to-end testing", "acceptance testing", "test planning",
    "test strategy", "test cases", "defect management", "bug reporting",
    "verification & testing", "product verification", "product testing",
    "validation testing", "network testing", "protocol testing",
    "platform testing", "hardware testing", "performance testing",
]


def _testing_system_fit(text):
    hits = _matches(text, _TEST_SYS_TERMS)
    score = min(10, len(hits) * 2)
    return score, sorted(set(hits))


# Experience/seniority fit (max 5)
def _experience_fit(text, tier):
    if _is_junior(text):
        return 0, ["junior/fresher — mismatch"]
    # Mid-level/senior signals
    senior_hits = _matches(text, [
        "senior", "lead", "staff", "principal", "5 years", "6 years", "7 years",
        "4+ years", "5+ years", "3+ years", "mid-level", "mid level",
    ])
    mid_hits = _matches(text, ["2 years", "3 years", "2+ years", "intermediate"])
    if senior_hits:
        return 5, senior_hits[:2]
    if mid_hits:
        return 3, mid_hits[:2]
    return 4, ["experience level not specified"]  # assume compatible


# Overall career fit (max 5) — reward strong networking/security tier alignment
def _career_fit(tier, domain_sc, sec_sc):
    if tier == 1 and domain_sc >= 20:
        return 5
    if tier == 1 and domain_sc >= 10:
        return 4
    if tier == 2 and domain_sc >= 15:
        return 3
    if tier == 2:
        return 2
    if tier == 3:
        return 1
    return 0


# ---------------------------------------------------------------------------
# Main entry
# ---------------------------------------------------------------------------
def score_job(title, description, location="", experience_text=""):
    title = title or ""
    description = description or ""
    location = location or ""
    experience_text = experience_text or ""

    text = f"{title}\n{description}\n{location}\n{experience_text}".lower()
    tier, tier_label, mult = classify_tier(title, description)

    rejection_reasons = []
    is_junior = _is_junior(text)

    # --- dimensions (7, total = 100) ---
    domain_sc, domain_matched = _domain_score(text, tier, mult)
    sec_sc, sec_matched = _security_fit(text)
    auto_sc, auto_matched = _automation_fit(text)
    test_sc, test_matched = _testing_system_fit(text)
    exp_sc, exp_matched = _experience_fit(text, tier)
    loc_sc, geography = _location_fit(text)
    career_sc = _career_fit(tier, domain_sc, sec_sc)
    # networking_fit kept for backwards-compat alias only
    net_sc, net_matched = _networking_fit(text)

    dimensions = {
        "domain_score":        {"score": domain_sc, "max": 40, "matched": domain_matched},
        "security_fit":        {"score": sec_sc,    "max": 20, "matched": sec_matched},
        "automation_fit":      {"score": auto_sc,   "max": 15, "matched": auto_matched},
        "testing_system_fit":  {"score": test_sc,   "max": 10, "matched": test_matched},
        "experience_fit":      {"score": exp_sc,    "max": 5,  "matched": exp_matched},
        "location_fit":        {"score": loc_sc,    "max": 5,  "matched": [geography]},
        "career_fit":          {"score": career_sc, "max": 5,  "matched": [tier_label]},
    }

    total = sum(d["score"] for d in dimensions.values())
    total = int(min(100, max(0, total)))

    # network_security_fit alias = domain + security (primary differentiators)
    network_security_fit = domain_sc + sec_sc

    # --- hard-reject gates ---
    if tier == 4:
        rejection_reasons.append("tier4_unrelated_role")
    if is_junior:
        rejection_reasons.append("junior_or_0_1_year")
    if not any(tok in text for tok in TEST_ROLE_TOKENS):
        rejection_reasons.append("no_test_qa_terms")

    # --- priority label (networking/security domain must dominate) ---
    if rejection_reasons or total < 45:
        priority = "REJECT"
    elif total >= 88 and domain_sc >= 25 and loc_sc >= 4:
        priority = "P0"   # Dream: outside India remote + strong network domain
    elif total >= 80 and (domain_sc >= 20 or sec_sc >= 10):
        priority = "P1"   # Excellent: strong network/security match
    elif total >= 70 and (domain_sc >= 15 or sec_sc >= 6):
        priority = "P2"   # Good: network/security QA, manual+auto mix acceptable
    elif total >= 55:
        priority = "P3"   # Fallback: SDET/QA with some network overlap
    elif total >= 45:
        priority = "P4"   # Low priority
    else:
        priority = "REJECT"

    # --- eligibility + apply decision ---
    if rejection_reasons:
        total = 0
        eligibility, apply_decision, priority = "HARD_REJECT", "REJECT", "REJECT"
    elif total >= AUTO_APPLY_MIN:
        eligibility, apply_decision = "ELIGIBLE", "AUTO_APPLY"
    elif total >= REVIEW_MIN:
        eligibility, apply_decision = "REVIEW", "REVIEW"
    elif total >= STORE_MIN:
        eligibility, apply_decision = "LOW_SCORE", "STORE"
    else:
        eligibility, apply_decision = "LOW_SCORE", "REJECT"

    # --- skills reporting ---
    matched_skills = sorted({k for k in CANDIDATE_SKILLS if _matches(text, [k])})
    unrelated_mentioned = sorted({k for k in UNRELATED_SKILLS if _matches(text, [k])})
    transferable = []
    if domain_matched and (sec_matched or "security" in text):
        transferable.append("network testing maps to security testing")
    if "pyats" in text or domain_matched:
        transferable.append("network protocol testing experience applies")

    match_reasons = [
        f"{name}: {d['score']}/{d['max']}"
        + (f" ({', '.join(str(m) for m in d['matched'][:4])})"
           if d["matched"] and d["matched"][0] else "")
        for name, d in sorted(dimensions.items(), key=lambda kv: kv[1]["score"],
                              reverse=True)
        if d["score"] > 0
    ]

    why_fits = ""
    why_not_fits = ""
    if eligibility != "HARD_REJECT":
        why_fits = (
            f"Tier {tier} {tier_label} role; domain {domain_sc}/40, "
            f"security {sec_sc}/20, automation {auto_sc}/15, "
            f"testing {test_sc}/10, location {loc_sc}/5 ({geography})."
        )
        if unrelated_mentioned:
            why_not_fits = (
                f"Mentions {', '.join(unrelated_mentioned)} (unrelated to profile) — "
                f"treated as nice-to-have, not a blocker."
            )
    else:
        why_not_fits = "; ".join(rejection_reasons)

    return {
        "total": total,
        "tier": tier,
        "tier_label": tier_label,
        "priority": priority,
        "eligibility": eligibility,
        "apply_decision": apply_decision,
        "dimensions": dimensions,
        "matched_skills": matched_skills,
        "missing_skills": unrelated_mentioned,
        "transferable_skills": transferable,
        "why_fits": why_fits,
        "why_not_fits": why_not_fits,
        "rejection_reasons": rejection_reasons,
        # ---- backwards-compat aliases (consumed by scrapers / db) ----
        "decision": apply_decision,
        "skills": matched_skills,
        "match_reasons": match_reasons,
        "automation_fit": auto_sc,
        "network_security_fit": network_security_fit,
        "domain_score": domain_sc,
        "geography": geography,
    }


def extract_job_id(url):
    """Deprecated shim — prefer utils.dedup.extract_source_job_id."""
    return extract_source_job_id(url)
