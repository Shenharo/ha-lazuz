"""Lazuz buttons (door open). Pressing performs a real-world action."""
from __future__ import annotations

PARALLEL_UPDATES = 1

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import LazuzConfigEntry
from .entity import LazuzEntity


async def async_setup_entry(hass: HomeAssistant, entry: LazuzConfigEntry, add: AddEntitiesCallback) -> None:
    coord = entry.runtime_data.coordinator
    if coord.club_id:
        add([LazuzOpenDoorButton(coord)])


class LazuzOpenDoorButton(LazuzEntity, ButtonEntity):
    _attr_translation_key = "open_door"
    _attr_icon = "mdi:door-open"

    @property
    def unique_id(self) -> str:
        return f"{self.coordinator.entry.entry_id}_open_door"

    async def async_press(self) -> None:
        await self.coordinator.client.async_open_door(self.coordinator.club_id)
