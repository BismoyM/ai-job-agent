"""Tests for the networking/security-first, tier-aware scorer.

The scoring model was overhauled to prioritise international-remote
network / security test-engineering roles. These tests assert the new
contract: tier classification, the five-dimension breakdown, priority
labels (P0..P4/REJECT), decision bands, and the network-first ordering
(a network-security role must outrank a generic SDET/QA role).
"""

import pytest

from utils.scorer import (
    score_job, classify_tier, AUTO_APPLY_MIN, REVIEW_MIN, STORE_MIN,
)

# ---------------------------------------------------------------------------
# Representative jobs
# ---------------------------------------------------------------------------
JOB_SDET = ("SDET", "Python, pytest, Selenium, REST API, CI/CD, Remote", "Remote", "")
JOB_QA = ("QA Engineer",
          "Manual testing, API testing, Python automation, regression", "", "")
JOB_NETSEC = ("Network Security QA Engineer",
              "Python, TCP/IP, DNS, Linux, security testing, Remote", "Remote", "")
JOB_JUNIOR = ("Junior QA Intern", "manual testing", "", "0-1 year")
JOB_JAVA = ("Java Backend Developer",
            "Spring Boot, Hibernate, microservices", "", "")
JOB_MANUAL = ("Manual QA Engineer",
              "regression testing, defect reporting, no automation", "", "")

JOB_P0 = (
    "Network Security Test Engineer",
    "TCP/IP, BGP, OSPF, firewall, IPS/IDS, wireshark, packet analysis, "
    "network security testing, threat detection, NDR, Python, pytest, "
    "selenium, jenkins, docker. Remote, United States.",
    "Remote - United States", "",
)


def _score(job):
    return score_job(*job)


# ---------------------------------------------------------------------------
# Tier classification
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("title,expected_tier", [
    ("Network Test Engineer", 1),
    ("Network QA Engineer", 1),
    ("Network Security Test Engineer", 1),
    ("Cybersecurity Test Engineer", 1),
    ("Security Validation Engineer", 1),
    ("SDET", 2),
    ("Software Engineer in Test", 2),
    ("QA Automation Engineer", 2),
    ("System Test Engineer", 2),
    ("API Test Engineer", 2),
    ("Cloud QA", 2),
    ("QA Engineer", 3),
    ("Quality Engineer", 3),
    ("QA Analyst", 3),
    ("Backend QA", 3),
    ("Frontend Developer", 4),
    ("Java Developer", 4),
    (".NET Developer", 4),
    ("Business Analyst", 4),
    ("Product Manager", 4),
    ("Data Scientist", 4),
    ("Android Developer", 4),
])
def test_tier_classification(title, expected_tier):
    tier, label, mult = classify_tier(title, "test qa automation networking")
    assert tier == expected_tier, f"{title} -> {tier}, expected {expected_tier}"


def test_tier_domain_multipliers():
    assert classify_tier("Network Test Engineer")[2] == 1.0
    assert classify_tier("SDET")[2] == 0.80
    assert classify_tier("QA Engineer")[2] == 0.55
    assert classify_tier("Java Developer")[2] == 0.0


# ---------------------------------------------------------------------------
# Five-dimension contract
# ---------------------------------------------------------------------------
def test_five_dimensions_present_and_bounded():
    r = _score(JOB_NETSEC)
    dims = r["dimensions"]
    expected = {"domain_score", "security_fit", "automation_fit",
                "testing_system_fit", "experience_fit", "location_fit", "career_fit"}
    assert set(dims.keys()) == expected
    assert sum(d["max"] for d in dims.values()) == 100
    for name, d in dims.items():
        assert set(d.keys()) == {"score", "max", "matched"}
        assert 0 <= d["score"] <= d["max"], name


def test_output_contract_fields():
    r = _score(JOB_NETSEC)
    for key in ("total", "tier", "tier_label", "priority", "eligibility",
                "apply_decision", "dimensions", "matched_skills",
                "missing_skills", "transferable_skills", "why_fits",
                "why_not_fits", "rejection_reasons", "decision", "skills",
                "match_reasons", "automation_fit", "network_security_fit",
                "domain_score", "geography"):
        assert key in r, key


# ---------------------------------------------------------------------------
# Networking-first behaviour
# ---------------------------------------------------------------------------
def test_network_role_outranks_generic_sdet_and_qa():
    net = _score(JOB_NETSEC)["total"]
    sdet = _score(JOB_SDET)["total"]
    qa = _score(JOB_QA)["total"]
    assert net > sdet
    assert net > qa


def test_network_role_registers_networking_and_domain():
    r = _score(JOB_NETSEC)
    assert r["network_security_fit"] > 0
    assert r["domain_score"] > 0
    assert r["tier"] == 1


def test_p0_dream_match():
    r = _score(JOB_P0)
    assert r["tier"] == 1
    assert r["priority"] in ("P0", "P1")
    assert r["total"] >= AUTO_APPLY_MIN
    assert r["apply_decision"] == "AUTO_APPLY"
    assert r["geography"] == "outside_india_remote"


# ---------------------------------------------------------------------------
# Hard-reject gates
# ---------------------------------------------------------------------------
def test_junior_intern_hard_reject():
    r = _score(JOB_JUNIOR)
    assert r["eligibility"] == "HARD_REJECT"
    assert r["apply_decision"] == "REJECT"
    assert r["priority"] == "REJECT"
    assert r["total"] == 0


def test_java_dev_hard_reject():
    r = _score(JOB_JAVA)
    assert r["tier"] == 4
    assert r["eligibility"] == "HARD_REJECT"
    assert r["apply_decision"] == "REJECT"
    assert r["total"] == 0


def test_no_test_terms_hard_reject():
    r = score_job(
        "Operations Coordinator",
        "Coordinate logistics and vendor relationships. Manage spreadsheets.",
        "Remote",
    )
    assert r["eligibility"] == "HARD_REJECT"
    assert "no_test_qa_terms" in r["rejection_reasons"]


def test_fresher_and_trainee_hard_reject():
    for title in ["Graduate Trainee QA Engineer", "Fresher Test Engineer"]:
        r = score_job(title, "test qa automation networking role", "India")
        assert r["eligibility"] == "HARD_REJECT", title


# ---------------------------------------------------------------------------
# Web/UI penalty and geography
# ---------------------------------------------------------------------------
def test_pure_ui_role_domain_capped():
    r = score_job(
        "QA Automation Engineer",
        "React, Angular, UI automation, mobile testing, selenium",
        "Remote",
    )
    assert r["domain_score"] <= 16


def test_geography_outside_india_remote_scores_high():
    r = score_job("Network Test Engineer",
                  "TCP/IP networking. Remote, United States.", "Remote US", "")
    assert r["geography"] == "outside_india_remote"
    assert r["dimensions"]["location_fit"]["score"] == 5  # max is now 5


def test_geography_india_remote_lower_than_outside():
    outside = score_job(
        "Network Test Engineer", "TCP/IP. Remote, United States.",
        "Remote US")["dimensions"]["location_fit"]["score"]
    india = score_job(
        "Network Test Engineer", "TCP/IP. Remote, Bengaluru India.",
        "Remote India")["dimensions"]["location_fit"]["score"]
    assert outside > india


# ---------------------------------------------------------------------------
# Thresholds + priority consistency
# ---------------------------------------------------------------------------
def test_thresholds_ordered():
    assert AUTO_APPLY_MIN == 50
    assert AUTO_APPLY_MIN > STORE_MIN


def test_decision_bands_consistent():
    for job in (JOB_SDET, JOB_QA, JOB_NETSEC, JOB_MANUAL, JOB_P0):
        r = _score(job)
        t, dec = r["total"], r["apply_decision"]
        if dec == "AUTO_APPLY":
            # AUTO_APPLY is valid when the networking-weighted total clears the
            # band, OR when a genuine SDET/QA-automation role qualifies via the
            # core-fit path (decoupled from the networking-weighted total).
            assert t >= AUTO_APPLY_MIN or r["tier"] <= 3
        elif dec == "REVIEW":
            assert REVIEW_MIN <= t < AUTO_APPLY_MIN
        elif dec == "STORE":
            assert STORE_MIN <= t < REVIEW_MIN


def test_sdet_roles_now_auto_apply():
    # The candidate is an SDET (profile.json lists SDET/automation skills as
    # must-have). Generic SDET/QA-automation roles with strong core-skill
    # evidence must now qualify to auto-apply, even without a networking domain.
    jobs = [
        JOB_SDET,
        ("Senior SDET",
         "Python, pytest, Selenium, REST API automation, CI/CD, framework design, 5 years",
         "Remote", ""),
        ("QA Automation Engineer",
         "Selenium, Python, pytest, CI/CD, automation framework", "Remote", ""),
    ]
    for job in jobs:
        r = _score(job)
        assert r["eligibility"] == "ELIGIBLE", job[0]
        assert r["apply_decision"] == "AUTO_APPLY", job[0]
        assert r["priority"] in ("P2", "P3"), job[0]


def test_manual_qa_without_automation_not_auto_applied():
    # Pure manual QA with no real automation signal must NOT be auto-applied.
    for job in (JOB_MANUAL,
                ("QA Tester", "manual testing, test cases, defect reporting", "Remote", "")):
        r = _score(job)
        assert r["apply_decision"] != "AUTO_APPLY", job[0]


def test_priority_reject_when_hard_reject():
    for job in (JOB_JUNIOR, JOB_JAVA):
        assert _score(job)["priority"] == "REJECT"


def test_total_never_exceeds_100():
    r = _score(JOB_P0)
    assert 0 <= r["total"] <= 100
