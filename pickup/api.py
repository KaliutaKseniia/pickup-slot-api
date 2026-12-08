import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Literal, Self

from fastapi import FastAPI, Header, Request, Response
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from .store import BookingError, Store


class SlotCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9-]*$")
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    capacity: int = Field(gt=0, le=1000, strict=True)

    @model_validator(mode="after")
    def check_window(self) -> Self:
        if self.ends_at <= self.starts_at:
            raise ValueError("ends_at must be after starts_at")
        return self


class SlotView(BaseModel):
    id: str
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    capacity: int
    held: int
    confirmed: int
    available: int
    booking_open: bool


class HoldCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    quantity: int = Field(gt=0, le=1000, strict=True)


class HoldView(BaseModel):
    id: str
    slot_id: str
    quantity: int
    state: Literal["held", "confirmed", "cancelled", "expired"]
    expires_at: AwareDatetime


def create_app(
    path: Path | None = None, *, clock: Callable[[], float] = time.time, hold_seconds: int = 300,
) -> FastAPI:
    store = Store(path if path is not None else Path(os.environ.get("PICKUP_DB", "pickup.sqlite3")), clock, hold_seconds)
    app = FastAPI(title="Pickup Slot API", version="1.0.0", description="Reserve capacity in a pickup window and confirm it before the hold expires.")

    @app.exception_handler(BookingError)
    async def booking_error(_request: Request, error: BookingError) -> JSONResponse:
        headers = {"Retry-After": "1"} if error.status == 503 else {}
        return JSONResponse({"detail": str(error)}, status_code=error.status, headers=headers)

    @app.post("/slots", status_code=201, response_model=SlotView)
    def create_slot(body: SlotCreate):
        return store.add_slot(body.id, body.starts_at.timestamp(), body.ends_at.timestamp(), body.capacity)

    @app.get("/slots/{slot_id}", response_model=SlotView)
    def get_slot(slot_id: str):
        return store.read_slot(slot_id)

    @app.post("/slots/{slot_id}/holds", response_model=HoldView, status_code=201, responses={
        200: {"model": HoldView, "description": "Existing hold for the same idempotency key"},
        409: {"description": "Capacity, booking window or idempotency-key conflict"},
    })
    def create_hold(
        slot_id: str, body: HoldCreate, response: Response,
        key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9._:-]+$")],
    ):
        hold, created = store.reserve(slot_id, body.quantity, key)
        response.status_code = 201 if created else 200
        response.headers["Location"] = "/holds/" + hold["id"]
        return hold

    @app.get("/holds/{hold_id}", response_model=HoldView)
    def get_hold(hold_id: str):
        return store.read_hold(hold_id)

    @app.post("/holds/{hold_id}/confirm", response_model=HoldView, responses={410: {"description": "Hold expired"}})
    def confirm_hold(hold_id: str):
        return store.transition(hold_id, "confirmed")

    @app.delete("/holds/{hold_id}", response_model=HoldView, responses={410: {"description": "Hold expired"}})
    def cancel_hold(hold_id: str):
        return store.transition(hold_id, "cancelled")

    return app
