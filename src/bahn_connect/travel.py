"""Per-user travel data: trip references, saved trips, saved places and preferences."""

from __future__ import annotations

import json
import secrets
import time
from typing import Any

from pydantic import BaseModel, Field

from .db import Database
from .places import Place

REF_TTL = 48 * 3600
MAX_TRIPS = 50
MAX_PLACES = 30
_REF_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"


class TravelError(ValueError):
    """Invalid request on saved data (message is safe to show)."""


class Preferences(BaseModel):
    """Defaults for trip planning; unset values mean "no preference"."""

    deutschlandticket_only: bool | None = Field(None, description="Only trains covered by the Deutschlandticket")
    min_transfer_minutes: int | None = Field(None, ge=0, le=60, description="Minimum time for each change")
    max_changes: int | None = Field(None, ge=0, le=10)
    step_free: bool | None = Field(None, description="Step-free walking routes")

    def override(self, **explicit: Any) -> Preferences:
        """These preferences with every given value replaced; None keeps the saved one."""
        return self.model_copy(update={k: v for k, v in explicit.items() if v is not None})

    def for_rescue(self) -> Preferences:
        """Only what the traveller depends on: ticket and step-free routes, not comfort."""
        return self.model_copy(update={"max_changes": None, "min_transfer_minutes": None})


class Trip(BaseModel):
    """A planned trip: MOTIS itinerary ID, where it starts and ends, and the result as first planned."""

    itinerary_id: str
    origin: str
    destination: dict[str, Any]
    departs_at: int
    arrives_at: int
    planned: dict[str, Any]
    name: str | None = None


def _key(name: str) -> str:
    key = " ".join(name.split()).casefold()
    if not 1 <= len(key) <= 60:
        raise TravelError("Names must have 1 to 60 characters.")
    return key


class TravelStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    # -- trip references ---------------------------------------------------

    def remember(self, user_id: int, trip: Trip) -> str:
        """Store a planned trip and return the short reference that Claude passes back."""
        ref = "".join(secrets.choice(_REF_ALPHABET) for _ in range(8))
        self.db.execute(
            "INSERT INTO trip_refs (ref, user_id, trip, created_at) VALUES (?, ?, ?, ?)",
            (ref, user_id, trip.model_dump_json(), int(time.time())),
        )
        return ref

    def by_ref(self, user_id: int, ref: str) -> Trip | None:
        row = self.db.one(
            "SELECT trip FROM trip_refs WHERE ref = ? AND user_id = ? AND created_at > ?",
            (ref.strip().lower(), user_id, int(time.time()) - REF_TTL),
        )
        return Trip.model_validate_json(row["trip"]) if row else None

    # -- saved trips -------------------------------------------------------

    def save_trip(self, user_id: int, name: str, trip: Trip) -> None:
        trip = trip.model_copy(update={"name": " ".join(name.split())})
        self._insert_limited(
            "saved_trips", MAX_TRIPS, user_id, _key(name),
            {"trip": trip.model_dump_json(), "departs_at": trip.departs_at, "arrives_at": trip.arrives_at},
        )

    def trips(self, user_id: int) -> list[Trip]:
        rows = self.db.all("SELECT trip FROM saved_trips WHERE user_id = ? ORDER BY departs_at", (user_id,))
        return [Trip.model_validate_json(r["trip"]) for r in rows]

    def trip(self, user_id: int, name: str) -> Trip | None:
        row = self.db.one("SELECT trip FROM saved_trips WHERE user_id = ? AND name_key = ?", (user_id, _key(name)))
        return Trip.model_validate_json(row["trip"]) if row else None

    # -- saved places ------------------------------------------------------

    def save_place(self, user_id: int, name: str, place: Place) -> None:
        self._insert_limited(
            "saved_places", MAX_PLACES, user_id, _key(name),
            {"name": " ".join(name.split()), "place": json.dumps(place.to_dict())},
        )

    def places(self, user_id: int) -> dict[str, dict[str, Any]]:
        rows = self.db.all("SELECT name, place FROM saved_places WHERE user_id = ? ORDER BY name_key", (user_id,))
        return {r["name"]: json.loads(r["place"]) for r in rows}

    def place(self, user_id: int, name: str) -> dict[str, Any] | None:
        key = " ".join(name.split()).casefold()
        row = self.db.one("SELECT place FROM saved_places WHERE user_id = ? AND name_key = ?", (user_id, key))
        return json.loads(row["place"]) if row else None

    # -- preferences -------------------------------------------------------

    def preferences(self, user_id: int) -> Preferences:
        row = self.db.one("SELECT data FROM preferences WHERE user_id = ?", (user_id,))
        return Preferences.model_validate_json(row["data"]) if row else Preferences()

    def update_preferences(self, user_id: int, changes: Preferences) -> Preferences:
        """Set the given values and keep the others."""
        merged = self.preferences(user_id).override(**changes.model_dump())
        self._write_preferences(user_id, merged)
        return merged

    # -- deleting ----------------------------------------------------------

    def delete_trip(self, user_id: int, name: str) -> bool:
        return self._delete("saved_trips", user_id, name)

    def delete_place(self, user_id: int, name: str) -> bool:
        return self._delete("saved_places", user_id, name)

    def delete_preferences(self, user_id: int) -> bool:
        return self.db.execute("DELETE FROM preferences WHERE user_id = ?", (user_id,)).rowcount > 0

    def delete_preference(self, user_id: int, name: str) -> bool:
        saved = self.preferences(user_id)
        if name not in saved.model_dump(exclude_none=True):
            return False
        self._write_preferences(user_id, saved.model_copy(update={name: None}))
        return True

    def prune(self, retention_days: int) -> None:
        now = int(time.time())
        self.db.execute("DELETE FROM trip_refs WHERE created_at <= ?", (now - REF_TTL,))
        self.db.execute("DELETE FROM saved_trips WHERE arrives_at < ?", (now - retention_days * 86400,))
        self.db.execute("DELETE FROM routing_usage WHERE day < date('now', '-35 days')")

    # -- helpers -----------------------------------------------------------

    def _write_preferences(self, user_id: int, preferences: Preferences) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO preferences (user_id, data) VALUES (?, ?)", (user_id, preferences.model_dump_json())
        )

    def _insert_limited(self, table: str, limit: int, user_id: int, key: str, values: dict[str, Any]) -> None:
        columns = ", ".join(values)
        marks = ", ".join("?" * len(values))
        with self.db.transaction() as conn:
            conn.execute(
                f"INSERT OR REPLACE INTO {table} (user_id, name_key, {columns}) VALUES (?, ?, {marks})",
                (user_id, key, *values.values()),
            )
            count = conn.execute(f"SELECT COUNT(*) FROM {table} WHERE user_id = ?", (user_id,)).fetchone()[0]
            if count > limit:
                raise TravelError(f"At most {limit} entries can be saved. Delete one first.")

    def _delete(self, table: str, user_id: int, name: str) -> bool:
        return self.db.execute(
            f"DELETE FROM {table} WHERE user_id = ? AND name_key = ?", (user_id, _key(name))
        ).rowcount > 0
