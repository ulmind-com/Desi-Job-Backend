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
    if clean:
        return f"https://www.google.com/maps/search/?api=1&query={quote_plus(clean)}"
    if lat is not None and lon is not None:
        return f"https://www.google.com/maps/search/?api=1&query={lat},{lon}"
    return None


async def geocode_street_address(
    address: Optional[str],
    city: str = "",
    state_code: str = "",
) -> Optional[Tuple[float, float]]:
    """Geocode an optional full street address into (lat, lon) via Nominatim with 7-day cache."""
    clean = re.sub(r"\s+", " ", str(address or "")).strip()
    if len(clean) < 5:
        return None
    query = clean
    if city and city.lower() not in clean.lower():
        query = f"{query}, {city}"
    if state_code and state_code.lower() not in clean.lower():
        query = f"{query}, {state_code}"
    if "usa" not in query.lower():
        query = f"{query}, USA"

    cache_key = f"addr:{query.lower()}"
    now = time.time()
    cached = _GEOCODE_CACHE.get(cache_key)
    if cached and (now - cached[0]) < _GEOCODE_TTL_SECONDS:
        _GEOCODE_CACHE.move_to_end(cache_key)
        return (cached[1], cached[2])

    try:
        client = get_http_client()
        res = await client.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": query, "format": "jsonv2", "limit": 1, "countrycodes": "us"},
            headers={
                "Accept": "application/json",
                "User-Agent": "DesiJobsUSA/1.0 (https://hireadesi.com)",
            },
            timeout=3.5,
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
    return await geocode_us_city_state(city, state_code)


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
    active_jobs = [
        j for j in store.jobs.values()
        if j.get("status") == "active" and j.get("moderation_status", "approved") == "approved"
    ]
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

    # Include businesses whose posters entered an optional street address on /post-job
    for j in active_jobs:
        addr = str(j.get("business_address") or "").strip()
        if not addr:
            continue
        j_lat = j.get("business_lat")
        j_lon = j.get("business_lon")
        j_loc = f"{j.get('city') or ''} {j.get('state') or ''} {j.get('location') or ''} {addr}".lower()
        in_city = bool(city_low and city_low in j_loc)
        in_state = bool(state_pat and state_pat.search(j_loc)) if state_pat else False

        dist_mi: Optional[float] = None
        if center_lat is not None and center_lon is not None and j_lat is not None and j_lon is not None:
            try:
                dist_mi = round(_haversine_miles(center_lat, center_lon, float(j_lat), float(j_lon)), 1)
            except (TypeError, ValueError):
                dist_mi = None

        within_local_map = (dist_mi is not None and dist_mi <= 30.0) or in_city or in_state or (not city_low and not state_low)
        if not within_local_map:
            continue

        b_type, b_label = _infer_business_type_from_job(j)
        if category_filter and category_filter != "all" and b_type != category_filter:
            continue

        comp_name = str(j.get("company") or j.get("title") or "Local Business").strip()
        m_key = f"{comp_name.lower()}|{addr.lower()[:35]}"
        if m_key in mapped_seen:
            continue
        mapped_seen.add(m_key)

        opening_summary = _format_job_opening_summary(j, "mapped_address")
        enriched.append({
            "id": f"mapped_{j.get('id')}",
            "name": comp_name,
            "brand": comp_name,
            "category_key": b_type,
            "category_label": b_label,
            "address": addr,
            "city": str(j.get("city") or ""),
            "state": str(j.get("state") or ""),
            "phone": "",
            "lat": float(j_lat) if j_lat is not None else (center_lat or 0.0),
            "lon": float(j_lon) if j_lon is not None else (center_lon or 0.0),
            "distance_miles": dist_mi if dist_mi is not None else (0.5 if in_city else 5.0),
            "map_url": j.get("business_map_url") or build_business_map_url(addr, j_lat, j_lon),
            "is_mapped_opening": True,
            "has_opening": True,
            "openings_count": 1,
            "openings": [opening_summary],
        })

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
            if _business_matches_job_brand(biz, j):
                seen_job_ids.add(jid)
                matched_openings.append(_format_job_opening_summary(j, "exact_business"))
                if len(matched_openings) >= 2:
                    break

        if not matched_openings:
            for j in candidate_pool:
                jid = str(j.get("id") or "")
                if not jid or jid in seen_job_ids:
                    continue
                if _business_matches_job_category(b_type, j):
                    seen_job_ids.add(jid)
                    matched_openings.append(_format_job_opening_summary(j, "local_category"))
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


def get_mapped_opening_businesses(
    center_lat: Optional[float] = None,
    center_lon: Optional[float] = None,
    category_filter: str = "all",
    max_results: int = 12,
) -> List[Dict[str, Any]]:
    """Return active approved jobs that supplied an optional street business_address so they appear on the bottom map/openings strip."""
    active_jobs = [
        j for j in store.jobs.values()
        if j.get("status") == "active"
        and j.get("moderation_status", "approved") == "approved"
        and str(j.get("business_address") or "").strip()
    ]
    active_jobs.sort(key=lambda j: str(j.get("created_at") or ""), reverse=True)

    mapped: List[Dict[str, Any]] = []
    seen: set = set()
    for j in active_jobs:
        addr = str(j.get("business_address") or "").strip()
        b_type, b_label = _infer_business_type_from_job(j)
        if category_filter and category_filter != "all" and b_type != category_filter:
            continue
        comp_name = str(j.get("company") or j.get("title") or "Local Business").strip()
        dk = f"{comp_name.lower()}|{addr.lower()[:35]}"
        if dk in seen:
            continue
        seen.add(dk)
        j_lat = j.get("business_lat")
        j_lon = j.get("business_lon")
        dist: Optional[float] = None
        if center_lat is not None and center_lon is not None and j_lat is not None and j_lon is not None:
            try:
                dist = round(_haversine_miles(center_lat, center_lon, float(j_lat), float(j_lon)), 1)
            except (TypeError, ValueError):
                dist = None
        mapped.append({
            "id": f"mapped_{j.get('id')}",
            "name": comp_name,
            "brand": comp_name,
            "category_key": b_type,
            "category_label": b_label,
            "address": addr,
            "city": str(j.get("city") or ""),
            "state": str(j.get("state") or ""),
            "phone": "",
            "lat": float(j_lat) if j_lat is not None else 0.0,
            "lon": float(j_lon) if j_lon is not None else 0.0,
            "distance_miles": dist,
            "map_url": j.get("business_map_url") or build_business_map_url(addr, j_lat, j_lon),
            "is_mapped_opening": True,
            "has_opening": True,
            "openings_count": 1,
            "openings": [_format_job_opening_summary(j, "mapped_address")],
        })
        if len(mapped) >= max(1, max_results):
            break
    return mapped
