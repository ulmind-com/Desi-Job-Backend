"""Refresh state OSM extracts into independent, atomically replaced SQLite indexes.

Requires curl and osmium-tool. Run with --state delaware for a single extract.
"""
import argparse
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import urllib.request

INDEX = "https://download.geofabrik.de/north-america/us/index.html"
PATTERN = re.compile(r'https://download\.geofabrik\.de/north-america/us/([a-z-]+)/\1-latest\.osm\.pbf')
FILTERS = (
    "nwr/shop", "nwr/craft", "nwr/office",
    "nwr/amenity=fuel,fast_food,cafe,restaurant,bar,pub,marketplace",
    "nwr/tourism=hotel,motel,guest_house,hostel",
    "n/place=city,town,village,hamlet,suburb",
)


def category(tags):
    # Keep existing filter keys compatible with older state indexes.
    if tags.get("amenity") == "fuel":
        return "gas_station", "Gas Station"
    if tags.get("tourism") in ("hotel", "motel"):
        return "hotel", "Hotel / Motel"
    if tags.get("shop") in ("convenience", "supermarket", "grocery", "variety_store", "kiosk"):
        return "corner_store", "Store / Market"
    if tags.get("amenity") in ("fast_food", "cafe", "restaurant") and re.search(
        r"\b(subway|dunkin)\b", str(tags.get("brand", "")) + " " + str(tags.get("name", "")), re.I
    ):
        return "subway_dunkin", "Food / Cafe / QSR"
    for key in ("shop", "craft", "office", "amenity", "tourism"):
        value = str(tags.get(key) or "").strip()
        if value and value not in ("yes", "no"):
            return "osm:" + key + ":" + value, value.replace("_", " ").title()
    return None


def request(url, method="GET"):
    return urllib.request.urlopen(urllib.request.Request(
        url, method=method, headers={"User-Agent": "HireADesi-OSM-Importer/1.0"}
    ), timeout=120)


def center(coords):
    if isinstance(coords[0], (float, int)):
        return [coords]
    return [point for part in coords for point in center(part)]


def import_state(state, url, root, rebuild=False):
    with request(url, "HEAD") as response:
        version = response.headers.get("Last-Modified", "") + "|" + response.headers.get("ETag", "")
    target = root / (state + ".sqlite")
    if not rebuild and target.exists() and target.with_suffix(".version").exists() and version != "|" and target.with_suffix(".version").read_text() == version:
        return
    with tempfile.TemporaryDirectory(dir=root) as temp:
        temp = Path(temp)
        source, filtered = temp / "source.osm.pbf", temp / "filtered.osm.pbf"
        subprocess.run(["curl", "-fLsS", "--retry", "3", "-o", str(source), url], check=True)
        subprocess.run(["osmium", "tags-filter", str(source), *FILTERS, "-o", str(filtered)], check=True)
        source.unlink()
        db_path = temp / "index.sqlite"
        with sqlite3.connect(db_path) as db:
            db.executescript("""
                CREATE TABLE places (id TEXT PRIMARY KEY, name TEXT, category TEXT, label TEXT,
                    lat REAL, lon REAL, address TEXT);
                CREATE INDEX places_location ON places(lat, lon);
                CREATE INDEX places_address ON places(address COLLATE NOCASE);
                CREATE TABLE cities (name TEXT, lat REAL, lon REAL);
                CREATE INDEX city_name ON cities(name COLLATE NOCASE);
            """)
            process = subprocess.Popen([
                "osmium", "export", str(filtered), "-i", "sparse_file_array," + str(temp / "locations"),
                "-u", "type_id", "-f", "geojsonseq", "--attributes=type,id"
            ], stdout=subprocess.PIPE)
            count = 0
            try:
                for line in process.stdout:
                    feature = json.loads(line.lstrip(b"\x1e"))
                    tags = feature.get("properties") or {}
                    geometry = feature.get("geometry") or {}
                    if geometry.get("type") == "GeometryCollection" or not geometry.get("coordinates"):
                        continue
                    points = center(geometry["coordinates"])
                    if not points:
                        continue
                    lon = sum(p[0] for p in points) / len(points)
                    lat = sum(p[1] for p in points) / len(points)
                    name = tags.get("name") or tags.get("brand")
                    if tags.get("place") and name:
                        db.execute("INSERT INTO cities VALUES (?,?,?)", (name, lat, lon))
                    kind = category(tags)
                    if not kind or not name:
                        continue
                    address = ", ".join(str(x) for x in [
                        " ".join(str(tags[k]) for k in ("addr:housenumber", "addr:street") if tags.get(k)),
                        tags.get("addr:city"), tags.get("addr:state")
                    ] if x)
                    osm_id = str(feature.get("id") or tags.get("@id") or "")
                    if not osm_id:
                        continue
                    db.execute("INSERT OR REPLACE INTO places VALUES (?,?,?,?,?,?,?)",
                               (osm_id, name, *kind, lat, lon, address))
                    count += 1
                    if count % 10000 == 0:
                        db.commit()
                if process.wait() != 0:
                    raise RuntimeError("osmium export failed")
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
        if count == 0:
            raise RuntimeError("Empty extract: " + state)
        os.replace(db_path, target)
        target.with_suffix(".version").write_text(version)
        logging.info("%s: %s businesses", state, count)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", default="/opt/desi-jobs-data/nearby")
    parser.add_argument("--state")
    parser.add_argument("--rebuild", action="store_true", help="Rebuild even if the upstream extract is unchanged")
    args = parser.parse_args()
    root = Path(args.directory)
    root.mkdir(parents=True, exist_ok=True)
    with request(INDEX) as response:
        states = sorted(set(PATTERN.findall(response.read().decode())))
    if len(states) < 50:
        raise RuntimeError("Unexpected Geofabrik state directory")
    if args.state:
        if args.state not in states:
            raise ValueError("Unknown state")
        states = [args.state]
    failed = []
    for state in states:
        try:
            import_state(state, f"https://download.geofabrik.de/north-america/us/{state}/{state}-latest.osm.pbf", root, args.rebuild)
        except Exception:
            logging.exception("Import failed for %s", state)
            failed.append(state)
    if failed:
        raise SystemExit("Failed states: " + ", ".join(failed))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    main()
