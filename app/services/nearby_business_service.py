import asyncio
import math
import re
import time
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote_plus
import httpx
from app.core.http_client import get_http_client
from app.services.seed_service import store

# Bounded in-memory caches to protect external APIs and keep Render latency & bandwidth minimal
_GEOCODE_CACHE: "OrderedDict[str, Tuple[float, float, float]]" = OrderedDict()
_OVERPASS_CACHE: "OrderedDict[str, Tuple[float, List[Dict[str, Any]]]]" = OrderedDict()
_GEOCODE_TTL_SECONDS = 7 * 24 * 3600
_OVERPASS_TTL_SECONDS = 1800
_CACHE_MAX_ENTRIES = 250

_OVERPASS_ENDPOINTS = (
    "https://overpass-api.de/api/interpreter",
    "https://lz4.overpass-api.de/api/interpreter",
    "https://z.overpass-api.de/api/interpreter",
)


def _haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r_miles = 3958.8
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dl / 2) ** 2
    return r_miles * 2 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def _cache_put(cache: OrderedDict, key: str, value: Any) -> None:
    if key in cache:
        cache.move_to_end(key)
    cache[key] = value
    while len(cache) > _CACHE_MAX_ENTRIES:
        cache.popitem(last=False)


async def geocode_us_city_state(city: str, state_code: str) -> Optional[Tuple[float, float]]:
    """Forward-geocode a US city + state into (lat, lon) via Nominatim with 7-day cache."""
    c_clean = (city or "").strip()
    s_clean = (state_code or "").strip().upper()
    if not c_clean and not s_clean:
        return None
    cache_key = f"{c_clean.lower()}|{s_clean.lower()}"
    now = time.time()
    cached = _GEOCODE_CACHE.get(cache_key)
    if cached and (now - cached[0]) < _GEOCODE_TTL_SECONDS:
        _GEOCODE_CACHE.move_to_end(cache_key)
        return (cached[1], cached[2])

    query = f"{c_clean}, {s_clean}, USA" if (c_clean and s_clean) else f"{c_clean or s_clean}, USA"
    try:
        client = get_http_client()
        res = await client.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": query, "format": "jsonv2", "limit": 1, "countrycodes": "us"},
            headers={
                "Accept": "application/json",
                "User-Agent": "DesiJobsUSA/1.0 (https://hireadesi.com)",
            },
            timeout=5.0,
        )
        if res.status_code == 200:
            rows = res.json()
            if isinstance(rows, list) and rows:
                lat = float(rows[0]["lat"])
                lon = float(rows[0]["lon"])
                _cache_put(_GEOCODE_CACHE, cache_key, (now, lat, lon))
                return (lat, lon)
    except Exception:
        pass
    return None


def build_business_map_url(
    address: Optional[str] = None,
    lat: Optional[float] = None,
    lon: Optional[float] = None,
) -> Optional[str]:
    clean = re.sub(r"\s+", " ", str(address or "")).strip()
    if lat is not None and lon is not None:
        return f"https://www.openstreetmap.org/?mlat={lat}&mlon={lon}#map=16/{lat}/{lon}"
    if clean:
        return f"https://www.openstreetmap.org/search?query={quote_plus(clean)}"
    return None


async def geocode_street_address(
    address: Optional[str], city: str = "", state_code: str = "",
) -> Optional[Tuple[float, float]]:
    """Resolve only exact local street matches. Never substitute a city center."""
    from app.routers.locations import resolve_us_state
    from app.services.osm_local_index import address_coordinates

    state = resolve_us_state(state_code)
    if not state:
        return None
    return await asyncio.to_thread(address_coordinates, address, city, state["name"])


async def census_address_coordinates(address, city, state_code):
    """Look up a US street address in the public Census address ranges."""
    from app.routers.locations import resolve_us_state
    from app.routers.content import get_cms_section

    state = resolve_us_state(state_code)
    street = (address or "").split(",")[0].strip()
    number = re.match(r"^([0-9]+[A-Za-z]?)\s+", street)
    if not state or not city or not number:
        return None
    cfg = await get_cms_section("nearby_businesses")
    if cfg.get("map_census_lookup_enabled", True) is False:
        return None
    key = "census:" + "|".join((street.casefold(), city.casefold(), state["code"]))
    cached = _GEOCODE_CACHE.get(key)
    if cached and time.time() - cached[0] < _GEOCODE_TTL_SECONDS:
        return cached[1], cached[2]
    try:
        response = await get_http_client().get(
            "https://geocoding.geo.census.gov/geocoder/locations/address",
            params={"street": street, "city": city, "state": state["code"],
                    "benchmark": "Public_AR_Current", "format": "json"},
            timeout=6.0,
        )
        response.raise_for_status()
        matches = response.json().get("result", {}).get("addressMatches", [])
        points = set()
        normalize = lambda value: " ".join(re.findall(r"[a-z0-9]+", str(value).casefold()))
        abbreviations = {"street": "st", "road": "rd", "avenue": "ave", "boulevard": "blvd",
                         "drive": "dr", "lane": "ln", "court": "ct", "place": "pl",
                         "parkway": "pkwy", "highway": "hwy", "north": "n", "south": "s",
                         "east": "e", "west": "w"}
        def normalized_street(value):
            return " ".join(abbreviations.get(token, token) for token in normalize(value).split())
        for match in matches:
            parts = match.get("addressComponents") or {}
            matched_number = re.match(r"^([0-9]+[A-Za-z]?)\s+", match.get("matchedAddress") or "")
            street_name = normalize(parts.get("streetName") or "")
            if (normalize(parts.get("city") or "") != normalize(city)
                    or str(parts.get("state") or "").upper() != state["code"]
                    or not matched_number or matched_number.group(1).casefold() != number.group(1).casefold()
                    or not street_name
                    or normalized_street((match.get("matchedAddress") or "").split(",")[0]) != normalized_street(street)):
                continue
            coord = match.get("coordinates") or {}
            lat, lon = float(coord["y"]), float(coord["x"])
            if -90 <= lat <= 90 and -180 <= lon <= 180:
                points.add((lat, lon))
        if len(points) == 1:
            lat, lon = points.pop()
            _cache_put(_GEOCODE_CACHE, key, (time.time(), lat, lon))
            return lat, lon
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return None
    return None


async def resolve_business_pin(address, city, state, lat=None, lon=None):
    if not address:
        return None, None, None
    if lat is not None or lon is not None:
        if (lat is None or lon is None or not math.isfinite(lat) or not math.isfinite(lon)
                or not -90 <= lat <= 90 or not -180 <= lon <= 180):
            from fastapi import HTTPException
            raise HTTPException(422, "Provide a valid latitude and longitude together.")
        return lat, lon, "pin"
    geo = await geocode_street_address(address, city, state)
    if not geo:
        geo = await census_address_coordinates(address, city, state)
    return (geo[0], geo[1], "address") if geo else (None, None, "pending")


async def business_location_update(previous, fields):
    """Re-resolve changed addresses without discarding an existing confirmed pin on unrelated edits."""
    merged = {**previous, **fields}
    address = re.sub(r"\s+", " ", str(merged.get("business_address") or "")).strip() or None
    old_address = re.sub(r"\s+", " ", str(previous.get("business_address") or "")).strip() or None
    location_changed = any(merged.get(k) != previous.get(k) for k in ("city", "location"))
    pin_supplied = fields.get("business_lat") is not None or fields.get("business_lon") is not None
    if address == old_address and not location_changed and not pin_supplied:
        return {}
    loc = str(merged.get("location") or "")
    match = re.search(r",\s*([A-Z]{2})\b", loc)
    state = match.group(1) if match else str(merged.get("state") or "")
    lat, lon, precision = await resolve_business_pin(
        address, str(fields.get("city") or (loc.split(",")[0] if "location" in fields else merged.get("city")) or ""), state,
        fields.get("business_lat") if pin_supplied else None,
        fields.get("business_lon") if pin_supplied else None,
    )
    return {"business_address": address, "business_lat": lat, "business_lon": lon,
            "business_geo_precision": precision, "business_map_url": build_business_map_url(address, lat, lon)}


def _infer_business_type_from_job(job: Dict[str, Any]) -> Tuple[str, str]:
    hay = f"{job.get('category') or ''} {job.get('title') or ''} {job.get('company') or ''}".lower()
    if any(k in hay for k in ("gas", "fuel", "exxon", "shell", "chevron", "bp ", "sunoco", "marathon")):
        return ("gas_station", "Gas Station")
    if any(k in hay for k in ("hotel", "motel", "inn", "suites", "lodge", "front desk", "housekeep")):
        return ("hotel", "Hotel / Motel")
    if any(k in hay for k in ("subway", "dunkin", "tropical", "restaurant", "cook", "kitchen", "bakery", "cafe", "coffee")):
        return ("subway_dunkin", "Food / Cafe / QSR")
    return ("corner_store", "Local Business")


def _classify_osm_element(tags: Dict[str, Any]) -> Tuple[str, str]:
    amenity = str(tags.get("amenity") or "").lower()
    shop = str(tags.get("shop") or "").lower()
    tourism = str(tags.get("tourism") or "").lower()
    name_brand = f"{tags.get('name') or ''} {tags.get('brand') or ''} {tags.get('cuisine') or ''}".lower()

    if amenity == "fuel":
        return ("gas_station", "Gas Station")
    if tourism in ("hotel", "motel"):
        return ("hotel", "Hotel / Motel")
    if re.search(r"\b(subway|dunkin|tropical|baskin|pizza|indian|curry|tandoor|biryani|cafe|coffee|donut|sandwich|grill)\b", name_brand) or amenity in ("fast_food", "cafe", "restaurant"):
        return ("subway_dunkin", "Food / Cafe / QSR")
    if shop in ("convenience", "supermarket", "grocery", "beverages", "alcohol", "tobacco", "variety_store", "kiosk"):
        return ("corner_store", "Corner Store / Market")
    return ("corner_store", "Local Business")


def _format_osm_address(tags: Dict[str, Any], fallback_city: str, fallback_state: str) -> str:
    street = " ".join(p for p in [tags.get("addr:housenumber"), tags.get("addr:street")] if p).strip()
    city = str(tags.get("addr:city") or fallback_city or "").strip()
    state = str(tags.get("addr:state") or fallback_state or "").strip()
    city_state = ", ".join(p for p in [city, state] if p)
    return ", ".join(p for p in [street, city_state] if p)


async def _fetch_nearby_nominatim_fallback(
    lat: float,
    lon: float,
    fallback_city: str,
    fallback_state: str,
) -> List[Dict[str, Any]]:
    """Fast bounded Nominatim fallback if Overpass throttles shared cloud IPs."""
    dlon, dlat = 0.09, 0.07
    viewbox = f"{lon - dlon},{lat + dlat},{lon + dlon},{lat - dlat}"
    headers = {"Accept": "application/json", "User-Agent": "DesiJobsUSA/1.0 (https://hireadesi.com)"}
    queries = [
        ("gas station", "gas_station", "Gas Station"),
        ("convenience store", "corner_store", "Corner Store / Market"),
        ("Subway", "subway_dunkin", "Food / Cafe / QSR"),
        ("Dunkin", "subway_dunkin", "Food / Cafe / QSR"),
        ("hotel", "hotel", "Hotel / Motel"),
    ]

    async def _one(client: httpx.AsyncClient, q: str, ckey: str, clabel: str):
        try:
            r = await client.get(
                "https://nominatim.openstreetmap.org/search",
                params={
                    "q": q,
                    "format": "jsonv2",
                    "limit": 6,
                    "viewbox": viewbox,
                    "bounded": 1,
                    "countrycodes": "us",
                    "addressdetails": 1,
                },
                headers=headers,
            )
            if r.status_code != 200:
                return []
            out = []
            for row in r.json() or []:
                name = str(row.get("name") or "").strip()
                if not name:
                    continue
                rlat = float(row["lat"])
                rlon = float(row["lon"])
                addr_d = row.get("address") or {}
                road = " ".join(p for p in [addr_d.get("house_number"), addr_d.get("road")] if p).strip()
                city = str(addr_d.get("city") or addr_d.get("town") or addr_d.get("village") or fallback_city or "").strip()
                state = str(addr_d.get("state") or fallback_state or "").strip()
                addr_txt = ", ".join(p for p in [road, city, state] if p)
                out.append({
                    "id": f"nom_{row.get('osm_type', 'n')}_{row.get('osm_id', len(out))}",
                    "name": name,
                    "brand": name,
                    "category_key": ckey,
                    "category_label": clabel,
                    "address": addr_txt or f"{fallback_city}, {fallback_state}".strip(", "),
                    "city": city,
                    "state": state,
                    "phone": "",
                    "lat": rlat,
                    "lon": rlon,
                    "distance_miles": round(_haversine_miles(lat, lon, rlat, rlon), 1),
                    "map_url": f"https://www.openstreetmap.org/?mlat={rlat}&mlon={rlon}#map=16/{rlat}/{rlon}",
                })
            return out
        except Exception:
            return []

    client = get_http_client()
    batches = await asyncio.gather(*[_one(client, q, ck, cl) for q, ck, cl in queries])

    merged: List[Dict[str, Any]] = []
    seen: set = set()
    for b in batches:
        for item in b:
            dk = f"{item['name'].lower()}|{item['address'].lower()[:35]}"
            if dk in seen:
                continue
            seen.add(dk)
            merged.append(item)
    merged.sort(key=lambda item: (item["distance_miles"], item["name"]))
    return merged


async def fetch_nearby_osm_businesses(
    lat: float,
    lon: float,
    radius_meters: int = 8000,
    fallback_city: str = "",
    fallback_state: str = "",
) -> Tuple[List[Dict[str, Any]], str]:
    """Query OpenStreetMap Overpass API (fast node query) with Nominatim fallback for nearby businesses."""
    clamped_radius = max(1000, min(int(radius_meters or 8000), 15000))
    cache_key = f"{round(lat, 2)}:{round(lon, 2)}:{clamped_radius}"
    now = time.time()
    cached = _OVERPASS_CACHE.get(cache_key)
    if cached and (now - cached[0]) < _OVERPASS_TTL_SECONDS:
        _OVERPASS_CACHE.move_to_end(cache_key)
        return (list(cached[1]), "overpass_cache")

    query = f"""
    [out:json][timeout:6];
    (
      node["amenity"="fuel"]["name"](around:{clamped_radius},{lat},{lon});
      node["shop"~"^(convenience|supermarket|grocery|beverages|alcohol)$"]["name"](around:{clamped_radius},{lat},{lon});
      node["brand"~"Subway|Dunkin",i](around:{clamped_radius},{lat},{lon});
      node["tourism"~"^(hotel|motel)$"]["name"](around:{clamped_radius},{lat},{lon});
    );
    out body 45;
    """.strip()

    raw_elements: List[Dict[str, Any]] = []
    source_used = "overpass_unavailable"
    client = get_http_client()
    for endpoint in _OVERPASS_ENDPOINTS:
        try:
            res = await client.post(
                endpoint,
                data={"data": query},
                headers={
                    "Accept": "application/json",
                    "User-Agent": "DesiJobsUSA/1.0 (https://hireadesi.com)",
                },
                timeout=7.0,
            )
            if res.status_code == 200:
                payload = res.json() or {}
                els = payload.get("elements")
                if isinstance(els, list) and els:
                    raw_elements = els
                    source_used = "overpass"
                    break
        except Exception:
            continue

    parsed: List[Dict[str, Any]] = []
    seen_names: set = set()
    for el in raw_elements:
        tags = el.get("tags") or {}
        name = str(tags.get("name") or tags.get("brand") or "").strip()
        if not name:
            continue
        el_lat = el.get("lat") or (el.get("center") or {}).get("lat")
        el_lon = el.get("lon") or (el.get("center") or {}).get("lon")
        if el_lat is None or el_lon is None:
            continue
        try:
            f_lat = float(el_lat)
            f_lon = float(el_lon)
        except (TypeError, ValueError):
            continue

        b_type, b_label = _classify_osm_element(tags)
        addr = _format_osm_address(tags, fallback_city, fallback_state)
        dedupe_key = f"{name.lower()}|{addr.lower()[:35]}"
        if dedupe_key in seen_names:
            continue
        seen_names.add(dedupe_key)

        dist = round(_haversine_miles(lat, lon, f_lat, f_lon), 1)
        parsed.append({
            "id": f"osm_{el.get('type', 'n')}_{el.get('id', len(parsed))}",
            "name": name,
            "brand": str(tags.get("brand") or name).strip(),
            "category_key": b_type,
            "category_label": b_label,
            "address": addr or f"{fallback_city}, {fallback_state}".strip(", "),
            "city": str(tags.get("addr:city") or fallback_city or "").strip(),
            "state": str(tags.get("addr:state") or fallback_state or "").strip(),
            "phone": str(tags.get("phone") or tags.get("contact:phone") or "").strip(),
            "lat": f_lat,
            "lon": f_lon,
            "distance_miles": dist,
            "map_url": f"https://www.openstreetmap.org/?mlat={f_lat}&mlon={f_lon}#map=16/{f_lat}/{f_lon}",
        })

    if not parsed:
        nom_items = await _fetch_nearby_nominatim_fallback(lat, lon, fallback_city, fallback_state)
        if nom_items:
            parsed = nom_items
            source_used = "nominatim"

    parsed.sort(key=lambda item: (item["distance_miles"], item["name"]))
    if parsed:
        _cache_put(_OVERPASS_CACHE, cache_key, (now, parsed))
    return (parsed, source_used)


def _format_job_opening_summary(job: Dict[str, Any], match_kind: str) -> Dict[str, Any]:
    emp_id = str(job.get("employer_id") or "")
    emp_user = store.users.get(emp_id) or {} if emp_id else {}
    poster_name = str(
        job.get("hiring_manager_name")
        or job.get("employer_name")
        or emp_user.get("name")
        or job.get("company")
        or "Hiring Manager"
    ).strip()
    cur = str(job.get("currency") or "$")
    s_min = job.get("min_salary") or job.get("salary_min")
    s_max = job.get("max_salary") or job.get("salary_max")
    period = str(job.get("salary_period") or "Month")
    salary_display = ""
    if s_min and s_max:
        salary_display = f"{cur}{int(s_min):,}–{cur}{int(s_max):,}/{period}"
    elif s_min:
        salary_display = f"{cur}{int(s_min):,}+/{period}"
    return {
        "id": str(job.get("id") or ""),
        "title": str(job.get("title") or "Open Role"),
        "company": str(job.get("company") or ""),
        "category": str(job.get("category") or ""),
        "location": str(job.get("location") or ""),
        "salary_display": salary_display,
        "employer_id": emp_id,
        "employer_name": poster_name,
        "employer_verified": bool(emp_user.get("is_verified", False)),
        "match_kind": match_kind,
        "href": f"/jobs/{job.get('id')}",
    }


def _business_matches_job_brand(biz: Dict[str, Any], job: Dict[str, Any]) -> bool:
    hay = f"{job.get('company') or ''} {job.get('title') or ''} {job.get('description') or ''}".lower()
    raw_name = str(biz.get("brand") or biz.get("name") or "").lower()
    tokens = [
        t for t in re.split(r"[^a-z0-9]+", raw_name)
        if len(t) >= 4 and t not in ("store", "market", "mart", "food", "station", "hotel", "motel", "mini", "quick", "shop", "plus", "express")
    ]
    return any(tok in hay for tok in tokens)


def _business_matches_job_category(biz_type: str, job: Dict[str, Any]) -> bool:
    cat_hay = f"{job.get('category') or ''} {job.get('title') or ''}".lower()
    if biz_type == "gas_station":
        return any(k in cat_hay for k in ("gas", "c-store", "convenience", "cashier", "corner", "clerk", "station"))
    if biz_type == "corner_store":
        return any(k in cat_hay for k in ("corner", "convenience", "c-store", "cashier", "grocery", "liquor", "store", "retail"))
    if biz_type == "subway_dunkin":
        return any(k in cat_hay for k in ("dunkin", "subway", "tropical", "restaurant", "cook", "kitchen", "server", "food", "barista", "cashier"))
    if biz_type == "hotel":
        return any(k in cat_hay for k in ("hotel", "motel", "front desk", "housekeep", "night audit"))
    return False


def attach_openings_and_posters(
    businesses: List[Dict[str, Any]],
    city: str,
    state_code: str,
    category_filter: str = "all",
    max_results: int = 12,
    center_lat: Optional[float] = None,
    center_lon: Optional[float] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Match nearby businesses + employer-mapped business street addresses to live active Desi Jobs openings."""
    from app.routers.categories import public_jobs
    active_jobs = list(public_jobs())
    active_jobs.sort(
        key=lambda j: str(j.get("created_at") or ""),
        reverse=True,
    )

    city_low = (city or "").strip().lower()
    state_low = (state_code or "").strip().lower()
    state_pat = re.compile(rf"\b{re.escape(state_low)}\b", re.IGNORECASE) if len(state_low) == 2 else None

    local_jobs: List[Dict[str, Any]] = []
    same_state_jobs: List[Dict[str, Any]] = []
    for j in active_jobs:
        j_loc = f"{j.get('city') or ''} {j.get('state') or ''} {j.get('location') or ''} {j.get('business_address') or ''}".lower()
        in_state = bool(state_pat and state_pat.search(j_loc)) if state_pat else False
        in_city = bool(city_low and city_low in j_loc)
        if in_city:
            local_jobs.append(j)
            same_state_jobs.append(j)
        elif in_state:
            same_state_jobs.append(j)

    candidate_pool = local_jobs if local_jobs else same_state_jobs

    enriched: List[Dict[str, Any]] = []
    mapped_seen: set = set()

    for biz in businesses:
        b_type = biz.get("category_key") or "corner_store"
        if category_filter and category_filter != "all" and b_type != category_filter:
            continue

        matched_openings: List[Dict[str, Any]] = []
        seen_job_ids: set = set()

        for j in candidate_pool:
            jid = str(j.get("id") or "")
            if not jid or jid in seen_job_ids:
                continue
            if not _business_matches_job_brand(biz, j):
                continue
            try:
                separation = _haversine_miles(float(biz["lat"]), float(biz["lon"]),
                                              float(j["business_lat"]), float(j["business_lon"]))
            except (KeyError, TypeError, ValueError):
                continue
            if j.get("business_geo_precision") in ("address", "pin") and separation <= 0.12:
                seen_job_ids.add(jid)
                matched_openings.append(_format_job_opening_summary(j, "exact_business"))
                if len(matched_openings) >= 2:
                    break

        enriched.append({
            **biz,
            "has_opening": len(matched_openings) > 0,
            "openings_count": len(matched_openings),
            "openings": matched_openings,
        })

    # Prioritize employer-mapped addresses and direct brand openings first, then closest distance
    enriched.sort(
        key=lambda item: (
            0 if item.get("is_mapped_opening") else 1,
            0 if any(o.get("match_kind") in ("mapped_address", "exact_business") for o in item.get("openings") or []) else 1,
            0 if item.get("has_opening") else 1,
            item.get("distance_miles", 999),
        )
    )

    local_opening_cards = [_format_job_opening_summary(j, "local_city") for j in candidate_pool[:6]]
    return (enriched[:max(1, max_results)], local_opening_cards)


def get_mapped_opening_businesses(center_lat=None, center_lon=None, radius_m=8000):
    """Group approved, precisely located openings by business within the requested radius."""
    import hashlib

    if center_lat is None or center_lon is None:
        return []
    groups = {}
    from app.routers.categories import public_jobs
    jobs = sorted(public_jobs(), key=lambda j: str(j.get("created_at") or ""), reverse=True)
    for job in jobs:
        if job.get("status") != "active" or job.get("moderation_status", "approved") != "approved":
            continue
        if job.get("business_geo_precision") not in ("address", "pin"):
            continue
        address = str(job.get("business_address") or "").strip()
        company = str(job.get("company") or "").strip()
        try:
            lat, lon = float(job["business_lat"]), float(job["business_lon"])
            if not address or not company or not (-90 <= lat <= 90 and -180 <= lon <= 180):
                continue
            distance = _haversine_miles(center_lat, center_lon, lat, lon)
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if distance * 1609.344 > radius_m:
            continue
        label = str(job.get("category") or "Other").strip()
        category_id = str(job.get("category_id") or hashlib.sha256(label.casefold().encode()).hexdigest()[:12])
        category_key = "job:" + category_id
        identity = " ".join((company + "|" + address).casefold().split())
        if identity not in groups:
            groups[identity] = {
                "id": "mapped_" + hashlib.sha256(identity.encode()).hexdigest()[:20],
                "name": company, "brand": company, "category_key": category_key,
                "category_label": label, "category_keys": [], "categories": [],
                "address": address, "city": str(job.get("city") or ""),
                "state": str(job.get("state") or ""), "lat": lat, "lon": lon,
                "distance_miles": round(distance, 1), "map_url": build_business_map_url(address, lat, lon),
                "is_mapped_opening": True, "has_opening": True, "openings": [],
            }
        group = groups[identity]
        if category_key not in group["category_keys"]:
            group["category_keys"].append(category_key)
            group["categories"].append({"key": category_key, "label": label})
        group["openings"].append(_format_job_opening_summary(job, "mapped_address"))
        group["openings_count"] = len(group["openings"])
    return sorted(groups.values(), key=lambda item: item["distance_miles"])
