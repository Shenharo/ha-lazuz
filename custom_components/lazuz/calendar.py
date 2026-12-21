"""Lazuz calendar — upcoming reservations as events."""
from __future__ import annotations

PARALLEL_UPDATES = 0

from datetime import datetime, timedelta, timezone
from typing import Any

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import LazuzConfigEntry
from ._parse import as_list, reservation_end, reservation_start, reservation_title
from .coordinator import LazuzCoordinator
from .entity import LazuzEntity


async def async_setup_entry(hass: HomeAssistant, entry: LazuzConfigEntry, add: AddEntitiesCallback) -> None:
    add([LazuzCalendar(entry.runtime_data.coordinator)])


def _events(coord: LazuzCoordinator, lo: datetime | None = None, hi: datetime | None = None) -> list[CalendarEvent]:
    out: list[CalendarEvent] = []
    for r in as_list(coord.data.get("reservations")):
        start = reservation_start(r)
        if start is None:
            continue
        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        end = reservation_end(r) or (start + timedelta(hours=1))
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        if lo and end < lo:
            continue
        if hi and start > hi:
            continue
        out.append(CalendarEvent(start=start, end=end, summary=reservation_title(r)))
    out.sort(key=lambda e: e.start)
    return out


class LazuzCalendar(LazuzEntity, CalendarEntity):
    _attr_translation_key = "reservations"
    _attr_icon = "mdi:calendar"

    @property
    def unique_id(self) -> str:
        return f"{self.coordinator.entry.entry_id}_calendar"

    @property
    def event(self) -> CalendarEvent | None:
        now = datetime.now(timezone.utc)
        upcoming = [e for e in _events(self.coordinator) if e.end >= now]
        return upcoming[0] if upcoming else None

    async def async_get_events(self, hass: HomeAssistant, start_date: datetime, end_date: datetime) -> list[CalendarEvent]:
        return _events(self.coordinator, start_date, end_date)
