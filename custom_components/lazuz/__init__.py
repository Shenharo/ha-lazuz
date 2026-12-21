"""The Lazuz integration."""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import LazuzClient
from .booking import get_manager
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_BASE_URL,
    CONF_DEVICE_ID,
    CONF_REFRESH_TOKEN,
    DEFAULT_BASE,
    DOMAIN,
)
from .coordinator import LazuzCoordinator
from .models import LazuzConfigEntry, LazuzRuntimeData
from .services import async_register_services, async_unregister_services

__all__ = ["LazuzConfigEntry", "LazuzRuntimeData"]

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.BINARY_SENSOR, Platform.BUTTON, Platform.CALENDAR, Platform.SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: LazuzConfigEntry) -> bool:
    client = LazuzClient(
        async_get_clientsession(hass),
        entry.data.get(CONF_BASE_URL, DEFAULT_BASE),
        access_token=entry.data.get(CONF_ACCESS_TOKEN),
        refresh_token=entry.data.get(CONF_REFRESH_TOKEN),
        device_id=entry.data.get(CONF_DEVICE_ID),
    )

    def _persist_tokens(tokens: dict[str, Any]) -> None:
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data,
                  CONF_ACCESS_TOKEN: tokens.get("access_token"),
                  CONF_REFRESH_TOKEN: tokens.get("refresh_token")},
        )

    client.on_tokens_updated = _persist_tokens

    coordinator = LazuzCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = LazuzRuntimeData(client=client, coordinator=coordinator)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    get_manager(hass).async_setup()
    async_register_services(hass)
    return True


async def _async_reload(hass: HomeAssistant, entry: LazuzConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: LazuzConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if not hass.config_entries.async_loaded_entries(DOMAIN):
        async_unregister_services(hass)
        mgr = hass.data.get(DOMAIN, {}).pop("booking", None)
        if mgr is not None:
            mgr.async_unload()
    return unloaded
