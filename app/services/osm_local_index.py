"""Read-only searches against Geofabrik state indexes."""
import math
import os
from pathlib import Path
import sqlite3
import re

ROOT = Path(os.environ.get("NEARBY_OSM_DIRECTORY", "/opt/desi-jobs-data/nearby"))


def indexes():
    return sorted(ROOT.glob("*.sqlite")) if ROOT.is_dir() else []


def connect(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)


def city_coordinates(city, state_name=""):
    if not city:
        return None
    paths = indexes()
    slug = state_name.lower().replace(" ", "-")
    if slug:
        paths = [p for p in paths if p.stem == slug]
    for path in paths:
        with connect(path) as db:
            row = db.execute("SELECT lat,lon FROM cities WHERE name=? COLLATE NOCASE LIMIT 1", (city,)).fetchone()
        if row:
            return row
    return None


def address_coordinates(address, city, state_name):
    """Find a unique, exact street match in the local state extract."""
    if not address or not city or not re.fullmatch(r"[A-Za-z ]+", state_name or ""):
        return None
    street = address.split(",")[0].strip()
    number = re.match(r"^([0-9]+[A-Za-z]?)\s+", street)
    if not number:
        return None
    normalize = lambda s: " ".join(re.findall(r"[a-z0-9]+", s.casefold()))
    wanted = normalize(street)
    path = ROOT / (state_name.lower().replace(" ", "-") + ".sqlite")
    if not path.is_file():
        return None
    matches = set()
    with connect(path) as db:
        rows = db.execute(
            "SELECT address,lat,lon FROM places WHERE address LIKE ? COLLATE NOCASE",
            (number.group(1) + " %",),
        )
        for candidate, lat, lon in rows:
            parts = (candidate or "").split(",")
            if len(parts) < 2 or normalize(parts[0]) != wanted:
                continue
            if normalize(city) != normalize(parts[1]):
                continue
            matches.add((float(lat), float(lon)))
            if len(matches) > 1:
                return None
    return next(iter(matches)) if matches else None


def search(lat, lon, radius, category, limit, include_categories=False):
    delta_lat = radius / 110_500
    delta_lon = min(180, delta_lat / max(0.001, math.cos(math.radians(lat))))
    found = []
    categories = {}
    paths = indexes()
    for path in paths:
        with connect(path) as db:
            sql = "SELECT id,name,category,label,lat,lon,address FROM places WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?"
            args = [lat - delta_lat, lat + delta_lat, lon - delta_lon, lon + delta_lon]
            if category != "all" and not include_categories:
                sql += " AND category=?"
                args.append(category)
            for ident, name, kind, label, plat, plon, address in db.execute(sql, args):
                a = math.sin(math.radians(plat - lat) / 2) ** 2 + math.cos(math.radians(lat)) * math.cos(math.radians(plat)) * math.sin(math.radians(plon - lon) / 2) ** 2
                miles = 3958.8 * 2 * math.asin(min(1, math.sqrt(a)))
                if miles * 1609.344 > radius:
                    continue
                categories[kind] = {"key": kind, "label": label}
                if category != "all" and kind != category:
                    continue
                found.append({
                    "id": "osm_" + ident, "name": name, "category_key": kind, "category_label": label,
                    "address": address or "", "lat": plat, "lon": plon,
                    "distance_miles": round(miles, 1),
                    "map_url": f"https://www.openstreetmap.org/?mlat={plat}&mlon={plon}#map=16/{plat}/{plon}",
                })
    found.sort(key=lambda item: item["distance_miles"])
    result = (found[:limit], "geofabrik_local" if paths else "local_index_unavailable")
    return (*result, sorted(categories.values(), key=lambda c: c["label"])) if include_categories else result



def nearest_city(lat, lon):
    best = None
    for path in indexes():
        with connect(path) as db:
            for name, clat, clon in db.execute(
                "SELECT name,lat,lon FROM cities WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?",
                (lat - 0.4, lat + 0.4, lon - 0.6, lon + 0.6),
            ):
                distance = (clat - lat) ** 2 + ((clon - lon) * math.cos(math.radians(lat))) ** 2
                if best is None or distance < best[0]:
                    best = (distance, name, path.stem)
    return (best[1], best[2]) if best else None
