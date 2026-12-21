"""Base entity for Lazuz."""
from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, LOGO_URL
from .coordinator import LazuzCoordinator


class LazuzEntity(CoordinatorEntity[LazuzCoordinator]):
    """Common device info / coordinator wiring."""

    _attr_has_entity_name = True
    # Served by __init__.py's static path so the Lazuz logo shows in the UI
    # without the home-assistant/brands repository.
    _attr_entity_picture = LOGO_URL

    def __init__(self, coordinator: LazuzCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.entry.entry_id)},
            name="Lazuz",
            manufacturer="Lazuz",
            configuration_url="https://lazuz.co.il",
        )
