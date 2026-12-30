from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

DEFAULT_PORTAL_TIMEZONE = "America/New_York"

AVAILABLE_PORTAL_TIMEZONES: List[Dict[str, str]] = [
    {"value": "America/New_York", "label": "US Eastern Time (EST / EDT)", "short": "EST"},
    {"value": "EST", "label": "US Eastern Standard Time (Fixed EST UTC-5)", "short": "EST"},
    {"value": "America/Chicago", "label": "US Central Time (CST / CDT)", "short": "CST"},
    {"value": "America/Denver", "label": "US Mountain Time (MST / MDT)", "short": "MST"},
    {"value": "America/Los_Angeles", "label": "US Pacific Time (PST / PDT)", "short": "PST"},
    {"value": "UTC", "label": "UTC (Coordinated Universal Time)", "short": "UTC"},
    {"value": "Asia/Kolkata", "label": "India Standard Time (IST)", "short": "IST"},
]

_TZ_LABEL_BY_VALUE = {item["value"]: item["label"] for item in AVAILABLE_PORTAL_TIMEZONES}


def normalize_portal_timezone(raw: Optional[str]) -> str:
    """Validate and normalize an IANA timezone name; fallback to US Eastern (EST/EDT)."""
    candidate = str(raw or "").strip()
    if not candidate:
        return DEFAULT_PORTAL_TIMEZONE
    upper = candidate.upper()
    alias_map = {
        "EST": "EST",
        "EDT": "America/New_York",
        "EASTERN": "America/New_York",
        "US/EASTERN": "America/New_York",
        "CST": "America/Chicago",
        "CDT": "America/Chicago",
        "MST": "America/Denver",
        "MDT": "America/Denver",
        "PST": "America/Los_Angeles",
        "PDT": "America/Los_Angeles",
        "IST": "Asia/Kolkata",
        "UTC": "UTC",
    }
    resolved = alias_map.get(upper, candidate)
    try:
        ZoneInfo(resolved)
        return resolved
    except Exception:
        return DEFAULT_PORTAL_TIMEZONE


def get_portal_timezone_name() -> str:
    """Read the admin-configured portal timezone from runtime store without hardcoding."""
    try:
        from app.services.seed_service import store

        mon = getattr(store, "monetization_config", None) or {}
        if isinstance(mon, dict) and mon.get("portal_timezone"):
            return normalize_portal_timezone(str(mon.get("portal_timezone")))
    except Exception:
        pass
    return DEFAULT_PORTAL_TIMEZONE


def get_portal_zoneinfo(tz_name: Optional[str] = None) -> ZoneInfo:
    name = normalize_portal_timezone(tz_name) if tz_name else get_portal_timezone_name()
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo("UTC")


def parse_dt_utc(val: Any) -> Optional[datetime]:
    """Parse datetime or ISO timestamp into an aware UTC datetime."""
    if isinstance(val, datetime):
        return val.astimezone(timezone.utc) if val.tzinfo else val.replace(tzinfo=timezone.utc)
    if isinstance(val, str) and val.strip():
        try:
            tmp = datetime.fromisoformat(val.strip().replace("Z", "+00:00"))
            return tmp.astimezone(timezone.utc) if tmp.tzinfo else tmp.replace(tzinfo=timezone.utc)
        except Exception:
            return None
    return None


def portal_now(tz_name: Optional[str] = None) -> datetime:
    return datetime.now(get_portal_zoneinfo(tz_name))


def to_portal_dt(val: Any = None, tz_name: Optional[str] = None) -> Optional[datetime]:
    zi = get_portal_zoneinfo(tz_name)
    if val is None:
        return datetime.now(zi)
    utc_dt = parse_dt_utc(val)
    if utc_dt is None:
        return None
    return utc_dt.astimezone(zi)


def portal_day_key(val: Any = None, tz_name: Optional[str] = None) -> str:
    dt = to_portal_dt(val, tz_name=tz_name) or portal_now(tz_name)
    return dt.strftime("%Y-%m-%d")


def portal_tz_abbr(val: Any = None, tz_name: Optional[str] = None) -> str:
    dt = to_portal_dt(val, tz_name=tz_name) or portal_now(tz_name)
    abbr = dt.tzname() or ""
    if not abbr:
        resolved = tz_name or get_portal_timezone_name()
        for item in AVAILABLE_PORTAL_TIMEZONES:
            if item["value"] == resolved:
                return item["short"]
        return resolved
    return abbr


def format_portal_datetime(
    val: Any,
    *,
    include_seconds: bool = False,
    tz_name: Optional[str] = None,
) -> Optional[str]:
    dt = to_portal_dt(val, tz_name=tz_name)
    if not dt:
        return None
    abbr = portal_tz_abbr(dt, tz_name=tz_name)
    fmt = "%b %d, %Y, %I:%M:%S %p" if include_seconds else "%b %d, %Y, %I:%M %p"
    return f"{dt.strftime(fmt)} {abbr}".strip()


def get_portal_time_meta(tz_name: Optional[str] = None) -> Dict[str, Any]:
    resolved = normalize_portal_timezone(tz_name) if tz_name else get_portal_timezone_name()
    now_pt = portal_now(resolved)
    abbr = portal_tz_abbr(now_pt, tz_name=resolved)
    offset = now_pt.strftime("%z") or "-0500"
    offset_fmt = f"{offset[:3]}:{offset[3:]}" if len(offset) == 5 else offset
    return {
        "portal_timezone": resolved,
        "portal_timezone_abbr": abbr,
        "portal_timezone_label": _TZ_LABEL_BY_VALUE.get(resolved, resolved),
        "portal_current_time": format_portal_datetime(now_pt, tz_name=resolved),
        "portal_current_date": now_pt.strftime("%Y-%m-%d"),
        "portal_utc_offset": offset_fmt,
        "portal_now_iso": now_pt.isoformat(),
        "available_timezones": AVAILABLE_PORTAL_TIMEZONES,
    }
