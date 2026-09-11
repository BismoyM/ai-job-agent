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
AUTO_APPLY_MIN = 50   # lowered — apply to any job scoring 50%+
REVIEW_MIN = 70       # P2 — score 70-79
STORE_MIN = 40        # P3 — fallback SDET with network overlap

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

# Negation prefixes — lines starting with these are stripped before keyword matching
_NEGATION_PREFIXES = ("no ", "not ", "without ", "no-", "non-")


def _strip_negated(text):
    """Remove sentences/clauses that explicitly negate the keyword (e.g. 'No network protocol')."""
    import re
    # Remove clauses like "no network ...", "not network ...", "without network ..."
    text = re.sub(r'\bno\s+network\b[^.;,\n]*', ' ', text, flags=re.IGNORECASE)
    text = re.sub(r'\bnot\s+network\b[^.;,\n]*', ' ', text, flags=re.IGNORECASE)
    text = re.sub(r'\bwithout\s+network\b[^.;,\n]*', ' ', text, flags=re.IGNORECASE)
    return text


def _contains_any(text, phrases):
    for p in phrases:
        if p in text:
            return p
    return None


def classify_tier(title, description=""):
    t = (title or "").lower()
    d = _strip_negated((description or "").lower())

    is_test_titled = any(tok in t for tok in ["test", "sdet", " qa", "qa ", "quality"])

    # Explicit unrelated roles => tier 4 (unless clearly a test-titled role).
    for kw in TIER4_TITLES:
        if kw in t and not is_test_titled:
            return 4, TIER_LABELS[4], TIER_DOMAIN_MULT[4]

    if _contains_any(t, TIER1_TITLES):
        return 1, TIER_LABELS[1], TIER_DOMAIN_MULT[1]

    # Title has networking keywords even if not in TIER1_TITLES list.
    # "security qa"/"security test" alone is NOT enough — could be web app security.
    # Must have network-specific signal in title OR description upgrade.
    NET_TITLE_SIGNALS = [
        "network", "networking", "network platform", "network protocol",
        "l2/l3", "l2 l3", "routing", "switching",
        "security test", "security qa", "security validation", "cybersecurity",
    ]
    WEBAPPSEC_SIGNALS = [
        "owasp", "appsec", "web application security", "web app security",
        "sql injection", "xss", "burp suite", "penetration test",
        "vulnerability scan",
    ]
    if is_test_titled and _contains_any(t, NET_TITLE_SIGNALS):
        # Demote back to Tier 2 if clearly a web/app security role, not network
        is_network_sec = _contains_any(t, ["network", "networking", "routing", "switching", "l2", "l3"])
        has_webappsec = any(kw in d for kw in WEBAPPSEC_SIGNALS)
        no_network_in_desc = not any(kw in d for kw in ["routing", "switching", "firewall test", "network protocol test", "bgp", "ospf", "packet"])
        if not is_network_sec and has_webappsec and no_network_in_desc:
            pass  # fall through to tier 2/3 classification below
        else:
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

    # Bare networking role titles (no "test"/"qa") — get tier 2 for JD enrichment.
    # Without a JD we can't confirm relevance; with one, they can upgrade to tier 1.
    NET_BARE_TITLES = [
        "network automation", "network engineer", "network developer",
        "network software engineer", "network platform engineer",
        "network infrastructure engineer", "network reliability engineer",
        "network systems engineer", "network operations engineer",
        "security engineer", "security automation", "network architect",
    ]
    if not is_test_titled and _contains_any(t, NET_BARE_TITLES):
        net_desc_hits = sum(1 for kw in NET_STRONG if kw in d)
        if net_desc_hits >= 3:
            return 1, TIER_LABELS[1], TIER_DOMAIN_MULT[1]
        return 2, TIER_LABELS[2], TIER_DOMAIN_MULT[2]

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
    # protocol keywords
    "ethernet", "arp", "icmp", "stp", "rstp", "mpls", "gre", "ipsec",
    "802.1q", "802.1x", "lldp", "lacp", "spanning tree",
    "l2", "l3", "layer 2", "layer 3", "data plane", "control plane",
    "network stack", "socket programming", "raw socket",
    "packet capture", "tcpdump", "pcap", "ixia", "spirent", "trex",
    "network emulation", "network simulation",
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
    """DOMAIN dimension (max 40). Measures ROLE RELEVANCE, not keyword count.

    Three evidence tiers:
    HIGH (15 pts each, max 30): role explicitly tests/validates network platforms,
        protocols are core responsibility, packet/traffic analysis is the job.
    MED (5 pts each, max 20): protocols listed as required skills, network product
        is the subject under test.
    LOW (2 pts each, max 8): networking mentioned as context, general infra refs.

    Total capped at 40. Tier gate applied after. Web/UI signal with no networking
    caps at 10 to prevent UI SDET inflating via infra keywords.
    """
    # HIGH evidence — role responsibility phrases (must be networking-specific)
    HIGH_EVIDENCE = [
        # Core network test/validation responsibilities
        "network platform", "routing platform", "switching platform",
        "network appliance testing", "network device testing",
        "network protocol test", "network protocol validation", "network validation",
        "packet analysis", "traffic analysis", "packet capture",
        "network security testing", "firewall testing",
        "network automation", "network test automation",
        "routing and switching", "routing & switching",
        "data center networking", "data center network",
        "network infrastructure testing", "network infrastructure validation",
        "network emulation", "network simulation",
        "traffic generation", "packet replay",
        "spirent", "ixia", "trex", "tcpdump", "pcap",
        # Strong protocol signals
        "ospf", "bgp", "mpls", "ipsec", "vxlan", "evpn",
        "l2/l3", "l2 l3", "layer 2 and layer 3",
        "netconf", "yang", "restconf",
        "sd-wan", "sase", "ndr",
    ]
    # MED evidence — protocols/tools listed as required skills
    MED_EVIDENCE = [
        "tcp/ip", "tcp ip", "udp", "icmp", "arp", "vlan", "stp", "rstp",
        "spanning tree", "lldp", "lacp", "802.1q", "802.1x",
        "wireshark", "network protocol", "network appliance",
        "network security", "firewall", "ips/ids", "ips", "ids",
        "proxy", "icap", "snmp", "dhcp", "dns",
        "network controller", "network telemetry",
        "linux networking", "network infrastructure",
        "routing", "switching",
        "packet inspection", "network stack",
    ]
    # LOW evidence — networking as context, weak signals
    LOW_EVIDENCE = [
        "networking", "network", "infrastructure",
        "distributed systems", "cloud networking",
        "ethernet", "socket", "http/https",
    ]

    high_hits = _matches(text, HIGH_EVIDENCE)
    med_hits  = _matches(text, MED_EVIDENCE)
    low_hits  = _matches(text, LOW_EVIDENCE)

    # Points: HIGH is weighted by role-relevance, not count
    # First HIGH hit is worth most; diminishing returns after 2
    high_score = 0
    if len(high_hits) >= 1: high_score += 15
    if len(high_hits) >= 2: high_score += 10
    if len(high_hits) >= 3: high_score +=  8
    if len(high_hits) >= 5: high_score +=  5
    high_score = min(30, high_score)

    med_score = min(15, len(med_hits) * 3)
    low_score = min(5,  len(low_hits) * 1)

    raw = min(40, high_score + med_score + low_score)

    # Pure web/UI/mobile with no HIGH/MED networking evidence => cap at 8
    web_hits = _matches(text, WEB_UI_MOBILE)
    if web_hits and not high_hits and not med_hits:
        raw = min(raw, 8)

    # Tier gate: tier 1 gets full, tier 2 gets 80%, tier 3 gets 55%, tier 4 = 0
    capped = int(round(min(raw, 40 * mult)))

    matched = sorted(set(high_hits + med_hits))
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


# Core SDET / QA-automation fit (max 20) — evidence of the candidate's must-have
# skills (Python, test frameworks, UI + API automation, CI/CD, framework design).
# This is deliberately NOT one of the seven scoring dimensions: the
# networking-weighted `total` is left unchanged so network/security roles keep
# outranking generic SDET/QA. It is a separate signal used only in the decision
# branches so that genuine SDET/QA-automation roles (the candidate's actual
# profile) qualify to auto-apply on their own merits. Only real test roles earn
# it — the tier / test-term / seniority guards live in `score_job`.
def _core_sdet_fit(text, tier, is_junior):
    if tier >= 4 or is_junior:
        return 0, []
    score = 0
    matched = []
    if _matches(text, ["python"]):
        score += 4
        matched.append("python")
    elif _matches(text, ["java", "c#", "javascript", "typescript", "golang"]):
        score += 2
        matched.append("programming")
    tf = _matches(text, ["pytest", "unittest", "testng", "junit", "robot framework",
                         "nunit", "mocha", "jest", "cucumber"])
    if tf:
        score += 4
        matched.extend(tf[:2])
    ui = _matches(text, ["selenium", "playwright", "cypress", "appium", "webdriver"])
    if ui:
        score += 3
        matched.extend(ui[:2])
    api = _matches(text, ["rest assured", "restassured", "postman", "api automation",
                          "api testing", "rest api", "graphql"])
    if api:
        score += 3
        matched.extend(api[:2])
    if _matches(text, ["ci/cd", "cicd", "jenkins", "gitlab ci", "github actions", "circleci"]):
        score += 2
        matched.append("ci/cd")
    if _matches(text, ["sdet", "test framework", "automation framework",
                       "test automation framework", "framework design"]):
        score += 3
        matched.append("sdet/framework")
    if _matches(text, ["docker", "kubernetes", "aws", "azure", "gcp"]):
        score += 1
        matched.append("cloud/containers")
    return min(20, score), sorted(set(matched))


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
    "validation testing", "network testing", "platform testing",
    "hardware testing", "performance testing",
    # Network-specific validation (not in domain scoring)
    "protocol testing", "protocol validation", "network validation",
    "platform validation", "device validation",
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
    text = _strip_negated(text)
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
    # Core SDET/QA-automation signal (not a scoring dimension — see _core_sdet_fit).
    core_sc, core_matched = _core_sdet_fit(text, tier, is_junior)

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
    # Waive no_test_qa_terms for strong network/automation domain roles.
    # "Network Automation Engineer" / "Network Engineer" JDs often say "automate",
    # "validate", "verify" without the exact tokens — but domain evidence is strong.
    _has_test_terms = any(tok in text for tok in TEST_ROLE_TOKENS)
    _strong_domain = domain_sc >= 20 or (tier <= 2 and domain_sc >= 10)
    _has_validate = any(tok in text for tok in ["validate", "verify", "validation", "automate", "automation"])
    if not _has_test_terms and not (_strong_domain and _has_validate):
        rejection_reasons.append("no_test_qa_terms")

    # Core SDET/QA-automation eligibility: a genuine test/SDET/automation role
    # (tier<=3, not junior, real test terms) backed by strong core-skill evidence
    # qualifies to auto-apply on its own merits. Networking/security stays the
    # primary ranking signal (higher `total`/priority) but is no longer a hard
    # gate — this aligns the scorer with profile.json (SDET skills are must-have,
    # networking is nice-to-have).
    _is_core_sdet = (
        not rejection_reasons
        and not is_junior
        and _has_test_terms
        and ((tier <= 2 and core_sc >= 10) or (tier == 3 and core_sc >= 13))
    )

    # --- priority label ---
    # Networking/security domain score is the PRIMARY signal.
    # A strong network test role (no security) must rank above generic SDET.
    # P0: outside-India remote + strong networking domain
    # P1: strong networking domain (security optional bonus)
    # P2: good networking/security with manual+auto mix
    # P3: SDET/QA with meaningful network overlap
    # P4: generic QA/SDET, low network relevance
    if rejection_reasons or (total < 25 and not _is_core_sdet):
        priority = "REJECT"
    elif tier == 1 and domain_sc == 40 and loc_sc >= 5:
        priority = "P0"   # Perfect domain + outside India remote = highest priority
    elif total >= 75 and domain_sc >= 30:
        priority = "P0"   # Very high score with strong networking domain
    elif total >= 65 and domain_sc >= 25:
        priority = "P1"   # Strong networking domain (security is bonus, not required)
    elif total >= 60 and (domain_sc >= 20 or sec_sc >= 10):
        priority = "P2"   # Good: solid networking or security QA
    elif _is_core_sdet:
        priority = "P2" if core_sc >= 14 else "P3"   # Strong SDET/QA-automation match
    elif total >= 55:
        priority = "P3"   # Fallback: some network overlap
    elif total >= 45:
        priority = "P4"
    else:
        priority = "REJECT"

    # --- eligibility + apply decision ---
    # Domain is the PRIMARY qualifier. A perfect Tier 1 domain score (40/40)
    # is sufficient to auto-apply regardless of security/automation gap.
    # This avoids penalising pure network test roles that aren't security-focused.
    if rejection_reasons:
        total = 0
        eligibility, apply_decision, priority = "HARD_REJECT", "REJECT", "REJECT"
    elif tier == 1 and domain_sc >= 35 and loc_sc >= 3:
        eligibility, apply_decision = "ELIGIBLE", "AUTO_APPLY"
    elif tier == 1 and domain_sc >= 35 and loc_sc >= 1:
        eligibility, apply_decision = "ELIGIBLE", "AUTO_APPLY"
    elif _is_core_sdet:
        # Genuine SDET/QA-automation role — apply on core-skill merit even when the
        # networking-weighted `total` is low (candidate's profile is SDET-first).
        eligibility, apply_decision = "ELIGIBLE", "AUTO_APPLY"
    elif total >= AUTO_APPLY_MIN:
        # 50%+ match → auto-apply (domain check removed to widen net)
        eligibility, apply_decision = "ELIGIBLE", "AUTO_APPLY"
    elif total >= REVIEW_MIN and domain_sc >= 10:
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
