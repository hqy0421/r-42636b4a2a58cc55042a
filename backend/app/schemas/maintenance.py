"""Schemas for planned maintenance windows."""

from __future__ import annotations

from datetime import datetime, timezone

from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator

from app.schemas.common import utc_iso

# A window should be a deliberate plan, not an accidental permanent state:
# generous enough for a migration weekend, short enough to catch a typo that
# would silence a monitor for years.
MIN_WINDOW_SECONDS = 60
MAX_WINDOW_SECONDS = 30 * 24 * 3600
MAX_REASON_LENGTH = 255


class MaintenanceWindowCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=MAX_REASON_LENGTH)
    starts_at: datetime
    ends_at: datetime

    @field_validator("starts_at", "ends_at")
    @classmethod
    def _utc(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("timestamps must include a timezone")
        return value.astimezone(timezone.utc)

    def validated_range(self) -> tuple[datetime, datetime]:
        starts = self.starts_at.astimezone(timezone.utc)
        ends = self.ends_at.astimezone(timezone.utc)
        duration = (ends - starts).total_seconds()
        if duration < MIN_WINDOW_SECONDS:
            raise ValueError(f"a maintenance window must last at least {MIN_WINDOW_SECONDS}s")
        if duration > MAX_WINDOW_SECONDS:
            raise ValueError("a maintenance window cannot last longer than 30 days")
        return starts, ends


class MaintenanceWindowUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str | None = Field(default=None, min_length=1, max_length=MAX_REASON_LENGTH)
    starts_at: datetime | None = None
    ends_at: datetime | None = None

    @field_validator("starts_at", "ends_at")
    @classmethod
    def _utc(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("timestamps must include a timezone")
        return value.astimezone(timezone.utc)


class MaintenanceWindowOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    monitor_id: int
    reason: str
    starts_at: datetime
    ends_at: datetime
    created_at: datetime

    # Filled in by the route from the current time.
    active: bool = False

    @field_serializer("starts_at", "ends_at", "created_at")
    def _as_utc(self, value: datetime | None) -> str | None:
        return utc_iso(value)
