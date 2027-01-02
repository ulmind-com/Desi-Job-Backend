"""Short-lived, account-bound email challenges for support submissions."""
import hashlib
import hmac
import re
import secrets
import time
from collections import deque

import phonenumbers
from fastapi import HTTPException
from app.core.config import settings
from app.services.email_service import _simple_html, send_email

OTP_TTL = 600
RESEND_SECONDS = 60
MAX_ATTEMPTS = 5
VERIFIED_TTL = 900
_challenges: dict[str, dict] = {}
_sends: dict[str, deque] = {}


def _digest(value: str) -> str:
    return hmac.new(settings.SECRET_KEY.encode(), value.encode(), hashlib.sha256).hexdigest()


def normalize_contact_phone(value: str, regions: list[str]) -> str:
    """Validate against current numbering metadata and return E.164."""
    value = value.strip()
    allowed = {region.upper() for region in regions
               if isinstance(region, str) and region.upper() in phonenumbers.SUPPORTED_REGIONS}
    if not re.fullmatch(r"\+?[0-9\s().-]{7,29}", value) or not allowed:
        raise ValueError("Enter a valid phone number.")
    matches = set()
    for region in allowed:
        try:
            number = phonenumbers.parse(value, region)
        except phonenumbers.NumberParseException:
            continue
        if (not number.extension and phonenumbers.is_valid_number(number)
                and phonenumbers.number_type(number) in (
                    phonenumbers.PhoneNumberType.MOBILE, phonenumbers.PhoneNumberType.FIXED_LINE_OR_MOBILE)
                and any(phonenumbers.is_valid_number_for_region(number, r) for r in allowed)):
            matches.add(phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164))
    if len(matches) != 1:
        raise ValueError("Enter a valid phone number with its country code if needed.")
    return matches.pop()


def _prune(now: float) -> None:
    for uid, challenge in list(_challenges.items()):
        if challenge["expires"] <= now:
            _challenges.pop(uid, None)
    for uid, sends in list(_sends.items()):
        while sends and sends[0] <= now - 3600:
            sends.popleft()
        if not sends:
            _sends.pop(uid, None)


async def send_contact_code(uid: str, email: str) -> None:
    now = time.monotonic()
    _prune(now)
    if uid not in _sends and len(_sends) >= 10000:
        raise HTTPException(503, "Verification is temporarily unavailable. Try again later.")
    sends = _sends.setdefault(uid, deque())
    if (sends and now - sends[-1] < RESEND_SECONDS) or len(sends) >= 5:
        raise HTTPException(429, "Too many verification requests. Please wait before trying again.")
    sends.append(now)
    code = f"{secrets.randbelow(1000000):06d}"
    challenge = {
        "email": email, "code": _digest(uid + ":" + email + ":" + code),
        "expires": now + OTP_TTL, "attempts": 0,
    }
    _challenges[uid] = challenge
    result = await send_email(
        email, "Verify your support email",
        _simple_html(f"<p>Your support verification code is <strong>{code}</strong>.</p>"
                     "<p>It expires in 10 minutes. If you did not request this code, ignore this email.</p>"),
    )
    if not result.get("sent"):
        if _challenges.get(uid) is challenge:
            _challenges.pop(uid, None)
        raise HTTPException(503, "Verification email could not be sent. Please try again later.")


def verify_contact_code(uid: str, email: str, code: str) -> str:
    challenge = _challenges.get(uid)
    now = time.monotonic()
    if not challenge or challenge["expires"] <= now or challenge["email"] != email or "code" not in challenge:
        raise HTTPException(400, "Code expired or unavailable. Request a new code.")
    challenge["attempts"] += 1
    if not hmac.compare_digest(challenge["code"], _digest(uid + ":" + email + ":" + code)):
        if challenge["attempts"] >= MAX_ATTEMPTS:
            _challenges.pop(uid, None)
        raise HTTPException(400, "Incorrect code. Request a new code if needed.")
    token = secrets.token_urlsafe(32)
    _challenges[uid] = {"email": email, "token": _digest(token), "expires": now + VERIFIED_TTL}
    return token


def consume_contact_verification(uid: str, email: str, token: str) -> None:
    challenge = _challenges.get(uid)
    if (not challenge or challenge["expires"] <= time.monotonic() or challenge["email"] != email
            or "token" not in challenge or not hmac.compare_digest(challenge["token"], _digest(token))):
        raise HTTPException(400, "Verify your email before sending the message.")
    _challenges.pop(uid, None)
