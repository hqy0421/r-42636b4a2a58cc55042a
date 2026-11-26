"""Custom column types.

SQLite has no native datetime type, so SQLAlchemy stores values as strings —
and the two code paths it uses do not agree on the format:

* values written by the ORM are stored as ``2026-11-27 10:00:00.000000``
  (a space separator, no zone);
* a timezone-aware value bound straight into a query parameter is rendered as
  ``2026-11-27T10:00:00.000000+00:00`` (a ``T`` separator, with zone).

Range comparisons are then lexicographic on *different* string shapes, and the
separator alone (space ``0x20`` sorts before ``T`` ``0x54``) can flip the
result — a maintenance-window overlap test that must say "no overlap" says
"overlap". ``UTCDateTime`` fixes this by storing every value, writes and query
binds alike, as one canonical naive-UTC string with a space separator. On
databases with a real datetime type (PostgreSQL, …) it degrades to the stock
``DateTime(timezone=True)``, so nothing changes there.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import DateTime
from sqlalchemy.types import TypeDecorator


class UTCDateTime(TypeDecorator):
    """Timezone-aware UTC datetimes, stored canonically on every backend."""

    impl = DateTime
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if dialect.name == "sqlite":
            # Canonical text storage: naive UTC, space separator, fixed shape.
            return dialect.type_descriptor(DateTime(timezone=False))
        return dialect.type_descriptor(DateTime(timezone=True))

    def process_bind_param(self, value: datetime | None, dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        value = value.astimezone(timezone.utc)
        if dialect.name == "sqlite":
            # Drop the zone and keep the space-separated shape SQLAlchemy uses
            # for ORM writes, so stored rows and bound params compare equal.
            return value.replace(tzinfo=None)
        return value

    def process_result_value(self, value: datetime | None, dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
