"""Uptime and response-time statistics, computed from stored checks.

Nothing here is estimated. If a monitor has only two hours of history, the
30-day window says so rather than quietly reporting 100%.

Checks recorded during a planned maintenance window are kept in the database —
they are still evidence — but they are excluded from availability figures:
expected-in-maintenance failures must neither lower the uptime percentage nor
count as lucky successes in its denominator. The raw response-time chart and
the check history still show them.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.models import (
    CheckOutcome,
    Incident,
    IncidentStatus,
    MaintenanceWindow,
    Monitor,
    MonitorCheck,
)
from app.services import maintenance as maintenance_service

WINDOWS = {"24h": timedelta(hours=24), "7d": timedelta(days=7), "30d": timedelta(days=30)}


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _clipped_windows(
    db: Session, monitor_ids: list[int], since: datetime, until: datetime
) -> list[tuple[int, datetime, datetime]]:
    """Maintenance intervals clipped to the query range, as (monitor, start, end)."""
    rows = db.execute(
        select(MaintenanceWindow).where(
            MaintenanceWindow.monitor_id.in_(monitor_ids or [-1]),
            MaintenanceWindow.starts_at < until,
            MaintenanceWindow.ends_at > since,
        )
    ).scalars().all()
    clipped: list[tuple[int, datetime, datetime]] = []
    for row in rows:
        start = max(since, _aware(row.starts_at) or since)
        end = min(until, _aware(row.ends_at) or until)
        if start < end:
            clipped.append((row.monitor_id, start, end))
    return clipped


def _excluded_counts(
    db: Session,
    monitor_ids: list[int],
    since: datetime,
    until: datetime,
) -> tuple[int, int]:
    """Checks inside maintenance windows: ``(total, down)``.

    Windows of one monitor never overlap (creation rejects it), so per-window
    counts can be summed without double counting.
    """
    excluded_total = 0
    excluded_down = 0
    for monitor_id, start, end in _clipped_windows(db, monitor_ids, since, until):
        total, down = db.execute(
            select(
                func.count(),
                func.coalesce(
                    func.sum(case((MonitorCheck.outcome == CheckOutcome.DOWN.value, 1), else_=0)),
                    0,
                ),
            ).where(
                MonitorCheck.monitor_id == monitor_id,
                MonitorCheck.checked_at >= start,
                MonitorCheck.checked_at < end,
            )
        ).one()
        excluded_total += int(total or 0)
        excluded_down += int(down or 0)
    return excluded_total, excluded_down


def uptime(db: Session, monitor_id: int, window: str = "24h") -> dict[str, Any]:
    """Share of checks that passed, plus the period actually covered.

    Maintenance-window samples are removed from both numerator and denominator;
    ``maintenance_checks`` reports how many samples were removed, so the figure
    never hides what it did.
    """
    span = WINDOWS.get(window, WINDOWS["24h"])
    now = datetime.now(timezone.utc)
    since = now - span

    total, passed, first_at = db.execute(
        select(
            func.count(),
            func.sum(case((MonitorCheck.outcome != CheckOutcome.DOWN.value, 1), else_=0)),
            func.min(MonitorCheck.checked_at),
        ).where(MonitorCheck.monitor_id == monitor_id, MonitorCheck.checked_at >= since)
    ).one()

    excluded_total, excluded_down = _excluded_counts(db, [monitor_id], since, now)
    effective_total = int(total or 0) - excluded_total
    effective_passed = int(passed or 0) - (excluded_total - excluded_down)

    if not total or effective_total <= 0:
        return {
            "window": window,
            "checks": effective_total,
            "uptime": None,
            "covers_from": None,
            "partial": True,
            "maintenance_checks": excluded_total,
        }

    earliest = _aware(first_at)
    # "Partial" means the data does not span the whole window — the UI says so
    # instead of implying a full month of perfect uptime after one afternoon.
    partial = earliest is not None and earliest > since + timedelta(minutes=5)

    return {
        "window": window,
        "checks": effective_total,
        "uptime": round(effective_passed / effective_total * 100, 3),
        "covers_from": earliest.isoformat() if earliest else None,
        "partial": partial,
        "maintenance_checks": excluded_total,
    }


def response_series(db: Session, monitor_id: int, hours: int = 24, buckets: int = 48) -> list[dict]:
    """Average response time per bucket, for the detail chart.

    Deliberately raw: the chart and the check history show every recorded
    probe, including those made during maintenance. Availability figures are
    what exclude maintenance, not the evidence itself.
    """
    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=hours)
    rows = db.execute(
        select(
            MonitorCheck.checked_at, MonitorCheck.response_ms, MonitorCheck.outcome
        ).where(MonitorCheck.monitor_id == monitor_id, MonitorCheck.checked_at >= since)
        .order_by(MonitorCheck.checked_at)
    ).all()

    width = timedelta(hours=hours) / buckets
    series: list[dict] = []
    for index in range(buckets):
        start = since + width * index
        end = start + width
        inside = [
            row for row in rows if start <= (_aware(row.checked_at) or since) < end
        ]
        durations = [row.response_ms for row in inside if row.response_ms is not None]
        failures = sum(1 for row in inside if row.outcome == CheckOutcome.DOWN.value)
        series.append(
            {
                "at": start.isoformat(),
                "avg_ms": round(sum(durations) / len(durations)) if durations else None,
                "checks": len(inside),
                "failures": failures,
            }
        )
    return series


def sparkline(db: Session, monitor_id: int, points: int = 24) -> list[int | None]:
    """The last N response times, oldest first — enough for a monitor card.

    A failed check is reported as ``None`` even when it has a latency: a fast
    500 is still a failure, and the card draws it as a red bar rather than a
    reassuringly short blue one.
    """
    rows = db.execute(
        select(MonitorCheck.response_ms, MonitorCheck.outcome)
        .where(MonitorCheck.monitor_id == monitor_id)
        .order_by(MonitorCheck.checked_at.desc())
        .limit(points)
    ).all()
    return [
        None if row.outcome == CheckOutcome.DOWN.value else row.response_ms
        for row in reversed(rows)
    ]


def average_response_ms(db: Session, monitor_ids: list[int], hours: int = 24) -> int | None:
    if not monitor_ids:
        return None
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    value = db.execute(
        select(func.avg(MonitorCheck.response_ms)).where(
            MonitorCheck.monitor_id.in_(monitor_ids),
            MonitorCheck.checked_at >= since,
            MonitorCheck.response_ms.isnot(None),
        )
    ).scalar_one()
    return int(value) if value is not None else None


def dashboard(db: Session, user_id: int) -> dict[str, Any]:
    """Counts for the overview, straight from the monitors and incidents."""
    monitors = db.execute(select(Monitor).where(Monitor.user_id == user_id)).scalars().all()
    by_status: dict[str, int] = {}
    for monitor in monitors:
        by_status[monitor.status] = by_status.get(monitor.status, 0) + 1

    open_incidents = db.execute(
        select(func.count())
        .select_from(Incident)
        .where(Incident.user_id == user_id, Incident.status == IncidentStatus.OPEN)
    ).scalar_one()

    ids = [monitor.id for monitor in monitors]
    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=24)
    total, passed = db.execute(
        select(
            func.count(),
            func.sum(case((MonitorCheck.outcome != CheckOutcome.DOWN.value, 1), else_=0)),
        ).where(MonitorCheck.monitor_id.in_(ids), MonitorCheck.checked_at >= since)
    ).one() if ids else (0, 0)

    # Availability excludes maintenance-window probes; the raw check count does
    # not, because those checks really ran and are stored.
    excluded_total, excluded_down = _excluded_counts(db, ids, since, now) if ids else (0, 0)
    effective_total = int(total or 0) - excluded_total
    effective_passed = int(passed or 0) - (excluded_total - excluded_down)

    maintenance_monitors = {
        window.monitor_id for window in maintenance_service.active_windows(db, ids, at=now)
    }

    return {
        "monitors": len(monitors),
        "operational": by_status.get("operational", 0),
        "degraded": by_status.get("degraded", 0),
        "down": by_status.get("down", 0),
        "paused": by_status.get("paused", 0),
        "pending": by_status.get("pending", 0),
        "maintenance": len(maintenance_monitors),
        "open_incidents": open_incidents,
        "checks_24h": total or 0,
        "uptime_24h": round(effective_passed / effective_total * 100, 3) if effective_total else None,
        "avg_response_ms": average_response_ms(db, ids),
    }
