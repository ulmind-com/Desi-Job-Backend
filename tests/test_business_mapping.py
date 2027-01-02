import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
import httpx

from fastapi import HTTPException
from app.services import nearby_business_service as service
from app.services import osm_local_index as index


class BusinessMappingTests(unittest.IsolatedAsyncioTestCase):
    async def test_pin_validation_and_update(self):
        self.assertEqual(await service.resolve_business_pin("12 Main St", "Town", "NY", 40, -73),
                         (40, -73, "pin"))
        with self.assertRaises(HTTPException):
            await service.resolve_business_pin("12 Main St", "Town", "NY", 40, None)
        with self.assertRaises(HTTPException):
            await service.resolve_business_pin("12 Main St", "Town", "NY", float("nan"), -73)
        original = {"business_address": "12 Main St", "city": "Town", "location": "Town, NY",
                    "business_lat": 40, "business_lon": -73, "business_geo_precision": "pin"}
        self.assertEqual(await service.business_location_update(original, {"business_address": "12 Main St"}), {})
        with patch.object(service, "geocode_street_address", return_value=None), \
                patch.object(service, "census_address_coordinates", return_value=None):
            result = await service.business_location_update(original, {"business_address": "14 Main St"})
        self.assertEqual(result["business_geo_precision"], "pending")
        self.assertIsNone(result["business_lat"])
        cleared = await service.business_location_update(original, {"business_address": None})
        self.assertIsNone(cleared["business_geo_precision"])

    async def test_census_match_requires_same_street_city_and_state(self):
        match = {"matchedAddress": "12 MAIN ST, TOWN, NY, 10001",
                 "addressComponents": {"streetName": "MAIN", "city": "TOWN", "state": "NY"},
                 "coordinates": {"x": -73, "y": 40}}
        response = httpx.Response(200, json={"result": {"addressMatches": [match]}},
                                  request=httpx.Request("GET", "https://example.org"))
        client = Mock(get=AsyncMock(return_value=response))
        with patch("app.routers.content.get_cms_section", new=AsyncMock(return_value={})), \
                patch.object(service, "get_http_client", return_value=client):
            self.assertEqual(await service.census_address_coordinates("12 Main Street", "Town", "NY"), (40, -73))
            self.assertIsNone(await service.census_address_coordinates("12 Main Avenue", "Town", "NY"))
            self.assertIsNone(await service.census_address_coordinates("12 Main Street", "Other", "NY"))

    def test_grouping_and_radius(self):
        def job(id, lat, category, precision="pin", status="active"):
            return dict(id=id, title="Worker", company="Tea Shop", business_address="12 Main St",
                        business_lat=lat, business_lon=-73, business_geo_precision=precision,
                        category=category, status=status, moderation_status="approved")
        jobs = {j["id"]: j for j in [job("1", 40, "Barista"), job("2", 40, "Cashier"),
                                    job("3", 42, "Barista"), job("4", 40, "Barista", "pending"),
                                    job("5", 40, "Barista", status="closed")]}
        with patch.object(service.store, "jobs", jobs):
            groups = service.get_mapped_opening_businesses(40, -73, 8000)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["openings_count"], 2)
        self.assertEqual(len(groups[0]["category_keys"]), 2)

    def test_local_address_and_categories(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "new-york.sqlite"
            with sqlite3.connect(path) as db:
                db.executescript("""CREATE TABLE places(id TEXT,name TEXT,category TEXT,label TEXT,lat REAL,lon REAL,address TEXT);
                                    CREATE TABLE cities(name TEXT,lat REAL,lon REAL);""")
                db.execute("INSERT INTO places VALUES (?,?,?,?,?,?,?)",
                           ("1", "Tea House", "osm:amenity:cafe", "Cafe", 40, -73, "12 Main St, Town, NY"))
            with patch.object(index, "ROOT", Path(temp)):
                self.assertEqual(index.address_coordinates("12 Main St", "Town", "New York"), (40, -73))
                self.assertIsNone(index.address_coordinates("12 Main St", "Elsewhere", "New York"))
                items, source, categories = index.search(40, -73, 8000, "all", 10, True)
                self.assertEqual(len(items), 1)
                self.assertEqual(categories[0]["key"], "osm:amenity:cafe")
