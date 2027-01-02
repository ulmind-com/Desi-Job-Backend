import unittest
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from app.services.seed_service import store
from app.routers import network


class NetworkTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.users = {i: {"id": i, "name": i.upper(), "network_discovery_enabled": True} for i in ("a", "b", "c")}
        self.notifications = {}
        self.patches = [
            patch.object(store, "users", self.users),
            patch.object(store, "notifications", self.notifications),
            patch.object(store, "save_to_mongo", new_callable=AsyncMock),
            patch.object(store, "save_state"),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    async def test_follow_connect_accept_and_remove(self):
        a, b = {"sub": "a"}, {"sub": "b"}
        await network.follow("b", network.FollowInput(following=True), a)
        await network.follow("b", network.FollowInput(following=True), a)
        self.assertEqual((await network.my_network(payload=b))["counts"]["followers"], 1)
        await network.request_connection("b", a)
        self.assertEqual((await network.my_network(payload=b))["counts"]["incoming"], 1)
        with self.assertRaises(HTTPException):
            await network.respond("a", network.ResponseInput(action="accept"), {"sub": "c"})
        await network.respond("a", network.ResponseInput(action="accept"), b)
        for user in (a, b):
            counts = (await network.my_network(payload=user))["counts"]
            self.assertEqual(counts["connections"], 1)
            self.assertEqual(counts["followers"], 1)
            self.assertEqual(counts["following"], 1)
        await network.follow("a", network.FollowInput(following=False), b)
        self.assertEqual((await network.my_network(payload=a))["counts"]["followers"], 0)
        await network.remove_connection("a", b)
        self.assertEqual((await network.my_network(payload=a))["counts"]["connections"], 0)
        self.assertEqual((await network.my_network(payload=b))["counts"]["connections"], 0)

    async def test_decline_withdraw_self_and_inactive(self):
        a, b = {"sub": "a"}, {"sub": "b"}
        with self.assertRaises(HTTPException):
            await network.request_connection("a", a)
        await network.request_connection("b", a)
        with self.assertRaises(HTTPException):
            await network.request_connection("a", b)
        await network.respond("a", network.ResponseInput(action="decline"), b)
        await network.request_connection("b", a)
        await network.withdraw("b", a)
        self.users["c"]["is_active"] = False
        with self.assertRaises(HTTPException):
            await network.follow("c", network.FollowInput(following=True), a)
        self.assertEqual(len((await network.discover(q="", offset=0, payload=a))["members"]), 1)

    async def test_failed_write_rolls_back(self):
        with patch.object(store, "save_to_mongo", new_callable=AsyncMock, side_effect=RuntimeError):
            with self.assertRaises(HTTPException) as err:
                await network.follow("b", network.FollowInput(following=True), {"sub": "a"})
        self.assertEqual(err.exception.status_code, 503)
        self.assertNotIn("network_following", self.users["a"])
        self.assertFalse(self.notifications)

    async def test_suggestions_mutuals_and_dismissal(self):
        self.users["a"]["location"] = "Chicago, IL"
        self.users["b"]["location"] = "Chicago, IL"
        self.users["c"]["location"] = "Boston, MA"
        await network.request_connection("b", {"sub": "a"})
        await network.respond("a", network.ResponseInput(action="accept"), {"sub": "b"})
        await network.request_connection("c", {"sub": "b"})
        await network.respond("b", network.ResponseInput(action="accept"), {"sub": "c"})
        result = await network.suggestions(kind="recommended", offset=0, limit=8, payload={"sub": "a"})
        self.assertEqual(result["members"][0]["member"]["id"], "c")
        self.assertEqual(result["members"][0]["suggestion"]["mutual_count"], 1)
        await network.dismiss_suggestion("c", network.DismissInput(dismissed=True), {"sub": "a"})
        result = await network.suggestions(kind="recommended", offset=0, limit=8, payload={"sub": "a"})
        self.assertFalse(result["members"])
        await network.dismiss_suggestion("c", network.DismissInput(dismissed=False), {"sub": "a"})
        result = await network.suggestions(kind="recommended", offset=0, limit=8, payload={"sub": "a"})
        self.assertEqual(len(result["members"]), 1)

    async def test_dismiss_rollback(self):
        with patch.object(store, "save_to_mongo", new_callable=AsyncMock, side_effect=RuntimeError):
            with self.assertRaises(HTTPException):
                await network.dismiss_suggestion("b", network.DismissInput(dismissed=True), {"sub": "a"})
        self.assertNotIn("network_dismissed", self.users["a"])

    async def test_discovery_defaults_to_visible_and_respects_opt_out(self):
        self.users["b"].pop("network_discovery_enabled")
        self.users["c"]["role"] = "admin"
        result = await network.discover(q="", offset=0, payload={"sub": "a"})
        self.assertEqual([r["member"]["id"] for r in result["members"]], ["b"])
        result = await network.suggestions(kind="recommended", offset=0, limit=8, payload={"sub": "a"})
        self.assertEqual([r["member"]["id"] for r in result["members"]], ["b"])
        self.assertTrue((await network.my_network(payload={"sub": "b"}))["discovery_enabled"])
        await network.update_discovery(network.DiscoveryInput(enabled=False), {"sub": "b"})
        result = await network.discover(q="", offset=0, payload={"sub": "a"})
        self.assertFalse(result["members"])
        result = await network.suggestions(kind="recommended", offset=0, limit=8, payload={"sub": "a"})
        self.assertFalse(result["members"])


    async def test_dashboard_suggestions_use_network_members_and_exclusions(self):
        from app.routers.users import _network_profile_suggestions

        self.users["c"]["role"] = "admin"
        first, second = _network_profile_suggestions("a")
        self.assertEqual([p["id"] for p in first + second], ["b"])
        await network.request_connection("b", {"sub": "a"})
        first, second = _network_profile_suggestions("a")
        self.assertEqual(first + second, [])
        await network.respond("a", network.ResponseInput(action="accept"), {"sub": "b"})
        self.assertEqual((await network.my_network(payload={"sub": "a"}))["groups"]["connections"][0]["member"]["id"], "b")
