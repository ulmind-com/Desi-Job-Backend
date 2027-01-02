import asyncio
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from app.routers import admin, chat
from app.services.seed_service import InMemoryStore
from app.services import telemetry_service


def make_store():
    store = InMemoryStore()
    store.users = {uid: {"id": uid} for uid in ("a", "b", "c", "d")}
    store.conversations = {
        "ab": {"id": "ab", "participants": ["a", "b"], "last_message": "private"},
        "cd": {"id": "cd", "participants": ["c", "d"]},
        "legacy": {"id": "legacy", "participants": ["c", "d"]},
    }
    store.chat_messages = {
        "ab": [{"sender_id": "a"}, {"sender_id": "b"}, {"sender_id": "admin", "is_admin": True}],
        "cd": [{"sender_id": "c"}],
        "legacy": [{"sender_id": "a"}],
        "orphan": [{"sender_id": "a"}],
    }
    store.users["b"]["chat_quota"] = {"unlocked_partner_ids": ["a", "c"]}
    return store


class ChatDeletionTests(unittest.IsolatedAsyncioTestCase):
    def test_cascade_removes_entire_threads_and_preserves_others(self):
        store = make_store()
        result = store.purge_user_cascade("a")
        self.assertEqual(result["deleted_conversations"], 2)
        self.assertEqual(result["deleted_messages"], 5)
        self.assertEqual(set(store.conversations), {"cd"})
        self.assertEqual(set(store.chat_messages), {"cd"})
        self.assertEqual(store.users["b"]["chat_quota"]["unlocked_partner_ids"], ["c"])

    def test_startup_removes_legacy_orphans(self):
        store = make_store()
        del store.users["a"]
        self.assertTrue(store.purge_orphaned_chat_data())
        self.assertEqual(set(store.conversations), {"cd"})
        self.assertEqual(set(store.chat_messages), {"cd"})

    async def test_deleted_token_rejected(self):
        with patch.object(telemetry_service, "store", make_store()):
            valid, _ = telemetry_service.validate_and_touch_session({"sub": "deleted"})
            self.assertFalse(valid)

    async def test_admin_delete_requires_database_and_retries(self):
        store = make_store()
        with patch.object(admin, "store", store), patch.object(admin.db_manager, "is_connected", False):
            with self.assertRaises(HTTPException) as error:
                await admin.admin_delete_user("a", {"email": "admin"})
            self.assertEqual(error.exception.status_code, 503)
            self.assertIn("a", store.users)

        attempts = 0

        async def persist():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("database unavailable")

        with patch.object(admin, "store", store), patch.object(admin.db_manager, "is_connected", True), \
                patch.object(admin.db_manager, "db", object()), \
                patch.object(store, "persist_user_deletion", persist), patch.object(store, "save_state"):
            with self.assertRaises(HTTPException):
                await admin.admin_delete_user("a", {"email": "admin"})
            self.assertNotIn("a", store.users)
            result = await admin.admin_delete_user("a", {"email": "admin"})
            self.assertEqual(result["deleted_conversations"], 2)
            self.assertNotIn("a", store.pending_user_deletions)

    async def test_core_writes_cannot_restore_old_snapshot(self):
        store = make_store()
        started, release = asyncio.Event(), asyncio.Event()
        writes = []

        class Collection:
            async def replace_one(self, query, document, upsert):
                if not writes:
                    started.set()
                    await release.wait()
                writes.append(document["state"])

        class Database:
            app_state = Collection()

        with patch("app.services.seed_service.db_manager.is_connected", True), \
                patch("app.services.seed_service.db_manager.db", Database()):
            old = asyncio.create_task(store.save_to_mongo(scope="core", strict=True))
            await started.wait()
            store.purge_user_cascade("a")
            new = asyncio.create_task(store.save_to_mongo(scope="core", strict=True))
            release.set()
            await asyncio.gather(old, new)
        self.assertIn("a", writes[0]["users"])
        self.assertNotIn("a", writes[-1]["users"])
        self.assertNotIn("ab", writes[-1]["chat_messages"])


if __name__ == "__main__":
    unittest.main()
