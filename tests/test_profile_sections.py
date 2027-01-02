import unittest
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from app.services.profile_sections import profile_sections, validate_entries
from app.routers.users import ProfileSectionUpdate, update_profile_section
from app.services.seed_service import store


class ProfileSectionTests(unittest.TestCase):
    def test_legacy_is_stable_and_private_sections_require_save(self):
        user = {"id": "u1"}
        resumes = [{"is_default": True, "data": {
            "experience": [{"title": "Clerk", "company": "Shop", "responsibilities": ["Serve customers"]}],
            "projects": [{"title": "Private project"}],
        }}]
        owner = profile_sections(user, resumes)
        public = profile_sections(user, resumes, owner=False)
        self.assertEqual(owner["experience"], public["experience"])
        self.assertEqual(owner["experience"][0]["fields"]["description"], "Serve customers")
        self.assertTrue(owner["projects"])
        self.assertFalse(public["projects"])
        user["editable_sections"] = {"experience": [], "projects": owner["projects"]}
        self.assertFalse(profile_sections(user, resumes)["experience"])
        self.assertTrue(profile_sections(user, resumes, owner=False)["projects"])

    def test_validation_and_stable_ids(self):
        existing = [{"id": "existing", "fields": {"title": "Clerk", "company": "Shop"}}]
        saved = validate_entries("experience", [
            {"id": "existing", "fields": {"title": "Manager", "company": "Shop"}},
            {"fields": {"title": "Cashier", "company": "Store"}},
        ], existing)
        self.assertEqual(saved[0]["id"], "existing")
        self.assertNotEqual(saved[1]["id"], "existing")
        for key, entries in [
            ("unknown", []),
            ("experience", [{"id": "other", "fields": {"title": "A", "company": "B"}}]),
            ("experience", [{"fields": {"title": "A"}}]),
            ("featured", [{"fields": {"title": "A", "url": "javascript:alert(1)"}}]),
            ("featured", [{"fields": {"title": "A", "unexpected": "x"}}]),
        ]:
            with self.assertRaises(ValueError):
                validate_entries(key, entries, existing)


class ProfileSectionEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def test_save_and_failed_write_rollback(self):
        user = {"id": "test-profile"}
        with patch.dict(store.users, {"test-profile": user}), patch.object(store, "resumes", {}), \
             patch.object(store, "save_to_mongo", new_callable=AsyncMock) as persist, \
             patch.object(store, "save_state"):
            response = await update_profile_section("projects", ProfileSectionUpdate(entries=[
                {"fields": {"title": "Project"}}
            ]), {"sub": "test-profile"})
            self.assertEqual(user["editable_sections"]["projects"], response["entries"])
            persist.side_effect = RuntimeError("offline")
            with self.assertRaises(HTTPException) as error:
                await update_profile_section("projects", ProfileSectionUpdate(entries=[]), {"sub": "test-profile"})
            self.assertEqual(error.exception.status_code, 503)
            self.assertEqual(user["editable_sections"]["projects"], response["entries"])
