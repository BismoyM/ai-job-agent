#!/usr/bin/env python3
"""Read ATS account-verification emails (link or OTP) from Gmail via IMAP.

Used by external_apply.py to complete 'create account' flows on login-walled
career sites: after the agent submits a signup form, the site emails a
verification link or a numeric code; we poll the inbox and return it.
"""
import os
import re
import ssl
import time
import email
import imaplib
import logging
from email.header import decode_header
from html import unescape

logger = logging.getLogger(__name__)

_USER = None
_PASS = None


def _creds():
    global _USER, _PASS
    if _USER is None:
        _USER = os.getenv("GMAIL_IMAP_USER", "") or os.getenv("APPLICANT_EMAIL", "")
        _PASS = (os.getenv("GMAIL_APP_PASSWORD", "") or "").replace(" ", "")
    return _USER, _PASS


def available() -> bool:
    u, p = _creds()
    return bool(u and p)


# URLs that look like verification / activation / confirm links.
_LINK_HINTS = ("verify", "verification", "confirm", "activate", "activation",
               "validate", "setpassword", "set-password", "resetpassword",
               "account/confirm", "signup", "register", "invitation", "token=",
               "email_confirm", "confirm_email")
_URL_RE = re.compile(r'https?://[^\s"\'<>)]+', re.I)
_OTP_RE = re.compile(r'\b(\d{4,8})\b')


def _decode(part) -> str:
    try:
        payload = part.get_payload(decode=True)
        if payload is None:
            return ""
        charset = part.get_content_charset() or "utf-8"
        return payload.decode(charset, errors="replace")
    except Exception:  # noqa: BLE001
        return ""


def _body_text(msg) -> str:
    chunks = []
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            if ctype in ("text/plain", "text/html"):
                chunks.append(_decode(part))
    else:
        chunks.append(_decode(msg))
    return unescape("\n".join(chunks))


def _pick_link(body: str, want_domain: str = "") -> str:
    urls = _URL_RE.findall(body or "")
    # Prefer URLs whose path hints at verification, optionally on the ATS domain.
    scored = []
    for u in urls:
        lu = u.lower().rstrip('.,)')
        if any(x in lu for x in ("unsubscribe", "privacy", "/help", "support@",
                                 "twitter", "facebook", "linkedin.com",
                                 "instagram", "youtube")):
            continue
        score = 0
        if any(h in lu for h in _LINK_HINTS):
            score += 5
        if want_domain and want_domain in lu:
            score += 3
        scored.append((score, u.rstrip('.,)')))
    scored.sort(reverse=True)
    if scored and scored[0][0] > 0:
        return scored[0][1]
    return ""


def _pick_otp(subject: str, body: str) -> str:
    for text in (subject, body):
        for m in _OTP_RE.finditer(text or ""):
            code = m.group(1)
            # ignore obvious years / long ids
            if len(code) in (4, 5, 6) and not (1900 <= int(code) <= 2100 and len(code) == 4):
                return code
    return ""


def wait_for_verification(since_epoch: float, want_domain: str = "",
                          timeout: int = 150, poll: int = 8):
    """Poll Gmail for a verification email newer than since_epoch.

    Returns dict {link, otp, subject} or None on timeout.
    """
    u, p = _creds()
    if not (u and p):
        logger.warning("email_verify: no Gmail IMAP credentials configured.")
        return None
    deadline = time.time() + timeout
    seen = set()
    while time.time() < deadline:
        try:
            m = imaplib.IMAP4_SSL("imap.gmail.com", ssl_context=ssl.create_default_context())
            m.login(u, p)
            m.select("INBOX")
            # Look at the most recent messages only.
            typ, data = m.search(None, "ALL")
            ids = data[0].split()[-15:] if data and data[0] else []
            best = None
            for i in reversed(ids):
                if i in seen:
                    continue
                typ, md = m.fetch(i, "(RFC822)")
                if typ != "OK" or not md or not md[0]:
                    continue
                msg = email.message_from_bytes(md[0][1])
                # Date filter
                try:
                    ts = email.utils.mktime_tz(email.utils.parsedate_tz(msg.get("Date")))
                except Exception:  # noqa: BLE001
                    ts = time.time()
                if ts < since_epoch - 5:
                    continue
                seen.add(i)
                subj = ""
                try:
                    subj = "".join(
                        (s.decode(enc or "utf-8", "replace") if isinstance(s, bytes) else s)
                        for s, enc in decode_header(msg.get("Subject", "")))
                except Exception:  # noqa: BLE001
                    subj = msg.get("Subject", "")
                frm = (msg.get("From", "") or "").lower()
                body = _body_text(msg)
                blob = f"{subj}\n{frm}\n{body}".lower()
                if not any(h in blob for h in
                           ("verify", "verif", "confirm", "activate", "code",
                            "one-time", "otp", "password", "sign up", "signup",
                            "account", "registration", "invitation")):
                    continue
                link = _pick_link(body, want_domain)
                otp = _pick_otp(subj, body)
                if link or otp:
                    best = {"link": link, "otp": otp, "subject": subj}
                    break
            m.logout()
            if best:
                logger.info("email_verify: found (otp=%s link=%s)",
                            best["otp"] or "-", (best["link"] or "-")[:60])
                return best
        except Exception as exc:  # noqa: BLE001
            logger.debug("email_verify poll error: %s", exc)
        time.sleep(poll)
    logger.info("email_verify: timed out waiting for verification email.")
    return None


if __name__ == "__main__":  # quick manual check
    logging.basicConfig(level=logging.INFO)
    print("creds present:", available())
    r = wait_for_verification(time.time() - 3600, timeout=15)
    print("result:", r)
