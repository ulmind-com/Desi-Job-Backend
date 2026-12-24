import re
from typing import Any, Dict, Optional, Set, Tuple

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


def _is_placeholder_or_gibberish(
    value: str,
    blocked_words: Set[str],
    reject_placeholder: bool = True,
    require_letters: bool = True,
) -> bool:
    clean = " ".join((value or "").split()).strip()
    if not clean:
        return True
    if require_letters and not any(ch.isalpha() for ch in clean):
        return True
    alnum = "".join(ch.lower() for ch in clean if ch.isalnum())
    if len(set(alnum)) <= 1:
        return True
    if reject_placeholder:
        lower = clean.lower()
        if lower in blocked_words:
            return True
        tokens = [re.sub(r"[^a-z0-9/]", "", t.lower()) for t in clean.split() if t.strip()]
        if tokens and all((t in blocked_words or len(set(t)) <= 1) for t in tokens):
            return True
    return False


def validate_job_submission(
    title: str,
    company: str,
    description: str,
    min_salary: float,
    max_salary: float,
    policy: Optional[Dict[str, Any]] = None,
    contact_phone: Optional[str] = None,
    hiring_manager_phone: Optional[str] = None,
    contact_email: Optional[str] = None,
    hiring_manager_email: Optional[str] = None,
    external_apply_url: Optional[str] = None,
) -> Tuple[str, str, str]:
    """Validate job posting quality against Backend CMS policy so placeholder strings like 'aa' cannot be published."""
    cfg = policy or {}
    min_title_len = max(3, int(cfg.get("min_title_length", 4)))
    min_company_len = max(2, int(cfg.get("min_company_length", 2)))
    min_desc_len = max(15, int(cfg.get("min_description_length", 50)))
    min_desc_words = max(3, int(cfg.get("min_description_words", 7)))
    min_unique_words = max(2, int(cfg.get("min_unique_description_words", 4)))
    desc_rule_mode = str(cfg.get("description_rule_mode", "either")).strip().lower()
    reject_placeholder = bool(cfg.get("reject_placeholder_text", True))
    require_letters = bool(cfg.get("require_meaningful_letters", True))
    blocked_words: Set[str] = {
        str(w).strip().lower()
        for w in (
            cfg.get("blocked_placeholder_words")
            or ["aa", "aaa", "aaaa", "bb", "bbb", "abc", "abcd", "asdf", "qwerty", "test", "testing", "dummy", "sample", "none", "na", "n/a", "xxx", "zzz"]
        )
        if str(w).strip()
    }

    clean_title = " ".join((title or "").split())
    clean_company = " ".join((company or "").split())
    clean_desc = "\n".join(line.strip() for line in (description or "").strip().splitlines() if line.strip())

    if (
        len(clean_title) < min_title_len
        or clean_title.lower() in {"job", "work"}
        or _is_placeholder_or_gibberish(clean_title, blocked_words, reject_placeholder, require_letters)
    ):
        raise ValueError(
            f"Please enter a clear, real Job Title (at least {min_title_len} characters, e.g. 'Store Cashier' or 'Front Desk Clerk')."
        )

    if len(clean_company) < min_company_len or _is_placeholder_or_gibberish(
        clean_company, blocked_words, reject_placeholder, require_letters
    ):
        raise ValueError(
            f"Please enter a real Company or Business Name (at least {min_company_len} characters)."
        )

    desc_words = [
        re.sub(r"[^a-zA-Z0-9]", "", w.lower())
        for w in clean_desc.split()
        if w.strip()
    ]
    meaningful_words = [
        w
        for w in desc_words
        if any(ch.isalpha() for ch in w)
        and not (len(w) >= 2 and len(set(w)) == 1)
        and w not in blocked_words
    ]
    chars_ok = len(clean_desc) >= min_desc_len
    words_ok = len(meaningful_words) >= min_desc_words
    criteria_met = (chars_ok and words_ok) if desc_rule_mode == "both" else (chars_ok or words_ok)
    if (
        not criteria_met
        or len(set(meaningful_words)) < min_unique_words
        or clean_desc.lower() == clean_title.lower()
        or _is_placeholder_or_gibberish(clean_desc, blocked_words, reject_placeholder, require_letters)
    ):
        connector = "and" if desc_rule_mode == "both" else "or"
        raise ValueError(
            f"Please write a clear Job Description with at least {min_desc_words} real words {connector} {min_desc_len} characters (e.g. 'We have job opening in gas station for cashier')."
        )

    if float(min_salary or 0) <= 0 or float(max_salary or 0) < float(min_salary or 0):
        raise ValueError("Please enter valid compensation rates (Max Salary must be greater than or equal to Min Salary).")

    for ph in (hiring_manager_phone, contact_phone):
        if ph and ph.strip() and not is_valid_phone(ph):
            raise ValueError("Contact / Hiring Manager Phone Number must be a valid 10–15 digit phone number.")

    for em in (hiring_manager_email, contact_email):
        if em and em.strip() and "@" not in em.strip():
            raise ValueError("Please enter a valid Contact / Hiring Manager Email address.")

    if external_apply_url and external_apply_url.strip():
        ext = external_apply_url.strip().lower()
        if not (ext.startswith("http://") or ext.startswith("https://")):
            raise ValueError("External Apply URL must start with https:// or http://.")

    return clean_title, clean_company, clean_desc

