"""Normalize pasted listing copy while preserving identifiers and common acronyms."""
import re

# These have established uppercase forms in job listings.
_ACRONYMS = frozenset("""
US USA UK NYC NYC's NJ NY PA OH CA TX FL IL MA GA VA NC SC AZ NV WA CO MI MN WI
CDL CDL-A CDL-B HVAC OSHA CPR AED RN LPN CNA NP MD DO DDS EMT HHA PCA
IT AI HR PR SQL API UI UX POS ATM ERP PPE FDA DOT UPS USPS DHL
W2 W-2 W9 W-9 1099 ATS EEO EOE LGBTQ LGBTQIA
""".split())
# Match contact details and dotted initialisms before ordinary words.
_TOKEN = re.compile(
    r"https?://[^\s<>]+|www\.[^\s<>]+|[\w.+-]+@[\w.-]+\.[^\W\d_]{2,}"
    r"|(?:[^\W\d_]\.){2,}|[^\W_]+(?:[’'][^\W_]+)*",
    re.UNICODE | re.IGNORECASE,
)


def _protected(word: str, text: str, start: int) -> bool:
    if "@" in word or "://" in word or word.lower().startswith("www.") or "." in word:
        return True
    # State codes that are also words are preserved after a comma.
    if word in {"IN", "OR", "ME", "HI", "OK", "AL", "ID", "LA", "CO"}:
        return text[:start].rstrip().endswith(",")
    return word in _ACRONYMS or any(c.isdigit() for c in word)


def normalize_job_title(value: str) -> str:
    # Remove pasted Markdown emphasis from titles, including a trailing stray marker.
    value = re.sub(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1", r"\2", value)
    value = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"\1", value)
    value = re.sub(r"^\s*\*+|\*+\s*$", "", value)
    def title_word(m: re.Match) -> str:
        word = m.group()
        if _protected(word, value, m.start()):
            return word
        # Preserve established mixed-case names such as McDonald's and iOS.
        if not word.isupper() and not word.islower() and not word.istitle():
            return word
        return word[:1].upper() + word[1:].lower()
    return _TOKEN.sub(title_word, value)


def _normalize_line(line: str) -> str:
    words = [m.group() for m in _TOKEN.finditer(line)
             if not ("@" in m.group() or "://" in m.group() or m.group().lower().startswith("www."))]
    ordinary = [w for w in words if w not in _ACRONYMS and any(c.isalpha() for c in w)]
    letters = [c for w in ordinary for c in w if c.isalpha()]
    if not letters or not all(c.isupper() for c in letters):
        return line

    first = True
    previous_end = 0
    def sentence_word(m: re.Match) -> str:
        nonlocal first, previous_end
        word = m.group()
        if re.search(r"[.!?]\s+", line[previous_end:m.start()]):
            first = True
        if _protected(word, line, m.start()):
            result = word
        else:
            result = (word[:1].upper() + word[1:].lower()) if first else word.lower()
        if any(c.isalpha() for c in word):
            first = False
        previous_end = m.end()
        return result
    return _TOKEN.sub(sentence_word, line)


def normalize_job_description(value: str) -> str:
    # splitlines(keepends=True) preserves paragraph structure and line endings.
    return "".join(_normalize_line(line) for line in value.splitlines(keepends=True))


def normalize_job_copy(fields: dict) -> dict:
    result = dict(fields)
    if isinstance(result.get("title"), str):
        result["title"] = normalize_job_title(result["title"])
    if isinstance(result.get("description"), str):
        result["description"] = normalize_job_description(result["description"])
    for key in ("responsibilities", "requirements", "benefits"):
        if isinstance(result.get(key), list):
            result[key] = [normalize_job_description(v) if isinstance(v, str) else v for v in result[key]]
    return result
