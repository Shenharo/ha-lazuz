"""Lazuz sensors."""
from __future__ import annotations

PARALLEL_UPDATES = 0

from datetime import datetime, timezone
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import LazuzConfigEntry
from ._parse import (
    active_reservations,
    reservation_cancel_until,
    reservation_start,
    reservation_title,
    without_contact_details,
)
from .coordinator import LazuzCoordinator
from .entity import LazuzEntity


async def async_setup_entry(hass: HomeAssistant, entry: LazuzConfigEntry, add: AddEntitiesCallback) -> None:
    coord = entry.runtime_data.coordinator
    add([LazuzUpcomingCountSensor(coord), LazuzNextReservationSensor(coord)])


def _upcoming(coord: LazuzCoordinator) -> list[dict[str, Any]]:
    now = datetime.now(timezone.utc)
    items = active_reservations(coord.data.get("reservations"))
    future = []
    for r in items:
        start = reservation_start(r)
        if start is None:
            continue
        if start >= now:
            future.append((start, r))
    future.sort(key=lambda t: t[0])
    return [r for _, r in future]


class LazuzUpcomingCountSensor(LazuzEntity, SensorEntity):
    _attr_translation_key = "upcoming_reservations"
    _attr_icon = "mdi:calendar-clock"

    @property
    def unique_id(self) -> str:
        return f"{self.coordinator.entry.entry_id}_upcoming_count"

    @property
    def native_value(self) -> int:
        return len(_upcoming(self.coordinator))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "reservations": [
                without_contact_details(r) for r in _upcoming(self.coordinator)[:10]
            ]
        }


class LazuzNextReservationSensor(LazuzEntity, SensorEntity):
    _attr_translation_key = "next_reservation"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:calendar-arrow-right"

    @property
    def unique_id(self) -> str:
        return f"{self.coordinator.entry.entry_id}_next_reservation"

    @property
    def native_value(self) -> datetime | None:
        items = _upcoming(self.coordinator)
        return reservation_start(items[0]) if items else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        items = _upcoming(self.coordinator)
        if not items:
            return {}
        cancel_until = reservation_cancel_until(items[0])
        cancellable = (
            None if cancel_until is None else datetime.now(timezone.utc) < cancel_until
        )
        return {
            "title": reservation_title(items[0]),
            "cancel_until": cancel_until.isoformat() if cancel_until else None,
            "cancellable": cancellable,
            "raw": without_contact_details(items[0]),
        }
