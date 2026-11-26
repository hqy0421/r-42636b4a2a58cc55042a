"""Planned maintenance windows for a monitor.

Windows are scheduled, not a pause: the scheduler keeps probing and every
result is stored. While a window is active the incident engine ignores the
results, the dashboard and status page label the service as under maintenance,
and availability figures exclude the window's samples.
"""

from __future__ import annotations

from datetime import timezone

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_owned_monitor
from app.core.errors import APIError
from app.db.base import utcnow
from app.db.session import get_db
from app.models import MaintenanceWindow, Monitor, User
from app.schemas.maintenance import (
    MAX_WINDOW_SECONDS,
    MIN_WINDOW_SECONDS,
    MaintenanceWindowCreate,
    MaintenanceWindowOut,
    MaintenanceWindowUpdate,
)
from app.services import maintenance as maintenance_service

router = APIRouter(prefix="/api/monitors", tags=["maintenance"])


def _to_out(db: Session, window: MaintenanceWindow) -> MaintenanceWindowOut:
    now = utcnow()
    active = (
        maintenance_service._aware(window.starts_at)  # noqa: SLF001
        <= now
        < maintenance_service._aware(window.ends_at)  # noqa: SLF001
    )
    return MaintenanceWindowOut.model_validate(window).model_copy(update={"active": active})


def get_owned_window(
    window_id: int,
    monitor: Monitor = Depends(get_owned_monitor),
    db: Session = Depends(get_db),
) -> MaintenanceWindow:
    """A window on an owned monitor, or 404 — never a hint that it exists."""
    window = db.get(MaintenanceWindow, window_id)
    if window is None or window.monitor_id != monitor.id:
        raise APIError("not_found", "Maintenance window not found.", 404)
    return window


@router.get(
    "/{monitor_id}/maintenance",
    response_model=list[MaintenanceWindowOut],
    summary="List maintenance windows",
)
def list_maintenance(
    monitor: Monitor = Depends(get_owned_monitor), db: Session = Depends(get_db)
) -> list[MaintenanceWindowOut]:
    return [_to_out(db, window) for window in maintenance_service.list_windows(db, monitor.id)]


@router.post(
    "/{monitor_id}/maintenance",
    response_model=MaintenanceWindowOut,
    status_code=201,
    summary="Schedule a maintenance window",
)
def create_maintenance(
    payload: MaintenanceWindowCreate,
    monitor: Monitor = Depends(get_owned_monitor),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> MaintenanceWindowOut:
    try:
        starts_at, ends_at = payload.validated_range()
    except ValueError as exc:
        raise APIError("invalid_window", str(exc), 422) from exc

    if maintenance_service.overlaps(db, monitor, starts_at, ends_at):
        raise APIError(
            "window_overlap",
            "This monitor already has a maintenance window overlapping that period.",
            409,
        )

    window = MaintenanceWindow(
        monitor_id=monitor.id,
        user_id=user.id,
        reason=payload.reason,
        starts_at=starts_at,
        ends_at=ends_at,
    )
    db.add(window)
    db.commit()
    db.refresh(window)
    return _to_out(db, window)


@router.patch(
    "/{monitor_id}/maintenance/{window_id}",
    response_model=MaintenanceWindowOut,
    summary="Update a maintenance window",
)
def update_maintenance(
    payload: MaintenanceWindowUpdate,
    window: MaintenanceWindow = Depends(get_owned_window),
    monitor: Monitor = Depends(get_owned_monitor),
    db: Session = Depends(get_db),
) -> MaintenanceWindowOut:
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        raise APIError("nothing_to_update", "No fields to update.", 400)

    starts_at = (
        changes["starts_at"].astimezone(timezone.utc)
        if changes.get("starts_at") is not None
        else maintenance_service._aware(window.starts_at)  # noqa: SLF001
    )
    ends_at = (
        changes["ends_at"].astimezone(timezone.utc)
        if changes.get("ends_at") is not None
        else maintenance_service._aware(window.ends_at)  # noqa: SLF001
    )
    if not ends_at > starts_at:
        raise APIError("invalid_window", "ends_at must be after starts_at.", 422)

    duration = (ends_at - starts_at).total_seconds()
    if duration < MIN_WINDOW_SECONDS or duration > MAX_WINDOW_SECONDS:
        raise APIError(
            "invalid_window",
            f"a maintenance window must last between {MIN_WINDOW_SECONDS}s and 30 days",
            422,
        )

    if maintenance_service.overlaps(
        db, monitor, starts_at, ends_at, exclude_id=window.id
    ):
        raise APIError(
            "window_overlap",
            "Another maintenance window for this monitor overlaps that period.",
            409,
        )

    window.reason = changes.get("reason", window.reason)
    window.starts_at = starts_at
    window.ends_at = ends_at
    db.commit()
    db.refresh(window)
    return _to_out(db, window)


@router.delete(
    "/{monitor_id}/maintenance/{window_id}",
    status_code=204,
    summary="Cancel a maintenance window",
)
def delete_maintenance(
    window: MaintenanceWindow = Depends(get_owned_window),
    db: Session = Depends(get_db),
) -> Response:
    db.delete(window)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
