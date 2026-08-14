"""
Per-portal rate limiting + backoff.

Goals:
  * Randomized min delay between requests per portal.
  * Hard cap on requests per session per portal.
  * Detect 429 / bot-detection => stop that portal (raise PortalBlocked),
    let the caller continue with other portals.
  * Exponential backoff with jitter for retries (max 3), never infinite.
"""

import time
import random
import logging

logger = logging.getLogger(__name__)

# (min_delay, max_delay, max_requests_per_session)
PORTAL_LIMITS = {
    "linkedin": {"min_delay": 3.0, "max_delay": 8.0, "max_requests": 100},
    "naukri":   {"min_delay": 2.0, "max_delay": 4.0, "max_requests": 150},
    "indeed":   {"min_delay": 2.0, "max_delay": 5.0, "max_requests": 40},
    "weworkremotely": {"min_delay": 1.5, "max_delay": 3.5, "max_requests": 30},
    "remoteok": {"min_delay": 1.5, "max_delay": 3.5, "max_requests": 20},
    "himalayas": {"min_delay": 1.5, "max_delay": 3.5, "max_requests": 20},
    "dice":      {"min_delay": 2.5, "max_delay": 5.0, "max_requests": 30},
    "wellfound": {"min_delay": 2.0, "max_delay": 4.0, "max_requests": 20},
    "jobicy":    {"min_delay": 2.0, "max_delay": 4.0, "max_requests": 30},
    "company_careers": {"min_delay": 2.0, "max_delay": 5.0, "max_requests": 40},
}

BOT_SIGNS = [
    "unusual traffic", "verify you are a human", "captcha", "are you a robot",
    "access denied", "request blocked", "rate limit", "too many requests",
    "security check", "px-captcha", "please verify",
]


class PortalBlocked(Exception):
    """Raised when a portal signals throttling/bot-detection. Stop that portal."""


class RateLimitExceeded(Exception):
    """Raised when the per-session request cap for a portal is reached."""


class RateLimiter:
    def __init__(self, portal: str, sleep_func=time.sleep):
        self.portal = portal
        cfg = PORTAL_LIMITS.get(portal, {"min_delay": 2.0, "max_delay": 5.0, "max_requests": 50})
        self.min_delay = cfg["min_delay"]
        self.max_delay = cfg["max_delay"]
        self.max_requests = cfg["max_requests"]
        self.request_count = 0
        self.blocked = False
        self._sleep = sleep_func

    def can_request(self) -> bool:
        return not self.blocked and self.request_count < self.max_requests

    def wait(self):
        """Sleep a randomized delay and account for one request.

        Raises RateLimitExceeded if the session cap is hit, PortalBlocked if the
        portal was previously flagged.
        """
        if self.blocked:
            raise PortalBlocked(f"{self.portal} is blocked for this session")
        if self.request_count >= self.max_requests:
            raise RateLimitExceeded(
                f"{self.portal}: reached max {self.max_requests} requests this session"
            )
        self.request_count += 1
        delay = random.uniform(self.min_delay, self.max_delay)
        self._sleep(delay)
        return delay

    def mark_blocked(self, reason: str = ""):
        self.blocked = True
        logger.warning("🚫 %s blocked/throttled: %s", self.portal, reason)

    def check_response_text(self, text: str) -> bool:
        """Inspect page/response text for bot-detection. Returns True if blocked."""
        if not text:
            return False
        low = text.lower()
        for sign in BOT_SIGNS:
            if sign in low:
                self.mark_blocked(f"detected '{sign}'")
                return True
        return False

    def check_status_code(self, status_code: int) -> bool:
        if status_code in (429, 403):
            self.mark_blocked(f"HTTP {status_code}")
            return True
        return False


def backoff_delays(max_retries: int = 3, base: float = 1.0, cap: float = 30.0):
    """Yield exponential backoff delays with jitter. Finite by construction."""
    for attempt in range(max_retries):
        raw = min(cap, base * (2 ** attempt))
        yield raw / 2 + random.uniform(0, raw / 2)


def retry_with_backoff(func, max_retries: int = 3, base: float = 1.0,
                       sleep_func=time.sleep, exceptions=(Exception,),
                       on_retry=None):
    """Call `func`, retrying on `exceptions` with exponential backoff + jitter.

    Never retries indefinitely (max_retries attempts of backoff => up to
    max_retries+1 total calls). Re-raises the last exception on final failure.
    PortalBlocked is never retried — it propagates immediately.
    """
    delays = list(backoff_delays(max_retries, base))
    last_exc = None
    for attempt in range(max_retries + 1):
        try:
            return func()
        except PortalBlocked:
            raise
        except exceptions as e:  # noqa: BLE001
            last_exc = e
            if attempt >= max_retries:
                break
            if on_retry:
                on_retry(attempt + 1, e)
            sleep_func(delays[attempt])
    raise last_exc
