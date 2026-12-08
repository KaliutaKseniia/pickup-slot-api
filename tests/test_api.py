import asyncio
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from pickup.api import create_app


class BookingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.database = Path(temp.name) / "pickup.sqlite3"
        self.now = datetime(2030, 3, 4, 10, tzinfo=UTC)
        self.client = self.make_client()
        self.addAsyncCleanup(self.client.aclose)

    def make_client(self):
        app = create_app(self.database, clock=lambda: self.now.timestamp(), hold_seconds=60)
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    def window(self, slot="am", capacity=2, starts_in=3600):
        start = self.now + timedelta(seconds=starts_in)
        return {"id": slot, "capacity": capacity, "starts_at": start.isoformat(),
                "ends_at": (start + timedelta(hours=1)).isoformat()}

    async def open_slot(self, **kwargs):
        response = await self.client.post("/slots", json=self.window(**kwargs))
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    async def reserve(self, key, quantity=1, slot="am", client=None):
        return await (client or self.client).post(
            f"/slots/{slot}/holds", json={"quantity": quantity}, headers={"Idempotency-Key": key},
        )

    async def availability(self):
        response = await self.client.get("/slots/am")
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        return data["held"], data["confirmed"], data["available"]

    async def test_replay_returns_the_same_hold_and_its_current_state(self):
        await self.open_slot()
        first = await self.reserve("cart-1", 2)
        self.assertEqual(first.status_code, 201)
        replay = await self.reserve("cart-1", 2)
        self.assertEqual((replay.status_code, replay.json()), (200, first.json()))
        location = first.headers["Location"]
        confirmed = await self.client.post(location + "/confirm")
        self.assertEqual(confirmed.json()["state"], "confirmed")
        self.assertEqual((await self.client.post(location + "/confirm")).json(), confirmed.json())
        self.assertEqual((await self.reserve("cart-1", 2)).json(), confirmed.json())
        self.now += timedelta(minutes=10)
        self.assertEqual(await self.availability(), (0, 2, 0))
        self.assertEqual((await self.client.delete(location)).status_code, 409)

    async def test_key_cannot_change_quantity_or_slot(self):
        await self.open_slot()
        await self.open_slot(slot="pm")
        await self.reserve("cart")
        for response in (await self.reserve("cart", 2), await self.reserve("cart", slot="pm")):
            self.assertEqual(response.status_code, 409)
            self.assertIn("different request", response.json()["detail"])
        self.assertEqual(await self.availability(), (1, 0, 1))

    async def test_cancelling_releases_capacity_and_a_failed_request_can_retry(self):
        await self.open_slot(capacity=1)
        first = await self.reserve("first")
        self.assertEqual((await self.reserve("waiting")).status_code, 409)
        location = first.headers["Location"]
        for _ in range(2):
            self.assertEqual((await self.client.delete(location)).json()["state"], "cancelled")
        self.assertEqual((await self.client.post(location + "/confirm")).status_code, 409)
        self.assertEqual((await self.reserve("first")).json()["state"], "cancelled")
        self.assertEqual((await self.reserve("waiting")).status_code, 201)
        self.assertEqual(await self.availability(), (1, 0, 0))

    async def test_expiry_at_the_boundary_releases_capacity_without_a_worker(self):
        await self.open_slot(capacity=1)
        first = await self.reserve("first")
        location = first.headers["Location"]
        self.now += timedelta(seconds=59)
        self.assertEqual(await self.availability(), (1, 0, 0))
        self.now += timedelta(seconds=1)
        self.assertEqual(await self.availability(), (0, 0, 1))
        self.assertEqual((await self.client.get(location)).json()["state"], "expired")
        self.assertEqual((await self.client.post(location + "/confirm")).status_code, 410)
        self.assertEqual((await self.client.delete(location)).status_code, 410)
        self.assertEqual((await self.reserve("first")).json()["state"], "expired")
        self.assertEqual((await self.reserve("next")).status_code, 201)

    async def test_holds_end_when_pickup_starts_and_the_window_closes(self):
        slot = await self.open_slot(starts_in=20)
        first = await self.reserve("before")
        self.assertEqual(first.json()["expires_at"], slot["starts_at"])
        self.now += timedelta(seconds=20)
        self.assertEqual((await self.reserve("after")).status_code, 409)
        self.assertEqual((await self.client.post(first.headers["Location"] + "/confirm")).status_code, 410)
        info = (await self.client.get("/slots/am")).json()
        self.assertFalse(info["booking_open"])
        self.assertEqual(info["available"], 0)

    async def test_validation_rejects_naive_or_reversed_windows_and_invalid_quantity(self):
        valid = self.window()
        for changed in ({"capacity": 0}, {"starts_at": "2030-03-04T11:00:00"},
                        {"ends_at": valid["starts_at"]}, {"id": "two words"},
                        {"starts_at": self.now.isoformat()}):
            response = await self.client.post("/slots", json=valid | changed)
            self.assertEqual(response.status_code, 422, response.text)
        await self.open_slot()
        self.assertEqual((await self.client.post("/slots", json=valid)).status_code, 409)
        for invalid in [0, -1, 1.5, True]:
            self.assertEqual((await self.reserve("bad", invalid)).status_code, 422)
        missing_key = await self.client.post("/slots/am/holds", json={"quantity": 1})
        self.assertEqual(missing_key.status_code, 422)
        self.assertEqual(await self.availability(), (0, 0, 2))

    async def test_missing_resources(self):
        self.assertEqual((await self.client.get("/slots/missing")).status_code, 404)
        self.assertEqual((await self.reserve("orphan")).status_code, 404)
        self.assertEqual((await self.client.post("/holds/missing/confirm")).status_code, 404)

    async def test_restart_preserves_claims_and_idempotency(self):
        await self.open_slot()
        original = await self.reserve("cart", 2)
        async with self.make_client() as restarted:
            replay = await self.reserve("cart", 2, client=restarted)
            self.assertEqual((replay.status_code, replay.json()["id"]), (200, original.json()["id"]))
            self.assertEqual((await restarted.get("/slots/am")).json()["available"], 0)

    async def test_two_app_instances_contend_for_three_places(self):
        await self.open_slot(capacity=3)
        async with self.make_client() as other:
            replies = await asyncio.gather(*(
                self.reserve(f"cart-{i}", client=other if i % 2 else self.client) for i in range(12)
            ))
        self.assertCountEqual([r.status_code for r in replies], [201] * 3 + [409] * 9)
        self.assertEqual(await self.availability(), (3, 0, 0))

    async def test_simultaneous_retries_create_one_hold(self):
        await self.open_slot()
        replies = await asyncio.gather(*(self.reserve("same", 2) for _ in range(8)))
        self.assertCountEqual([r.status_code for r in replies], [201] + [200] * 7)
        self.assertEqual(len({r.json()["id"] for r in replies}), 1)
        self.assertEqual(await self.availability(), (2, 0, 0))

    async def test_confirm_and_cancel_racing_produce_one_terminal_state(self):
        await self.open_slot(capacity=1)
        first = await self.reserve("race")
        location = first.headers["Location"]
        replies = await asyncio.gather(self.client.post(location + "/confirm"), self.client.delete(location))
        self.assertCountEqual([r.status_code for r in replies], [200, 409])
        winner = next(r.json()["state"] for r in replies if r.status_code == 200)
        self.assertEqual((await self.client.get(location)).json()["state"], winner)
        self.assertEqual(await self.availability(), (0, 1, 0) if winner == "confirmed" else (0, 0, 1))
