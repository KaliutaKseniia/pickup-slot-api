"""Exercise the booking flow using a disposable database or a running server."""

import argparse
import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import httpx

from pickup.api import create_app


async def scenario(client: httpx.AsyncClient) -> None:
    slot = "demo-" + uuid4().hex[:10]
    start = datetime.now(UTC) + timedelta(hours=1)
    response = await client.post("/slots", json={
        "id": slot, "starts_at": start.isoformat(), "ends_at": (start + timedelta(hours=1)).isoformat(),
        "capacity": 2,
    })
    response.raise_for_status()
    endpoint = "/slots/" + slot + "/holds"
    key = {"Idempotency-Key": slot + "-first"}
    first = await client.post(endpoint, json={"quantity": 2}, headers=key)
    first.raise_for_status()
    print(f"Hold two places          {first.status_code}  {first.json()['state']}")
    replay = await client.post(endpoint, json={"quantity": 2}, headers=key)
    replay.raise_for_status()
    print(f"Retry the same request   {replay.status_code}  same hold ID = {replay.json()['id'] == first.json()['id']}")
    extra = await client.post(endpoint, json={"quantity": 1}, headers={"Idempotency-Key": slot + "-second"})
    if extra.status_code != 409:
        raise RuntimeError(f"Expected a full slot, got HTTP {extra.status_code}")
    print(f"Ask for one more         {extra.status_code}  {extra.json()['detail']}")
    confirmed = await client.post(first.headers["Location"] + "/confirm")
    confirmed.raise_for_status()
    print(f"Confirm original hold    {confirmed.status_code}  {confirmed.json()['state']}")
    response = await client.get("/slots/" + slot)
    response.raise_for_status()
    result = response.json()
    print(f"Final availability            held={result['held']} confirmed={result['confirmed']} available={result['available']}")


async def run(base_url: str | None) -> None:
    if base_url:
        async with httpx.AsyncClient(base_url=base_url) as client:
            await scenario(client)
    else:
        with TemporaryDirectory() as directory:
            demo_app = create_app(Path(directory) / "demo.sqlite3")
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=demo_app), base_url="http://local") as client:
                await scenario(client)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", help="Base URL of a running Pickup Slot API")
    asyncio.run(run(parser.parse_args().url))
