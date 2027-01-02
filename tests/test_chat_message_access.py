import unittest
import asyncio
from unittest.mock import patch

from fastapi import HTTPException
from app.services.seed_service import store
from app.services.chat_message_access import (
    message_access, require_conversation_member, record_message_checkout, credit_message_checkout,
)


class ChatMessageAccessTests(unittest.TestCase):
    def setUp(self):
        self.conv = {"id": "c1", "participants": ["a", "b"]}
        self.patches = [
            patch.object(store, "users", {"a": {"role": "job_seeker"}, "b": {"role": "employer"}, "admin": {"role": "admin"}}),
            patch.object(store, "conversations", {"c1": self.conv}),
            patch.object(store, "chat_messages", {"c1": []}),
            patch.object(store, "save_state"),
            patch("app.services.quota_service.get_monetization_config", return_value={
                "chat_free_message_limit": 4, "chat_paid_unlock_enabled": True, "chat_unlock_price_usd": 10,
            }),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def test_limit_counts_only_sender(self):
        store.chat_messages["c1"] = [{"sender_id": "a"}] * 3 + [{"sender_id": "b"}] * 6
        self.assertEqual(message_access(self.conv, "a")["remaining"], 1)
        self.assertFalse(message_access(self.conv, "a")["is_locked"])
        store.chat_messages["c1"].append({"sender_id": "a"})
        self.assertTrue(message_access(self.conv, "a")["is_locked"])
        self.assertEqual(message_access(self.conv, "a")["remaining"], 0)

    def test_unlock_is_verified_and_scoped_to_payer(self):
        store.chat_messages["c1"] = [{"sender_id": "a"}] * 4 + [{"sender_id": "b"}] * 4
        record_message_checkout("c1", "a", "cs_test", 1000)
        with self.assertRaises(HTTPException):
            credit_message_checkout("c1", "b", "cs_test", 1000)
        with self.assertRaises(HTTPException):
            credit_message_checkout("c1", "a", "cs_test", 999)
        self.assertTrue(credit_message_checkout("c1", "a", "cs_test", 1000))
        self.assertFalse(credit_message_checkout("c1", "a", "cs_test", 1000))
        self.assertFalse(message_access(self.conv, "a")["is_locked"])
        self.assertTrue(message_access(self.conv, "b")["is_locked"])

    def test_nonmember_cannot_unlock(self):
        with self.assertRaises(HTTPException):
            require_conversation_member("c1", "admin")
        with self.assertRaises(HTTPException):
            record_message_checkout("c1", "admin", "cs_test", 1000)

    def test_fifth_message_rejected_by_endpoint(self):
        from app.routers.chat import SendMessageRequest, send_chat_message
        store.chat_messages["c1"] = [{"sender_id": "a"}] * 4
        with self.assertRaises(HTTPException) as error:
            asyncio.run(send_chat_message("c1", SendMessageRequest(text="Hello"), {"sub": "a"}))
        self.assertEqual(error.exception.status_code, 402)
        self.assertEqual(error.exception.detail["code"], "CHAT_MESSAGE_LIMIT")
        self.assertEqual(len(store.chat_messages["c1"]), 4)


if __name__ == "__main__":
    unittest.main()
