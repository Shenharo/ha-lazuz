"""Base entity for Lazuz."""
from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import LazuzCoordinator


class LazuzEntity(CoordinatorEntity[LazuzCoordinator]):
    """Common device info / coordinator wiring."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: LazuzCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.entry.entry_id)},
            name="Lazuz",
            manufacturer="Lazuz",
            configuration_url="https://lazuz.co.il",
        )
