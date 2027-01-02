import unittest
from unittest.mock import patch

from fastapi import HTTPException, Response
from app.routers.jobs import get_saved_jobs, save_job, remove_saved_job
from app.services.seed_service import store


class SavedJobsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.users = patch.object(store, "users", {"a": {}, "b": {}})
        self.jobs = patch.object(store, "jobs", {"j1": {}, "j2": {}})
        self.persist = patch.object(store, "save_state")
        self.users.start()
        self.jobs.start()
        self.save_state = self.persist.start()

    async def asyncTearDown(self):
        self.persist.stop()
        self.jobs.stop()
        self.users.stop()

    async def test_account_isolation_and_idempotency(self):
        await save_job("j1", {"sub": "a"})
        await save_job("j1", {"sub": "a"})
        await save_job("j2", {"sub": "b"})
        self.assertEqual((await get_saved_jobs(Response(), {"sub": "a"}))["job_ids"], ["j1"])
        self.assertEqual((await get_saved_jobs(Response(), {"sub": "b"}))["job_ids"], ["j2"])
        await remove_saved_job("j1", {"sub": "a"})
        await remove_saved_job("j1", {"sub": "a"})
        self.assertEqual((await get_saved_jobs(Response(), {"sub": "a"}))["job_ids"], [])
        self.assertEqual((await get_saved_jobs(Response(), {"sub": "b"}))["job_ids"], ["j2"])
        self.assertEqual(self.save_state.call_count, 3)

    async def test_unknown_job_and_account(self):
        with self.assertRaises(HTTPException) as err:
            await save_job("missing", {"sub": "a"})
        self.assertEqual(err.exception.status_code, 404)
        with self.assertRaises(HTTPException):
            await get_saved_jobs(Response(), {"sub": "missing"})

    def test_saved_route_not_public_cached(self):
        from app.core.cache_gateway import match_cache_policy
        self.assertIsNone(match_cache_policy("GET", "/api/v1/jobs/saved"))
