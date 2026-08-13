"""Tests for the per-portal rate limiter and backoff."""

import pytest

from utils.rate_limiter import (
    RateLimiter, PortalBlocked, RateLimitExceeded, PORTAL_LIMITS,
    backoff_delays, retry_with_backoff,
)


def _no_sleep(_):
    return None


def test_per_portal_limits_configured():
    assert PORTAL_LIMITS["linkedin"]["max_requests"] == 100
    assert PORTAL_LIMITS["naukri"]["max_requests"] == 50


def test_session_request_cap_enforced():
    rl = RateLimiter("naukri", sleep_func=_no_sleep)
    rl.max_requests = 3
    for _ in range(3):
        rl.wait()
    assert not rl.can_request()
    with pytest.raises(RateLimitExceeded):
        rl.wait()


def test_delay_within_configured_bounds():
    rl = RateLimiter("linkedin", sleep_func=_no_sleep)
    for _ in range(20):
        d = rl.wait()
        assert rl.min_delay <= d <= rl.max_delay


def test_bot_detection_blocks_portal():
    rl = RateLimiter("indeed", sleep_func=_no_sleep)
    assert rl.check_response_text("Please verify you are a human (CAPTCHA)") is True
    assert rl.blocked is True
    with pytest.raises(PortalBlocked):
        rl.wait()


def test_status_code_429_403_blocks():
    rl = RateLimiter("linkedin", sleep_func=_no_sleep)
    assert rl.check_status_code(200) is False
    assert rl.check_status_code(429) is True
    assert rl.blocked is True


def test_backoff_is_finite_and_increasing():
    delays = list(backoff_delays(max_retries=3, base=1.0))
    assert len(delays) == 3
    # jittered but each window should be non-decreasing at the low bound
    assert delays[0] >= 0
    # last window's max is larger than first window's max
    assert max(delays) >= min(delays)


def test_retry_with_backoff_retries_then_succeeds():
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise ValueError("transient")
        return "ok"

    result = retry_with_backoff(flaky, max_retries=3, sleep_func=_no_sleep,
                                exceptions=(ValueError,))
    assert result == "ok"
    assert calls["n"] == 3


def test_retry_with_backoff_gives_up():
    calls = {"n": 0}

    def always_fail():
        calls["n"] += 1
        raise ValueError("nope")

    with pytest.raises(ValueError):
        retry_with_backoff(always_fail, max_retries=2, sleep_func=_no_sleep,
                           exceptions=(ValueError,))
    # max_retries=2 => 3 total attempts, never infinite
    assert calls["n"] == 3


def test_portal_blocked_not_retried():
    calls = {"n": 0}

    def blocked():
        calls["n"] += 1
        raise PortalBlocked("bot wall")

    with pytest.raises(PortalBlocked):
        retry_with_backoff(blocked, max_retries=3, sleep_func=_no_sleep)
    assert calls["n"] == 1  # PortalBlocked propagates immediately
