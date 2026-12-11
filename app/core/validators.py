import re
from typing import Optional

_PHONE_ALLOWED_RE = re.compile(r"^[+\d\s().-]+$")


def normalize_full_name(value: Optional[str]) -> str:
    return " ".join((value or "").split())


def is_valid_full_name(value: Optional[str]) -> bool:
    clean = normalize_full_name(value)
    return 2 <= len(clean) <= 100 and any(ch.isalpha() for ch in clean)


def validate_full_name(value: Optional[str]) -> str:
    clean = normalize_full_name(value)
    if not is_valid_full_name(clean):
        raise ValueError("Full Name is required and must be at least 2 characters.")
    return clean


def normalize_phone(value: Optional[str]) -> str:
    return (value or "").strip()


def is_valid_phone(value: Optional[str]) -> bool:
    clean = normalize_phone(value)
    if not clean or len(clean) > 30:
        return False
    if not _PHONE_ALLOWED_RE.match(clean):
        return False
    digits = re.sub(r"\D", "", clean)
    return 10 <= len(digits) <= 15


def validate_phone(value: Optional[str]) -> str:
    clean = normalize_phone(value)
    if not is_valid_phone(clean):
        raise ValueError("Please enter a valid Phone Number (10 to 15 digits).")
    return clean


def normalize_location(value: Optional[str]) -> str:
    return " ".join((value or "").split())


def is_valid_location(value: Optional[str]) -> bool:
    clean = normalize_location(value)
    if len(clean) < 2 or len(clean) > 120:
        return False
    if clean.lower() in {"not specified", "n/a", "none", "unknown"}:
        return False
    return any(ch.isalpha() for ch in clean)


def validate_location(value: Optional[str]) -> str:
    clean = normalize_location(value)
    if not is_valid_location(clean):
        raise ValueError("Current Location (City & State) is required.")
    return clean

