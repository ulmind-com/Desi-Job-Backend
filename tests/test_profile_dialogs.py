import unittest
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from app.routers.users import RecommendationRequestInput, recommendation_candidates, request_recommendation
from app.services.profile_photo_options import PHOTO_OPTIONS
from app.services.profile_sections import validate_entries
from app.services.seed_service import store


class ProfileOptionsTests(unittest.TestCase):
    def test_photo_options_and_new_sections(self):
        self.assertEqual(len({a["id"] for a in PHOTO_OPTIONS["avatars"]}), len(PHOTO_OPTIONS["avatars"]))
        self.assertEqual({f["key"] for f in PHOTO_OPTIONS["frames"]}, {"original", "open", "hiring"})
        for key in ("career_breaks", "connected_apps"):
            result = validate_entries(key, [{"fields": {"title": "Example"}}], [])
            self.assertEqual(result[0]["fields"]["title"], "Example")


class RecommendationRequestTests(unittest.IsolatedAsyncioTestCase):
    async def test_search_and_request(self):
        users = {"a": {"id": "a", "name": "Alex"}, "b": {"id": "b", "name": "Blair"}}
        with patch.dict(store.users, users, clear=True), patch.dict(store.notifications, {}, clear=True), \
             patch.object(store, "save_to_mongo", new_callable=AsyncMock), patch.object(store, "save_state"):
            self.assertEqual(await recommendation_candidates("Bl", {"sub": "a"}), [{"id": "b", "name": "Blair", "headline": ""}])
            await request_recommendation(RecommendationRequestInput(recipient_id="b"), {"sub": "a"})
            self.assertEqual(len(store.notifications), 1)
            with self.assertRaises(HTTPException) as duplicate:
                await request_recommendation(RecommendationRequestInput(recipient_id="b"), {"sub": "a"})
            self.assertEqual(duplicate.exception.status_code, 409)
            with self.assertRaises(HTTPException):
                await request_recommendation(RecommendationRequestInput(recipient_id="a"), {"sub": "a"})
