"""Lazuz binary sensors."""
from __future__ import annotations

PARALLEL_UPDATES = 0

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import LazuzConfigEntry
from .entity import LazuzEntity


async def async_setup_entry(hass: HomeAssistant, entry: LazuzConfigEntry, add: AddEntitiesCallback) -> None:
    coord = entry.runtime_data.coordinator
    entities: list[BinarySensorEntity] = [LazuzConnectivity(coord)]
    if coord.club_id:
        entities.append(LazuzCanOpenDoor(coord))
    add(entities)


class LazuzConnectivity(LazuzEntity, BinarySensorEntity):
    _attr_translation_key = "connectivity"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    @property
    def unique_id(self) -> str:
        return f"{self.coordinator.entry.entry_id}_connectivity"

    @property
    def is_on(self) -> bool:
        # Connected when the authenticated poll last succeeded (reservations etc.
        # loaded), which is the meaningful signal; the server exposes no single
        # health endpoint we rely on.
        return self.coordinator.last_update_success


class LazuzCanOpenDoor(LazuzEntity, BinarySensorEntity):
    _attr_translation_key = "can_open_door"
    _attr_icon = "mdi:door"

    @property
    def unique_id(self) -> str:
        return f"{self.coordinator.entry.entry_id}_can_open_door"

    @property
    def is_on(self) -> bool:
        return bool(self.coordinator.data.get("can_open_door"))
