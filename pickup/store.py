"""SQLite transactions for capacity checks, idempotent holds and state transitions."""

import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4


SCHEMA = """
CREATE TABLE IF NOT EXISTS slots (
    id TEXT PRIMARY KEY,
    starts_at REAL NOT NULL,
    ends_at REAL NOT NULL CHECK (ends_at > starts_at),
    capacity INTEGER NOT NULL CHECK (capacity > 0)
);
CREATE TABLE IF NOT EXISTS holds (
    id TEXT PRIMARY KEY,
    request_key TEXT UNIQUE NOT NULL,
    slot_id TEXT NOT NULL REFERENCES slots(id),
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    expires_at REAL NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('held', 'confirmed', 'cancelled'))
);
CREATE INDEX IF NOT EXISTS holds_by_slot ON holds(slot_id, state, expires_at);
"""


class BookingError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def utc_time(timestamp: float) -> datetime:
    return datetime.fromtimestamp(timestamp, UTC)


def hold_view(row: sqlite3.Row, now: float) -> dict:
    state = row["state"]
    if state == "held" and row["expires_at"] <= now:
        state = "expired"
    return {
        "id": row["id"], "slot_id": row["slot_id"], "quantity": row["quantity"],
        "state": state, "expires_at": utc_time(row["expires_at"]),
    }


def get_hold(db: sqlite3.Connection, hold_id: str) -> sqlite3.Row:
    row = db.execute("SELECT * FROM holds WHERE id = ?", (hold_id,)).fetchone()
    if row is None:
        raise BookingError(404, "Hold not found")
    return row


def slot_view(db: sqlite3.Connection, slot_id: str, now: float) -> dict:
    row = db.execute("""
        SELECT s.*,
               SUM(CASE WHEN h.state = 'held' AND h.expires_at > ? THEN h.quantity ELSE 0 END) AS held,
               SUM(CASE WHEN h.state = 'confirmed' THEN h.quantity ELSE 0 END) AS confirmed
          FROM slots AS s
          LEFT JOIN holds AS h ON h.slot_id = s.id
         WHERE s.id = ?
         GROUP BY s.id
    """, (now, slot_id)).fetchone()
    if row is None:
        raise BookingError(404, "Slot not found")
    booking_open = now < row["starts_at"]
    remaining = row["capacity"] - row["held"] - row["confirmed"]
    return {
        "id": slot_id, "starts_at": utc_time(row["starts_at"]), "ends_at": utc_time(row["ends_at"]),
        "capacity": row["capacity"], "held": row["held"], "confirmed": row["confirmed"],
        "available": remaining if booking_open else 0, "booking_open": booking_open,
    }


class Store:
    def __init__(self, path: Path, clock: Callable[[], float] = time.time, hold_seconds: int = 300):
        if hold_seconds <= 0:
            raise ValueError("hold_seconds must be positive")
        self.path = path
        self.clock = clock
        self.hold_seconds = hold_seconds
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(SCHEMA)

    @contextmanager
    def transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, isolation_level=None, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            try:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db
                db.commit()
            except sqlite3.OperationalError as error:
                code = getattr(error, "sqlite_errorcode", 0) & 0xFF
                if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise BookingError(503, "Database busy; retry the request") from error
                raise
            finally:
                if db.in_transaction:
                    db.rollback()

    def add_slot(self, slot_id: str, start: float, end: float, capacity: int) -> dict:
        with self.transaction(write=True) as db:
            now = self.clock()
            if start <= now:
                raise BookingError(422, "Pickup must start in the future")
            inserted = db.execute("""
                INSERT INTO slots (id, starts_at, ends_at, capacity) VALUES (?, ?, ?, ?)
                ON CONFLICT(id) DO NOTHING
            """, (slot_id, start, end, capacity))
            if not inserted.rowcount:
                raise BookingError(409, "Slot ID already exists")
            return slot_view(db, slot_id, now)

    def read_slot(self, slot_id: str) -> dict:
        with self.transaction() as db:
            return slot_view(db, slot_id, self.clock())

    def reserve(self, slot_id: str, quantity: int, key: str) -> tuple[dict, bool]:
        with self.transaction(write=True) as db:
            now = self.clock()
            previous = db.execute("SELECT * FROM holds WHERE request_key = ?", (key,)).fetchone()
            if previous is not None:
                if (previous["slot_id"], previous["quantity"]) != (slot_id, quantity):
                    raise BookingError(409, "Idempotency key already used for a different request")
                return hold_view(previous, now), False
            slot = slot_view(db, slot_id, now)
            if not slot["booking_open"]:
                raise BookingError(409, "Booking closed at the start of this slot")
            if quantity > slot["available"]:
                raise BookingError(409, "Insufficient capacity")
            hold_id = uuid4().hex
            expires = min(now + self.hold_seconds, slot["starts_at"].timestamp())
            db.execute("""
                INSERT INTO holds (id, request_key, slot_id, quantity, expires_at, state)
                VALUES (?, ?, ?, ?, ?, 'held')
            """, (hold_id, key, slot_id, quantity, expires))
            return hold_view(get_hold(db, hold_id), now), True

    def read_hold(self, hold_id: str) -> dict:
        with self.transaction() as db:
            return hold_view(get_hold(db, hold_id), self.clock())

    def transition(self, hold_id: str, target: str) -> dict:
        if target not in {"confirmed", "cancelled"}:
            raise ValueError("Unknown hold transition")
        with self.transaction(write=True) as db:
            now = self.clock()
            current = hold_view(get_hold(db, hold_id), now)
            if current["state"] == target:
                return current
            if current["state"] == "expired":
                raise BookingError(410, "Hold expired")
            if current["state"] != "held":
                raise BookingError(409, "Hold is already " + current["state"])
            db.execute("UPDATE holds SET state = ? WHERE id = ?", (target, hold_id))
            return {**current, "state": target}
