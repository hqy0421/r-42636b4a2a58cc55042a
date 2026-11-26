"""Planned maintenance: which checks the incident engine must ignore.

Windows are ordinary rows with explicit ``starts_at`` / ``ends_at`` bounds, so
maintenance is a question about time, not about a flag on the monitor that
something has to remember to clear. A monitor is "under maintenance" while any
of its windows contains the current moment; when the end passes, it simply is
not any more — no scheduled job required.

Checks that fall inside a window are still recorded by the checker. The
incident engine calls :func:`checks_inside_windows` /
:func:`is_under_maintenance` to decide whether to act on them, and uptime uses
:func:`window_intervals` to exclude the same samples from its denominator.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import MaintenanceWindow, Monitor


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


@dataclass(frozen=True, slots=True)
class Interval:
    """A half-open ``[starts_at, ends_at)`` UTC interval."""

    starts_at: datetime
    ends_at: datetime

    def contains(self, moment: datetime) -> bool:
        moment = _aware(moment)
        return self.starts_at <= moment < self.ends_at


def _intervals(rows: list[MaintenanceWindow]) -> list[Interval]:
    return [Interval(_aware(row.starts_at), _aware(row.ends_at)) for row in rows]


def list_windows(db: Session, monitor_id: int) -> list[MaintenanceWindow]:
    """All windows for a monitor, oldest first — history as well as active."""
    return list(
        db.execute(
            select(MaintenanceWindow)
            .where(MaintenanceWindow.monitor_id == monitor_id)
            .order_by(MaintenanceWindow.starts_at, MaintenanceWindow.id)
        ).scalars().all()
    )


def active_windows(
    db: Session, monitor_ids: list[int] | None = None, *, at: datetime | None = None
) -> list[MaintenanceWindow]:
    """Windows containing ``at`` (defaults to now), optionally for given monitors."""
    moment = _aware(at or datetime.now(timezone.utc))
    statement = select(MaintenanceWindow).where(
        MaintenanceWindow.starts_at <= moment, MaintenanceWindow.ends_at > moment
    )
    if monitor_ids is not None:
        statement = statement.where(MaintenanceWindow.monitor_id.in_(monitor_ids or [-1]))
    return list(db.execute(statement).scalars().all())


def is_under_maintenance(
    db: Session, monitor_id: int, *, at: datetime | None = None
) -> bool:
    return bool(active_windows(db, [monitor_id], at=at))


def window_intervals(db: Session, monitor_id: int) -> list[Interval]:
    """Every window for the monitor as intervals, for uptime filtering."""
    return _intervals(list_windows(db, monitor_id))


def inside_any(intervals: list[Interval], moment: datetime | None) -> bool:
    if moment is None:
        return False
    return any(interval.contains(moment) for interval in intervals)


def overlaps(
    db: Session,
    monitor: Monitor,
    starts_at: datetime,
    ends_at: datetime,
    *,
    exclude_id: int | None = None,
) -> list[MaintenanceWindow]:
    """Windows of the same monitor overlapping ``[starts_at, ends_at)``.

    Overlap is the standard range test: an existing window whose start is before
    the new end and whose end is after the new start. Half-open on both sides,
    so a window ending exactly when another starts does not overlap.
    """
    rows = db.execute(
        select(MaintenanceWindow).where(
            MaintenanceWindow.monitor_id == monitor.id,
            MaintenanceWindow.starts_at < ends_at,
            MaintenanceWindow.ends_at > starts_at,
        )
    ).scalars().all()
    if exclude_id is not None:
        rows = [row for row in rows if row.id != exclude_id]
    return list(rows)
