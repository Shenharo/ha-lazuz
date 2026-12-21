"""Base entity for Lazuz."""
from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_LABEL, CONF_NAME, DOMAIN
from .coordinator import LazuzCoordinator

if TYPE_CHECKING:
    from . import LazuzConfigEntry


class LazuzEntity(CoordinatorEntity[LazuzCoordinator]):
    """Common device info / coordinator wiring."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: LazuzCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.entry.entry_id)},
            name=account_device_name(coordinator.entry),
            manufacturer="Lazuz",
            configuration_url="https://lazuz.co.il",
        )


def account_label(entry: LazuzConfigEntry) -> str:
    """Short per-account label: an explicit label, else the registered first name."""
    label = (entry.data.get(CONF_LABEL) or entry.options.get(CONF_LABEL) or "").strip()
    if label:
        return label
    name = (entry.data.get(CONF_NAME) or "").strip()
    return name.split()[0] if name else ""


def account_device_name(entry: LazuzConfigEntry) -> str:
    """Device name per account, e.g. 'Lazuz (<first name>)'. Plain 'Lazuz' with no label.

    Changing this never renames entities that already exist (Home Assistant keeps
    their entity_id in the registry), so the first account's entity_ids stay put;
    a second account's entities auto-suffix (_2) and never collide.
    """
    label = account_label(entry)
    return f"Lazuz ({label})" if label else "Lazuz"
