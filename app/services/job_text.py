"""Format public listing copy without modifying the employer's source text."""
import re
from typing import Any

# Keep punctuation, currency, technical terms and non-Latin scripts intact.
_DECORATION = re.compile(
    r"[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B50\u2B55\uFE0F\uFE0E\u2190-\u21FF\u2B05-\u2B07\u2B1B\u2B1C\u3030\u303D]+"
)
_BULLET = re.compile(r"^\s*(?:[•●▪◦·]|[-*]\s+)\s*")
_SEPARATOR = re.compile(r"^[\s_=*~#—–-]+$")
_EXCLAMATIONS = re.compile(r"!{2,}")
_MARKDOWN_HEADING = re.compile(r"^\s*#{1,6}\s+")
_MARKDOWN_EMPHASIS = re.compile(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1")
_EMOJI_JOIN = re.compile(r"(?<=[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F])\u200D")


def _line(value: str) -> str:
    value = _EMOJI_JOIN.sub("", value)
    value = _MARKDOWN_HEADING.sub("", value)
    value = _MARKDOWN_EMPHASIS.sub(r"\2", value)
    value = _DECORATION.sub(" ", value)
    value = " ".join(value.split())
    value = _EXCLAMATIONS.sub("!", value)
    return re.sub(r"\s+([,;:!?])", r"\1", value)


def _key(text: str) -> str:
    return text.casefold().strip(" .!:")


def format_job_text(job: dict, settings: dict) -> dict[str, Any]:
    if not settings.get("normalize_job_text"):
        return {}

    title = _line(job.get("title") or "") or job.get("title", "")
    company = _line(job.get("company") or "") or job.get("company", "")
    lines = []
    paragraph_break = False
    for raw in (job.get("description") or "").splitlines():
        bullet = _BULLET.match(raw)
        line = _line(raw[bullet.end():] if bullet else raw)
        if not line or _SEPARATOR.fullmatch(line):
            paragraph_break = bool(lines)
            continue
        if not lines and settings.get("remove_repeated_job_title") and _key(line) == _key(title):
            continue
        # Sentence case only for shouty prose, preserving short acronyms and codes.
        if line.isupper() and len(line.split()) >= 3 and not re.search(r"[0-9@./]", line):
            line = re.sub(r"^[A-Z]{3,}\b|\b[A-Z]{4,}\b", lambda match: match.group().lower(), line)
            line = line[:1].upper() + line[1:]
        if paragraph_break:
            lines.append("")
            paragraph_break = False
        lines.append(f"- {line}" if bullet else line)

    # A title-only listing still needs a readable description.
    description = "\n".join(lines) or title
    result = {"title": title, "company": company, "description": description}
    for field in ("responsibilities", "requirements", "benefits", "skills"):
        values = job.get(field) or []
        result[field] = [
            cleaned for item in values if isinstance(item, str)
            and (cleaned := _line(_BULLET.sub("", item)))
        ]
    return result
