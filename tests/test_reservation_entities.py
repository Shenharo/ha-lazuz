"""Reservation sensors and calendar over a live-shaped payload.

Every value is a placeholder; the coordinator is faked, so nothing hits the network.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

from custom_components.lazuz._parse import LAZUZ_TZ
from custom_components.lazuz._resolve import _collect_reservations
from custom_components.lazuz.calendar import LazuzCalendar
from custom_components.lazuz.sensor import (
    LazuzNextReservationSensor,
    LazuzUpcomingCountSensor,
)

TOMORROW = datetime.now(LAZUZ_TZ).date() + timedelta(days=1)
PII = ("Test", "test@example.com", "+972500000000")


def _row(day: Any, **extra: Any) -> dict[str, Any]:
    return {
        "id": 1, "cTitle": "Court 1", "canceled": None,
        "start_date": day.isoformat(), "end_date": day.isoformat(),
        "start_time": "18:30:00", "end_time": "19:30:00",
        "cancel_until": f"{day.isoformat()}T10:30:00.000Z",
        "name": PII[0], "email": PII[1], "phone": PII[2], **extra,
    }


def _coordinator(rows: list[dict[str, Any]]) -> Any:
    entry = SimpleNamespace(entry_id="E1", title="Lazuz", data={}, options={})
    return SimpleNamespace(data={"reservations": rows}, entry=entry)


ROWS = [
    _row(TOMORROW + timedelta(days=7), id=2),
    _row(TOMORROW),
    _row(TOMORROW, id=3, canceled=1),
    _row(TOMORROW - timedelta(days=5), id=4),
]


def test_upcoming_count_and_next() -> None:
    coord = _coordinator(ROWS)
    count = LazuzUpcomingCountSensor(coord)
    nxt = LazuzNextReservationSensor(coord)
    assert count.native_value == 2
    assert nxt.native_value == datetime.combine(
        TOMORROW, datetime.min.time(), LAZUZ_TZ
    ).replace(hour=18, minute=30)
    attrs = nxt.extra_state_attributes
    assert attrs["title"] == "Court 1"
    assert attrs["cancellable"] is True
    assert "T10:30:00" in attrs["cancel_until"]


def test_no_contact_details_reach_state_or_service() -> None:
    coord = _coordinator(ROWS)
    entry = SimpleNamespace(
        entry_id="E1", title="Lazuz", data={}, options={},
        runtime_data=SimpleNamespace(coordinator=coord),
    )
    shown = repr([
        LazuzUpcomingCountSensor(coord).extra_state_attributes,
        LazuzNextReservationSensor(coord).extra_state_attributes,
        _collect_reservations([entry], datetime.now(LAZUZ_TZ), include_past=True),
    ])
    assert not any(value in shown for value in PII)


def test_empty_payload() -> None:
    coord = _coordinator([])
    assert LazuzUpcomingCountSensor(coord).native_value == 0
    assert LazuzNextReservationSensor(coord).native_value is None
    assert LazuzNextReservationSensor(coord).extra_state_attributes == {}
    assert LazuzCalendar(coord).event is None


def test_calendar_event() -> None:
    event = LazuzCalendar(_coordinator(ROWS)).event
    assert event is not None
    assert event.summary == "Court 1"
    assert (event.start.hour, event.end.hour) == (18, 19)
