import unittest
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from app.services.seed_service import store
from app.services.profile_community import community_view
from app.routers.users import (
    EndorsementRequest, RecommendationRequest, RecommendationStatusRequest,
    set_skill_endorsement, write_recommendation, review_recommendation, delete_recommendation,
)


class CommunityTests(unittest.IsolatedAsyncioTestCase):
    async def test_endorsement_and_recommendation_permissions(self):
        users = {
            "owner": {"id": "owner", "name": "Owner", "skills": ["Cashier"]},
            "author": {"id": "author", "name": "Author"},
            "other": {"id": "other", "name": "Other"},
        }
        with patch.object(store, "users", users), patch.object(store, "notifications", {}), \
             patch.object(store, "save_to_mongo", new_callable=AsyncMock), patch.object(store, "save_state"):
            with self.assertRaises(HTTPException):
                await set_skill_endorsement("owner", EndorsementRequest(skill="Cashier", endorsed=True), {"sub": "owner"})
            result = await set_skill_endorsement("owner", EndorsementRequest(skill="Cashier", endorsed=True), {"sub": "author"})
            self.assertEqual(result["skills"][0]["count"], 1)
            result = await write_recommendation("owner", RecommendationRequest(text="A reliable and thoughtful colleague."), {"sub": "author"})
            rec_id = result["recommendations"][0]["id"]
            self.assertFalse(community_view(users["owner"], "other")["recommendations"])
            with self.assertRaises(HTTPException):
                await review_recommendation("owner", rec_id, RecommendationStatusRequest(status="visible"), {"sub": "author"})
            await review_recommendation("owner", rec_id, RecommendationStatusRequest(status="visible"), {"sub": "owner"})
            self.assertEqual(len(community_view(users["owner"], "other")["recommendations"]), 1)
            with self.assertRaises(HTTPException):
                await delete_recommendation("owner", rec_id, {"sub": "other"})
            await delete_recommendation("owner", rec_id, {"sub": "author"})
            self.assertFalse(users["owner"]["profile_recommendations"])
