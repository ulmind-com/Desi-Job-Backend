import hashlib
import json
import re
from pathlib import Path
from typing import Optional
import httpx
from fastapi import APIRouter, HTTPException, Query, Request, Response
from app.core.pagination import paginate_items
from app.services.telemetry_service import (
    _fetch_and_cache_geo,
    extract_client_ip,
    get_cached_geo,
    is_private_ip,
)

router = APIRouter(prefix="/locations", tags=["USA Locations"])

_DATA_FILE = Path(__file__).resolve().parent.parent / "data" / "us_locations.json"

with _DATA_FILE.open("r", encoding="utf-8") as f:
    _US_LOCATIONS: dict = json.load(f)

_STATES_BY_NAME = {v["name"].lower(): k for k, v in _US_LOCATIONS.items()}
_STATES_LIST = [
    {
        "code": item["code"],
        "name": item["name"],
        "city_count": len(item["cities"]),
    }
    for item in sorted(_US_LOCATIONS.values(), key=lambda x: x["name"])
]
_INVALID_CITY_MARKERS = {"unknown", "localhost", "private", "n/a", "none", "not specified"}


def resolve_us_state(state_query: str) -> Optional[dict]:
    """Resolve a US state entry by ISO code (e.g. 'TX' or 'US-TX') or full name (e.g. 'Texas')."""
    if not state_query:
        return None
    key = state_query.strip()
    upper = key.upper()
    if upper.startswith("US-") and len(upper) == 5:
        upper = upper[3:]
    if upper in _US_LOCATIONS:
        return _US_LOCATIONS[upper]
    code = _STATES_BY_NAME.get(key.lower())
    return _US_LOCATIONS.get(code) if code else None


def _normalize_city_key(name: str) -> str:
    cleaned = re.sub(r"\bsaint\b", "st", name.lower())
    return re.sub(r"[^a-z0-9]+", "", cleaned)


def _city_candidates(raw_city: str) -> list[str]:
    base = " ".join((raw_city or "").split()).strip()
    if not base:
        return []
    variants = [base]
    stripped = re.sub(
        r"^(city|town|village|borough|charter township|township)\s+of\s+",
        "",
        base,
        flags=re.IGNORECASE,
    )
    stripped = re.sub(
        r"\s+(city|town|village|borough|charter township|township|twp|county|cdp|municipality)$",
        "",
        stripped,
        flags=re.IGNORECASE,
    ).strip()
    if stripped and stripped.lower() != base.lower():
        variants.append(stripped)
    return variants


def match_us_location(
    raw_state: str,
    raw_city: str,
    country_code: str = "",
) -> Optional[dict]:
    """Match a detected country/state/city against the backend US locations dataset."""
    cc = (country_code or "").strip().upper()
    if cc and cc not in ("US", "USA", "UNITED STATES", "LOCAL", "XX", "T1"):
        return None

    state_entry = resolve_us_state(raw_state)
    if not state_entry:
        return None

    cities: list[str] = state_entry.get("cities") or []
    candidates = _city_candidates(raw_city)
    matched_city = ""

    if candidates and cities:
        lower_map = {c.lower(): c for c in cities}
        norm_map = {_normalize_city_key(c): c for c in cities}

        for cand in candidates:
            if cand.lower() in lower_map:
                matched_city = lower_map[cand.lower()]
                break
        if not matched_city:
            for cand in candidates:
                nk = _normalize_city_key(cand)
                if nk and nk in norm_map:
                    matched_city = norm_map[nk]
                    break
        if not matched_city:
            for cand in candidates:
                cl = cand.lower()
                if len(cl) < 3:
                    continue
                prefix_matches = [c for c in cities if c.lower().startswith(cl) or cl.startswith(c.lower())]
                if prefix_matches:
                    matched_city = min(prefix_matches, key=lambda c: abs(len(c) - len(cand)))
                    break

    if not matched_city and candidates:
        fallback_city = candidates[-1]
        if fallback_city.lower() not in _INVALID_CITY_MARKERS and any(ch.isalpha() for ch in fallback_city):
            matched_city = fallback_city

    if not matched_city:
        return None

    return {
        "country_code": "US",
        "state_code": state_entry["code"],
        "state_name": state_entry["name"],
        "city": matched_city,
        "formatted": f"{matched_city}, {state_entry['code']}",
    }


async def resolve_us_location_from_request(request: Request) -> dict:
    """Resolve US state and city for a visitor using edge headers, telemetry geo cache, and US map."""
    cf_cc = (request.headers.get("cf-ipcountry") or "").strip().upper()
    cf_region = (request.headers.get("cf-region") or request.headers.get("cf-region-code") or "").strip()
    cf_city = (request.headers.get("cf-ipcity") or "").strip()
    ip = extract_client_ip(request)

    geo, needs_lookup = get_cached_geo(ip, cf_cc)
    if needs_lookup and not is_private_ip(ip):
        geo = await _fetch_and_cache_geo(ip, cf_cc)

    resolved_cc = str((geo or {}).get("country_code") or cf_cc or "").strip().upper()
    raw_state = str((geo or {}).get("region") or cf_region or "").strip()
    raw_city = str((geo or {}).get("city") or cf_city or "").strip()

    matched = match_us_location(raw_state, raw_city, resolved_cc)
    if not matched and (cf_region or cf_city):
        matched = match_us_location(cf_region, cf_city, cf_cc or resolved_cc)

    if matched:
        return {
            "detected": True,
            **matched,
            "source": "cf_headers" if (not raw_state and cf_region) else "ip_geo",
        }

    return {
        "detected": False,
        "country_code": resolved_cc,
        "state_code": "",
        "state_name": "",
        "city": "",
        "formatted": "",
        "source": "none",
    }


@router.get("/states")
async def get_us_states(
    page: int = Query(1, ge=1),
    limit: int = Query(60, ge=1, le=100),
):
    """Return US states + DC with city counts (paginated)."""
    paged, meta = paginate_items(_STATES_LIST, page, limit)
    return {"states": paged, **meta}


@router.get("/cities")
async def get_us_cities(
    state: str = Query(..., description="US state code (e.g. TX) or full name (e.g. Texas)"),
    q: Optional[str] = Query(None, description="Optional case-insensitive city search filter"),
    page: int = Query(1, ge=1),
    limit: int = Query(100, ge=1, le=500),
):
    """Return paginated cities/towns for a given US state."""
    entry = resolve_us_state(state)
    if not entry:
        raise HTTPException(status_code=404, detail=f"US state '{state}' not found")

    cities = entry["cities"]
    if q and q.strip():
        needle = q.strip().lower()
        cities = [c for c in cities if needle in c.lower()]

    paged, meta = paginate_items(cities, page, limit)
    return {
        "code": entry["code"],
        "name": entry["name"],
        "cities": paged,
        **meta,
    }


@router.get("/us")
async def get_all_us_locations(request: Request, response: Response):
    """Return complete state-to-cities map for all US states (51 states/DC, 16,400+ cities) with ETag."""
    etag = f'W/"{hashlib.sha1(f"us-locs-v1:{len(_US_LOCATIONS)}".encode("utf-8")).hexdigest()[:16]}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})
    response.headers["ETag"] = etag
    return {"states": _US_LOCATIONS, "total_states": len(_US_LOCATIONS)}


@router.get("/detect")
async def detect_current_us_location(request: Request, response: Response):
    """Auto-detect visitor US state and city from request IP/edge geo and match against backend US map."""
    response.headers["Cache-Control"] = "private, no-store"
    return await resolve_us_location_from_request(request)


@router.get("/reverse")
async def reverse_geocode_us_location(
    request: Request,
    response: Response,
    lat: float = Query(..., ge=-90, le=90, description="Latitude coordinate"),
    lon: float = Query(..., ge=-180, le=180, description="Longitude coordinate"),
):
    """Reverse-geocode coordinates via map service and match against backend US locations map."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            res = await client.get(
                "https://nominatim.openstreetmap.org/reverse",
                params={"format": "jsonv2", "lat": lat, "lon": lon},
                headers={
                    "Accept": "application/json",
                    "User-Agent": "DesiJobsUSA/1.0 (https://hireadesi.com)",
                },
            )
            if res.status_code == 200:
                addr = (res.json() or {}).get("address") or {}
                cc = str(addr.get("country_code") or "").strip().upper()
                raw_state = str(addr.get("state") or addr.get("ISO3166-2-lvl4") or "").strip()
                raw_city = str(
                    addr.get("city")
                    or addr.get("town")
                    or addr.get("village")
                    or addr.get("hamlet")
                    or addr.get("municipality")
                    or addr.get("suburb")
                    or addr.get("county")
                    or ""
                ).strip()
                matched = match_us_location(raw_state, raw_city, cc)
                if matched:
                    return {
                        "detected": True,
                        **matched,
                        "source": "map_reverse",
                    }
    except Exception:
        pass

    return await resolve_us_location_from_request(request)
