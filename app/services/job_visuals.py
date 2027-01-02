"""Resolve listing artwork from category settings and the editable visual catalog."""
import json
import re
from pathlib import Path

CATALOG = json.loads((Path(__file__).resolve().parent.parent / "data" / "job_visuals.json").read_text())


def normalize(value):
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()


def icon_key(value):
    return normalize(value).replace(" ", "")


def matches(text, term):
    return f" {normalize(term)} " in f" {text} "


def style_key(style):
    return style["keys"][0]


def resolve_visual_style(job, category):
    category = category or {}
    selected = category.get("visual_style_key")
    if selected:
        found = next((s for s in CATALOG if style_key(s) == selected), None)
        if found:
            return public_style(found)
    configured = icon_key(category.get("icon"))
    title = normalize(job.get("title"))
    name = normalize(category.get("name") or job.get("category"))
    ranked = []
    for style in CATALOG:
        # Generic icons do not identify a particular trade.
        exact = configured and configured not in ("briefcase", "building2") and any(
            icon_key(k) == configured for k in style["keys"])
        score = (100 if exact else 0) + sum(
            (4 if matches(title, term) else 0) + (2 if matches(name, term) else 0)
            for term in style["terms"])
        ranked.append((score, style))
    score, style = max(ranked, key=lambda pair: pair[0])
    if score:
        return public_style(style)
    return {"color": "#465e75", "background": "#e8eff5", "symbols": []}


def public_style(style):
    return {k: style[k] for k in ("color", "background", "symbols")}


def style_choices():
    return [{"key": style_key(s), **public_style(s)} for s in CATALOG]
