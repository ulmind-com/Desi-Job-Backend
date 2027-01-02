import unittest
from unittest.mock import patch

from fastapi import HTTPException
from app.routers import chat
from app.services.seed_service import store


class ChatInboxTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        users = {uid: {"id": uid, "name": name} for uid, name in
                 [("a", "Alice"), ("b", "Bob"), ("c", "Carol")]}
        conversations = {
            "ab": {"id": "ab", "participants": ["a", "b"], "job_id": "job1",
                   "job_title": "Chef", "unread": {"a": 2}, "last_message": "Interview"},
            "ac": {"id": "ac", "participants": ["a", "c"], "unread": {}, "last_message": "Hello"},
        }
        for name, value in [("users", users), ("conversations", conversations), ("jobs", {})]:
            p = patch.object(store, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(store, "save_state")
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(chat, "get_chat_quota_status", return_value={})
        p.start()
        self.addCleanup(p.stop)

    async def test_stars_are_private_and_authorized(self):
        await chat.star_conversation("ab", chat.ConversationStarRequest(starred=True), {"sub": "a"})
        self.assertTrue(chat._serialize_conversation(store.conversations["ab"], "a")["starred"])
        self.assertFalse(chat._serialize_conversation(store.conversations["ab"], "b")["starred"])
        with self.assertRaises(HTTPException) as error:
            await chat.star_conversation("ab", chat.ConversationStarRequest(starred=True), {"sub": "c"})
        self.assertEqual(error.exception.status_code, 403)
        result = await chat.list_my_conversations(page=1, limit=50, q="", scope="starred", user={"sub": "a"})
        self.assertEqual([c["id"] for c in result["conversations"]], ["ab"])
        await chat.star_conversation("ab", chat.ConversationStarRequest(starred=False), {"sub": "a"})
        result = await chat.list_my_conversations(page=1, limit=50, q="", scope="starred", user={"sub": "a"})
        self.assertEqual(result["conversations"], [])

    async def test_search_and_filters(self):
        async def listing(q, scope):
            return await chat.list_my_conversations(page=1, limit=50, q=q, scope=scope, user={"sub": "a"})
        self.assertEqual([c["id"] for c in (await listing("bob", "all"))["conversations"]], ["ab"])
        self.assertEqual([c["id"] for c in (await listing("", "unread"))["conversations"]], ["ab"])
        self.assertEqual([c["id"] for c in (await listing("chef", "jobs"))["conversations"]], ["ab"])
        self.assertEqual((await listing("Carol", "jobs"))["conversations"], [])
