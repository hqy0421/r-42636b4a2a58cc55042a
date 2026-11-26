"""Planned maintenance: windows, suppressed checks, incidents and uptime.

The rules under test:

* checks that start inside a window are still stored;
* their failures do not open incidents or send alerts;
* the public status page labels the service as under maintenance, not down;
* an incident opened before a window is neither closed by in-window successes
  nor extended by in-window failures;
* after the window, checks are judged on outside-the-window evidence again;
* maintenance samples leave the uptime denominator.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db.base import utcnow
from app.db.session import SessionLocal
from app.models import Incident, IncidentStatus, MaintenanceWindow, Monitor, MonitorCheck
from app.services import incidents as incident_engine
from app.services import maintenance as maintenance_service
from app.services.checker import CheckResult
from app.services.checker import CheckOutcome
from tests.conftest import DEMO_BASE


def _window(
    auth_client: TestClient,
    monitor_id: int,
    *,
    start_delta: timedelta = timedelta(minutes=-5),
    end_delta: timedelta = timedelta(minutes=30),
    reason: str = "Database upgrade",
) -> dict:
    now = datetime.now(timezone.utc)
    response = auth_client.post(
        f"/api/monitors/{monitor_id}/maintenance",
        json={
            "reason": reason,
            "starts_at": (now + start_delta).isoformat(),
            "ends_at": (now + end_delta).isoformat(),
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_a_window_is_created_listed_and_marked_active(
    auth_client: TestClient, make_monitor
) -> None:
    monitor = make_monitor()
    window = _window(auth_client, monitor["id"])
    assert window["active"] is True
    assert window["reason"] == "Database upgrade"

    listing = auth_client.get(f"/api/monitors/{monitor['id']}/maintenance")
    assert listing.status_code == 200
    assert [item["id"] for item in listing.json()] == [window["id"]]
    assert listing.json()[0]["active"] is True

    detail = auth_client.get(f"/api/monitors/{monitor['id']}").json()
    assert detail["under_maintenance"] is True
    assert detail["active_maintenance"]["id"] == window["id"]
    assert detail["active_maintenance"]["reason"] == "Database upgrade"


def test_windows_validate_their_shape(auth_client: TestClient, make_monitor) -> None:
    monitor = make_monitor()
    now = datetime.now(timezone.utc)

    backwards = auth_client.post(
        f"/api/monitors/{monitor['id']}/maintenance",
        json={
            "reason": "bad",
            "starts_at": (now + timedelta(hours=1)).isoformat(),
            "ends_at": now.isoformat(),
        },
    )
    assert backwards.status_code == 422
    assert backwards.json()["error"]["code"] == "invalid_window"

    too_short = auth_client.post(
        f"/api/monitors/{monitor['id']}/maintenance",
        json={
            "reason": "bad",
            "starts_at": now.isoformat(),
            "ends_at": (now + timedelta(seconds=5)).isoformat(),
        },
    )
    assert too_short.status_code == 422

    naive = auth_client.post(
        f"/api/monitors/{monitor['id']}/maintenance",
        json={
            "reason": "bad",
            "starts_at": now.replace(tzinfo=None).isoformat(),
            "ends_at": (now + timedelta(hours=1)).replace(tzinfo=None).isoformat(),
        },
    )
    assert naive.status_code == 422


def test_overlapping_windows_are_rejected_and_deletion_frees_the_slot(
    auth_client: TestClient, make_monitor
) -> None:
    monitor = make_monitor()
    now = datetime.now(timezone.utc)
    _window(auth_client, monitor["id"])

    overlapping = auth_client.post(
        f"/api/monitors/{monitor['id']}/maintenance",
        json={
            "reason": "Other work",
            "starts_at": (now + timedelta(minutes=10)).isoformat(),
            "ends_at": (now + timedelta(hours=2)).isoformat(),
        },
    )
    assert overlapping.status_code == 409
    assert overlapping.json()["error"]["code"] == "window_overlap"

    # Back-to-back windows do not overlap: half-open bounds, with a clear gap
    # so request-handling latency cannot blur the boundary.
    adjacent = auth_client.post(
        f"/api/monitors/{monitor['id']}/maintenance",
        json={
            "reason": "Follow-up",
            "starts_at": (now + timedelta(minutes=31)).isoformat(),
            "ends_at": (now + timedelta(hours=2)).isoformat(),
        },
    )
    assert adjacent.status_code == 201

    first = auth_client.get(f"/api/monitors/{monitor['id']}/maintenance").json()[0]
    deleted = auth_client.delete(
        f"/api/monitors/{monitor['id']}/maintenance/{first['id']}"
    )
    assert deleted.status_code == 204
    remaining = auth_client.get(f"/api/monitors/{monitor['id']}/maintenance").json()
    assert [window["reason"] for window in remaining] == ["Follow-up"]

    # With the first window gone, its old slot is free again.
    freed = auth_client.post(
        f"/api/monitors/{monitor['id']}/maintenance",
        json={
            "reason": "Replacement",
            "starts_at": (now + timedelta(minutes=1)).isoformat(),
            "ends_at": (now + timedelta(minutes=10)).isoformat(),
        },
    )
    assert freed.status_code == 201


def test_a_window_can_be_edited(auth_client: TestClient, make_monitor) -> None:
    monitor = make_monitor()
    window = _window(auth_client, monitor["id"])
    now = datetime.now(timezone.utc)

    edited = auth_client.patch(
        f"/api/monitors/{monitor['id']}/maintenance/{window['id']}",
        json={
            "reason": "Rescheduled work",
            "starts_at": (now + timedelta(hours=2)).isoformat(),
            "ends_at": (now + timedelta(hours=3)).isoformat(),
        },
    )
    assert edited.status_code == 200, edited.text
    body = edited.json()
    assert body["reason"] == "Rescheduled work"
    assert body["active"] is False

    # Moving it onto another window is rejected.
    now2 = datetime.now(timezone.utc)
    other = auth_client.post(
        f"/api/monitors/{monitor['id']}/maintenance",
        json={
            "reason": "Other work",
            "starts_at": (now2 - timedelta(minutes=10)).isoformat(),
            "ends_at": (now2 + timedelta(minutes=10)).isoformat(),
        },
    )
    assert other.status_code == 201
    conflict = auth_client.patch(
        f"/api/monitors/{monitor['id']}/maintenance/{window['id']}",
        json={
            "starts_at": (now2 - timedelta(minutes=1)).isoformat(),
            "ends_at": (now2 + timedelta(minutes=5)).isoformat(),
        },
    )
    assert conflict.status_code == 409

    # An inverted range is rejected too.
    inverted = auth_client.patch(
        f"/api/monitors/{monitor['id']}/maintenance/{window['id']}",
        json={"ends_at": (now - timedelta(hours=5)).isoformat()},
    )
    assert inverted.status_code == 422


def test_window_crud_is_owner_scoped(auth_client: TestClient, make_monitor) -> None:
    monitor = make_monitor()
    window = _window(auth_client, monitor["id"])

    auth_client.cookies.clear()
    auth_client.post(
        "/api/auth/register", json={"email": "other@example.com", "password": "correct-horse-battery"}
    )
    assert (
        auth_client.get(f"/api/monitors/{monitor['id']}/maintenance").status_code == 404
    )
    assert (
        auth_client.delete(
            f"/api/monitors/{monitor['id']}/maintenance/{window['id']}"
        ).status_code
        == 404
    )


def test_failures_inside_a_window_are_stored_but_open_no_incident(
    auth_client: TestClient, make_monitor
) -> None:
    monitor = make_monitor("/demo/error", failure_threshold=1)
    _window(auth_client, monitor["id"])

    for _ in range(4):
        result = auth_client.post(f"/api/monitors/{monitor['id']}/check")
        assert result.status_code == 200
        assert result.json()["suppressed"] is True

    # Every check exists — the evidence is preserved — but nothing opened and
    # the monitor was never flipped to down.
    checks = auth_client.get(f"/api/monitors/{monitor['id']}/checks").json()
    assert checks["total"] == 4
    assert all(item["outcome"] == "down" for item in checks["items"])

    assert auth_client.get(f"/api/monitors/{monitor['id']}/incidents").json()["total"] == 0
    state = auth_client.get(f"/api/monitors/{monitor['id']}").json()
    assert state["status"] != "down"
    assert state["consecutive_failures"] == 0
    assert state["under_maintenance"] is True


def test_the_public_status_page_shows_maintenance_not_an_outage(
    auth_client: TestClient, make_monitor, client: TestClient
) -> None:
    broken = make_monitor("/demo/error", name="Checkout", failure_threshold=1)
    _window(auth_client, broken["id"])
    auth_client.post(f"/api/monitors/{broken['id']}/check")

    auth_client.post(
        "/api/status-pages",
        json={"slug": "acme", "title": "Acme", "monitor_ids": [broken["id"]]},
    )
    auth_client.cookies.clear()

    public = auth_client.get("/api/status/acme")
    assert public.status_code == 200
    body = public.json()
    assert body["overall"] == "under_maintenance"
    service = body["services"][0]
    assert service["status"] == "maintenance"
    assert service["under_maintenance"] is True
    assert service["maintenance_reason"] == "Database upgrade"
    # Suppressed checks opened no incident, so none is published.
    assert body["incidents"] == []


def test_a_pre_window_incident_survives_in_window_results(
    auth_client: TestClient, make_monitor
) -> None:
    monitor = make_monitor("/demo/error", failure_threshold=1)

    # Real failure before maintenance: an incident opens the normal way.
    auth_client.post(f"/api/monitors/{monitor['id']}/check")
    incidents = auth_client.get(f"/api/monitors/{monitor['id']}/incidents").json()
    assert incidents["total"] == 1
    incident_id = incidents["items"][0]["id"]

    _window(auth_client, monitor["id"])

    # More failures inside the window must not extend or duplicate it.
    auth_client.post(f"/api/monitors/{monitor['id']}/check")
    after_failures = auth_client.get(f"/api/monitors/{monitor['id']}/incidents").json()
    assert after_failures["total"] == 1
    assert after_failures["items"][0]["id"] == incident_id
    assert after_failures["items"][0]["failure_count"] == 1

    # A success inside the window cannot close it either.
    auth_client.patch(
        f"/api/monitors/{monitor['id']}", json={"url": f"{DEMO_BASE}/demo/healthy"}
    )
    auth_client.post(f"/api/monitors/{monitor['id']}/check")
    still_open = auth_client.get(f"/api/monitors/{monitor['id']}/incidents").json()
    assert still_open["items"][0]["id"] == incident_id
    assert still_open["items"][0]["status"] == "open"
    assert still_open["items"][0]["resolved_at"] is None


def test_recovery_after_the_window_uses_real_outside_evidence(
    auth_client: TestClient, make_monitor
) -> None:
    monitor = make_monitor("/demo/error", failure_threshold=1)
    auth_client.post(f"/api/monitors/{monitor['id']}/check")
    incident_id = (
        auth_client.get(f"/api/monitors/{monitor['id']}/incidents").json()["items"][0]["id"]
    )

    now = datetime.now(timezone.utc)
    # A window that has already ended.
    auth_client.post(
        f"/api/monitors/{monitor['id']}/maintenance",
        json={
            "reason": "Finished work",
            "starts_at": (now - timedelta(hours=2)).isoformat(),
            "ends_at": (now - timedelta(hours=1)).isoformat(),
        },
    ).raise_for_status()

    auth_client.patch(
        f"/api/monitors/{monitor['id']}", json={"url": f"{DEMO_BASE}/demo/healthy"}
    )
    result = auth_client.post(f"/api/monitors/{monitor['id']}/check")
    assert result.json()["suppressed"] is False

    incident = auth_client.get(f"/api/monitors/{monitor['id']}/incidents").json()["items"][0]
    assert incident["id"] == incident_id
    assert incident["status"] == "resolved"
    assert incident["resolved_at"] is not None


def test_a_failure_after_the_window_reopens_incident_judgement(
    auth_client: TestClient, make_monitor
) -> None:
    monitor = make_monitor("/demo/error", failure_threshold=1)
    now = datetime.now(timezone.utc)
    auth_client.post(
        f"/api/monitors/{monitor['id']}/maintenance",
        json={
            "reason": "Finished work",
            "starts_at": (now - timedelta(hours=2)).isoformat(),
            "ends_at": (now - timedelta(hours=1)).isoformat(),
        },
    ).raise_for_status()

    auth_client.post(f"/api/monitors/{monitor['id']}/check")
    incidents = auth_client.get(f"/api/monitors/{monitor['id']}/incidents").json()
    assert incidents["total"] == 1
    assert incidents["items"][0]["status"] == "open"
    assert auth_client.get(f"/api/monitors/{monitor['id']}").json()["status"] == "down"


def test_uptime_excludes_maintenance_samples_from_the_denominator(
    auth_client: TestClient, make_monitor
) -> None:
    monitor = make_monitor("/demo/healthy")
    now = datetime.now(timezone.utc)

    # Two healthy checks before the window starts.
    for _ in range(2):
        auth_client.post(f"/api/monitors/{monitor['id']}/check")

    # The window opens a second in the future, so the checks already stored
    # precede it; the failing checks below are recorded after it opens.
    start = now + timedelta(seconds=1)
    auth_client.post(
        f"/api/monitors/{monitor['id']}/maintenance",
        json={
            "reason": "Database upgrade",
            "starts_at": start.isoformat(),
            "ends_at": (now + timedelta(minutes=30)).isoformat(),
        },
    ).raise_for_status()
    auth_client.patch(
        f"/api/monitors/{monitor['id']}", json={"url": f"{DEMO_BASE}/demo/error"}
    )
    import time

    time.sleep(1.1)  # cross the window boundary before probing again
    for _ in range(2):
        auth_client.post(f"/api/monitors/{monitor['id']}/check")

    detail = auth_client.get(f"/api/monitors/{monitor['id']}").json()
    window_24h = detail["uptime"]["24h"]
    assert window_24h["checks"] == 2  # only the outside-the-window samples
    assert window_24h["maintenance_checks"] == 2
    assert window_24h["uptime"] == 100.0

    # The raw history still contains every probe.
    assert auth_client.get(f"/api/monitors/{monitor['id']}/checks").json()["total"] == 4


def test_uptime_with_only_maintenance_samples_reports_no_figure(
    auth_client: TestClient, make_monitor
) -> None:
    monitor = make_monitor("/demo/error", failure_threshold=1)
    _window(auth_client, monitor["id"])
    auth_client.post(f"/api/monitors/{monitor['id']}/check")

    window_24h = auth_client.get(f"/api/monitors/{monitor['id']}").json()["uptime"]["24h"]
    assert window_24h["checks"] == 0
    assert window_24h["maintenance_checks"] == 1
    assert window_24h["uptime"] is None


def test_dashboard_counts_maintenance_separately(
    auth_client: TestClient, make_monitor
) -> None:
    monitored = make_monitor("/demo/healthy", name="In maintenance")
    fine = make_monitor("/demo/healthy", name="Fine")
    _window(auth_client, monitored["id"])
    auth_client.post(f"/api/monitors/{monitored['id']}/check")
    auth_client.post(f"/api/monitors/{fine['id']}/check")

    dashboard = auth_client.get("/api/dashboard").json()
    assert dashboard["maintenance"] == 1
    assert dashboard["monitors"] == 2


# --------------------------------------------------------------------------- #
# Engine-level tests: the window lookup itself, independent of HTTP plumbing. #
# --------------------------------------------------------------------------- #


async def test_a_scheduled_tick_during_maintenance_records_but_does_not_alert(
    auth_client: TestClient, make_monitor
) -> None:
    """The whole scheduler path: claim → check → persist → (no) alert."""
    import asyncio

    from app.services.scheduler import MonitorScheduler

    monitor = make_monitor("/demo/error", failure_threshold=1)
    _window(auth_client, monitor["id"])

    with SessionLocal() as db:
        db.get(Monitor, monitor["id"]).next_check_at = utcnow()
        db.commit()

    engine = MonitorScheduler()
    started = await engine.tick()
    assert started == 1
    await asyncio.wait_for(asyncio.gather(*engine._workers), timeout=10)  # noqa: SLF001

    checks = auth_client.get(f"/api/monitors/{monitor['id']}/checks").json()
    assert checks["total"] == 1  # the probe happened and was stored
    assert checks["items"][0]["manual"] is False
    assert auth_client.get(f"/api/monitors/{monitor['id']}/incidents").json()["total"] == 0
    state = auth_client.get(f"/api/monitors/{monitor['id']}").json()
    assert state["status"] != "down"


def test_active_windows_are_time_bounded() -> None:
    with SessionLocal() as db:
        user_id, monitor_id = _seed_minimal(db)
        now = utcnow()
        past = MaintenanceWindow(
            monitor_id=monitor_id,
            user_id=user_id,
            reason="past",
            starts_at=now - timedelta(hours=2),
            ends_at=now - timedelta(hours=1),
        )
        active = MaintenanceWindow(
            monitor_id=monitor_id,
            user_id=user_id,
            reason="active",
            starts_at=now - timedelta(minutes=5),
            ends_at=now + timedelta(minutes=5),
        )
        future = MaintenanceWindow(
            monitor_id=monitor_id,
            user_id=user_id,
            reason="future",
            starts_at=now + timedelta(hours=1),
            ends_at=now + timedelta(hours=2),
        )
        db.add_all([past, active, future])
        db.commit()

        assert maintenance_service.is_under_maintenance(db, monitor_id) is True
        rows = maintenance_service.active_windows(db, [monitor_id])
        assert [row.reason for row in rows] == ["active"]
        assert maintenance_service.is_under_maintenance(
            db, monitor_id, at=now - timedelta(hours=3)
        ) is False


def test_record_check_suppresses_every_outcome_inside_a_window() -> None:
    with SessionLocal() as db:
        user_id, monitor_id = _seed_minimal(db, failure_threshold=1)
        now = utcnow()
        db.add(
            MaintenanceWindow(
                monitor_id=monitor_id,
                user_id=user_id,
                reason="window",
                starts_at=now - timedelta(minutes=1),
                ends_at=now + timedelta(minutes=1),
            )
        )
        db.commit()
        monitor = db.get(Monitor, monitor_id)

        check, transition = incident_engine.record_check(
            db, monitor, CheckResult(CheckOutcome.DOWN, error="Expected 200, got 500")
        )
        assert transition.suppressed is True
        assert transition.incident_opened is None
        assert db.get(Monitor, monitor_id).consecutive_failures == 0
        assert db.execute(select(Incident)).scalars().all() == []
        assert db.get(MonitorCheck, check.id) is not None  # still stored

        check2, transition2 = incident_engine.record_check(
            db, monitor, CheckResult(CheckOutcome.UP, status_code=200, response_ms=10)
        )
        assert transition2.suppressed is True
        assert transition2.incident_resolved is None
        assert db.get(Monitor, monitor_id).status == "pending"  # untouched


def test_window_ending_exactly_at_check_time_does_not_suppress() -> None:
    with SessionLocal() as db:
        user_id, monitor_id = _seed_minimal(db, failure_threshold=1)
        now = utcnow()
        db.add(
            MaintenanceWindow(
                monitor_id=monitor_id,
                user_id=user_id,
                reason="window",
                starts_at=now - timedelta(hours=2),
                ends_at=now,
            )
        )
        db.commit()
        monitor = db.get(Monitor, monitor_id)

        _, transition = incident_engine.record_check(
            db, monitor, CheckResult(CheckOutcome.DOWN, error="Expected 200, got 500")
        )
        assert transition.suppressed is False
        assert transition.incident_opened is not None


monitor_seed_counter = [0]


def _seed_minimal(db, *, failure_threshold: int = 3) -> tuple[int, int]:
    from app.models import User

    monitor_seed_counter[0] += 1
    user = User(
        email=f"engine-{monitor_seed_counter[0]}@example.com",
        password_hash="x",
    )
    db.add(user)
    db.flush()
    monitor = Monitor(
        user_id=user.id,
        name="Engine monitor",
        url=f"{DEMO_BASE}/demo/healthy",
        failure_threshold=failure_threshold,
    )
    db.add(monitor)
    db.commit()
    return user.id, monitor.id


@pytest.mark.parametrize("naive", [False, True])
def test_intervals_accept_naive_and_aware_sqlite_datetimes(naive: bool) -> None:
    now = utcnow()
    moment = now.replace(tzinfo=None) if naive else now
    interval = maintenance_service.Interval(
        starts_at=now - timedelta(minutes=1), ends_at=now + timedelta(minutes=1)
    )
    assert interval.contains(moment) is True


def test_half_open_bounds_touch_without_overlapping() -> None:
    """A window ending exactly when another starts does not overlap it."""
    with SessionLocal() as db:
        user_id, monitor_id = _seed_minimal(db)
        now = utcnow()
        first = MaintenanceWindow(
            monitor_id=monitor_id,
            user_id=user_id,
            reason="first",
            starts_at=now,
            ends_at=now + timedelta(hours=1),
        )
        db.add(first)
        db.commit()
        monitor = db.get(Monitor, monitor_id)

        # Exact touch: [now+1h, now+2h) against [now, now+1h).
        assert (
            maintenance_service.overlaps(
                db, monitor, now + timedelta(hours=1), now + timedelta(hours=2)
            )
            == []
        )
        # One microsecond earlier is a genuine overlap.
        assert maintenance_service.overlaps(
            db,
            monitor,
            now + timedelta(hours=1, microseconds=-1),
            now + timedelta(hours=2),
        ) == [first]


def test_open_incident_before_window_is_not_extended_by_in_window_failures() -> None:
    """The full state-machine sequence at engine level, no HTTP in between."""
    with SessionLocal() as db:
        user_id, monitor_id = _seed_minimal(db, failure_threshold=1)
        monitor = db.get(Monitor, monitor_id)

        # Incident opens before any window.
        _, first = incident_engine.record_check(
            db, monitor, CheckResult(CheckOutcome.DOWN, error="Expected 200, got 500")
        )
        assert first.incident_opened is not None
        incident = db.execute(select(Incident)).scalar_one()
        assert incident.status == IncidentStatus.OPEN

        now = utcnow()
        db.add(
            MaintenanceWindow(
                monitor_id=monitor_id,
                user_id=user_id,
                reason="window",
                starts_at=now - timedelta(minutes=1),
                ends_at=now + timedelta(minutes=1),
            )
        )
        db.commit()

        # Failure inside the window: stored, incident untouched.
        _, suppressed_fail = incident_engine.record_check(
            db, db.get(Monitor, monitor_id),
            CheckResult(CheckOutcome.DOWN, error="Expected 200, got 500"),
        )
        assert suppressed_fail.suppressed is True
        db.refresh(incident)
        assert incident.failure_count == 1
        assert incident.status == IncidentStatus.OPEN

        # Success inside the window: still no resolution.
        _, suppressed_ok = incident_engine.record_check(
            db, db.get(Monitor, monitor_id),
            CheckResult(CheckOutcome.UP, status_code=200, response_ms=5),
        )
        assert suppressed_ok.suppressed is True
        db.refresh(incident)
        assert incident.status == IncidentStatus.OPEN
        assert incident.resolved_at is None

        # Checks inside the window exist for the record.
        stored = db.execute(
            select(MonitorCheck).where(MonitorCheck.monitor_id == monitor_id)
        ).scalars().all()
        assert len(stored) == 3
