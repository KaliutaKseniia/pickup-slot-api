# Pickup Slot API

Two customers try to reserve the last pickup place. One wins, the other gets a capacity conflict, and a network retry by the winner returns the original hold. This FastAPI service implements that flow with SQLite, expiring holds and idempotency keys.

## Run the demo

Use Python 3.12 or later. From the repository directory, create a virtual environment, activate it and install the dependencies.

```sh
python -m venv .venv
# macOS or Linux
source .venv/bin/activate
# Windows PowerShell
# .\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python demo.py
```

The demo calls the API with a temporary database. It reserves both places, retries the request, attempts to overbook and confirms the original hold.

```text
Hold two places          201  held
Retry the same request   200  same hold ID = True
Ask for one more         409  Insufficient capacity
Confirm original hold    200  confirmed
Final availability            held=0 confirmed=2 available=0
```

## Explore the HTTP API

```sh
python -m uvicorn pickup.api:create_app --factory
```

Open [the local interactive API docs](http://127.0.0.1:8000/docs). From a second terminal, run the same demo over HTTP with `python demo.py --url http://127.0.0.1:8000`. Each run creates a new example slot. The service stores bookings in `pickup.sqlite3`. Set `PICKUP_DB` to choose a different database path.

| Request | Behavior |
| --- | --- |
| `POST /slots` | Create a future pickup window with an ID, timezone-aware start and end times, and a capacity. |
| `GET /slots/{id}` | Read the current held, confirmed and available quantities. |
| `POST /slots/{id}/holds` | Supply a quantity and an `Idempotency-Key` header. A new hold returns 201 and a `Location` header. |
| `GET /holds/{id}` | Inspect the hold and its expiration time. |
| `POST /holds/{id}/confirm` | Confirm a live hold. Repeating a successful confirmation returns the same state. |
| `DELETE /holds/{id}` | Cancel a live hold and release capacity. Repeating a successful cancellation returns the same state. |

## Booking rules

- A hold lives for five minutes or until pickup starts, whichever comes first. At the exact expiry instant its places become available for new holds while the booking window is open.
- A successful hold binds its idempotency key to the slot and quantity. A matching retry returns the hold's current state with HTTP 200. Reusing that key for another slot or quantity returns 409. A failed capacity request leaves the key available for a later retry.
- Confirmation and cancellation are terminal. Changing one into the other returns 409. Trying either operation on an expired hold returns 410.
- The API is a local, single-database demonstration. Clients share one booking inventory and the endpoints accept requests without authentication.

## Why concurrent requests stay consistent

Each write opens its own SQLite connection and acquires a write transaction with `BEGIN IMMEDIATE` before it reads the clock, checks capacity or looks up the idempotency key. The winning request commits its claim before the next writer calculates availability. SQLite also enforces a unique constraint on the request key. Readers derive expiry from the stored timestamp, so capacity recovers even while the service is stopped.

```sh
python -m unittest discover -s tests -v
```

The tests use a controlled clock for exact expiry boundaries. They also run requests through two app instances sharing one database. Twelve simultaneous requests for three places produce three holds and nine conflicts. Other cases cover a restart, concurrent retries and a race between confirmation and cancellation.

Independent portfolio project built with AI assistance. All demo bookings are synthetic.
