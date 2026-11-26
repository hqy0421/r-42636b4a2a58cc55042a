"""Planned maintenance windows.

A window has an explicit start and end. A check whose ``checked_at`` falls
inside a window is still stored — it is evidence about what the target did —
but the incident engine ignores it:

* failures neither increment the failure counter nor open an incident, so no
  one is paged for an expected wobble;
* a success inside the window can never close an incident that opened before
  the window started;
* uptime figures exclude the same samples from their denominator.

Whether a monitor is shown as "under maintenance" is derived from these rows,
never copied onto the monitor: the state ends itself when the end time passes.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin
from app.db.types import UTCDateTime

if TYPE_CHECKING:
    pass


class MaintenanceWindow(Base, TimestampMixin):
    __tablename__ = "maintenance_windows"
    __table_args__ = (
        # Listing a monitor's windows in chronological order.
        Index("ix_maintenance_monitor_start", "monitor_id", "starts_at"),
        # "Is anything active right now?" is a range scan on the two bounds.
        Index("ix_maintenance_active", "starts_at", "ends_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    monitor_id: Mapped[int] = mapped_column(
        ForeignKey("monitors.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )

    reason: Mapped[str] = mapped_column(String(255))
    starts_at: Mapped[datetime] = mapped_column(UTCDateTime)
    ends_at: Mapped[datetime] = mapped_column(UTCDateTime)
