"""The Lazuz integration."""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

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
from .services import async_register_services

__all__ = ["LazuzConfigEntry", "LazuzRuntimeData"]

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.BINARY_SENSOR, Platform.BUTTON, Platform.CALENDAR, Platform.SENSOR]

# This integration is configured only through the UI (config entries); it has no
# YAML schema of its own.
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the Lazuz services once, at the component level.

    Services are registered here, not in async_setup_entry, so they exist for
    the whole life of Home Assistant — even while an entry is reloading, and
    even if an entry's first refresh fails because the Lazuz server is briefly
    unreachable at startup. A service called while no account entry is loaded
    raises a clear ServiceValidationError (see _resolve), instead of the old
    "service not found" that appeared during the reload window.
    """
    async_register_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: LazuzConfigEntry) -> bool:
    client = LazuzClient(
        async_get_clientsession(hass),
        entry.data.get(CONF_BASE_URL, DEFAULT_BASE),
        access_token=entry.data.get(CONF_ACCESS_TOKEN),
        refresh_token=entry.data.get(CONF_REFRESH_TOKEN),
        device_id=entry.data.get(CONF_DEVICE_ID),
    )

    def _persist_tokens(tokens: dict[str, Any]) -> None:
        # A refreshed token is saved into entry.data. This fires the update
        # listener below, but it must NOT reload the entry: a reload mid-request
        # aborts an in-flight fetch, and when both accounts refresh at the same
        # moment (e.g. both 401 on the hourly availability fetch) they would
        # reload together and the refresh fails. The app just keeps the new
        # token and carries on, so we do the same.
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

    # Reload only when the user changes options (e.g. the preferred club), never
    # on a token-data save. add_update_listener fires on any entry change and
    # does not say which, so compare an options snapshot to tell them apart.
    last_options = dict(entry.options)

    async def _async_entry_updated(
        hass: HomeAssistant, updated: LazuzConfigEntry
    ) -> None:
        nonlocal last_options
        if not _options_changed(last_options, updated.options):
            return
        last_options = dict(updated.options)
        await hass.config_entries.async_reload(updated.entry_id)

    entry.async_on_unload(entry.add_update_listener(_async_entry_updated))
    get_manager(hass).async_setup()
    return True


def _options_changed(previous: Any, current: Any) -> bool:
    """True when the entry's options differ, i.e. a user settings change.

    A token refresh updates entry.data only and leaves options untouched, so
    this returns False for a token save — and the update listener skips the
    reload. Any real options change returns True and triggers one reload.
    """
    return dict(previous) != dict(current)


async def async_unload_entry(hass: HomeAssistant, entry: LazuzConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    # Services are NOT removed here: they are registered once at the component
    # level (async_setup) and must outlive any single entry's reload. Only the
    # booking manager (per-instance bus listener) is torn down with the last
    # entry.
    if not hass.config_entries.async_loaded_entries(DOMAIN):
        mgr = hass.data.get(DOMAIN, {}).pop("booking", None)
        if mgr is not None:
            mgr.async_unload()
    return unloaded
