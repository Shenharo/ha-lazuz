"""The Lazuz integration."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import LazuzClient
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_BASE_URL,
    CONF_REFRESH_TOKEN,
    DEFAULT_BASE,
    DOMAIN,
)
from .coordinator import LazuzCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.BINARY_SENSOR, Platform.BUTTON, Platform.CALENDAR, Platform.SENSOR]


@dataclass
class LazuzRuntimeData:
    client: LazuzClient
    coordinator: LazuzCoordinator


type LazuzConfigEntry = ConfigEntry[LazuzRuntimeData]


async def async_setup_entry(hass: HomeAssistant, entry: LazuzConfigEntry) -> bool:
    """Set up Lazuz from a config entry."""
    client = LazuzClient(
        async_get_clientsession(hass),
        entry.data.get(CONF_BASE_URL, DEFAULT_BASE),
        access_token=entry.data.get(CONF_ACCESS_TOKEN),
        refresh_token=entry.data.get(CONF_REFRESH_TOKEN),
    )

    def _persist_tokens(tokens: dict[str, Any]) -> None:
        # Save rotated tokens so a restart keeps the session.
        hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                CONF_ACCESS_TOKEN: tokens.get("access_token"),
                CONF_REFRESH_TOKEN: tokens.get("refresh_token"),
            },
        )

    client.on_tokens_updated = _persist_tokens

    coordinator = LazuzCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = LazuzRuntimeData(client=client, coordinator=coordinator)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _async_register_services(hass)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: LazuzConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


def _first_client(hass: HomeAssistant) -> LazuzClient:
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state.recoverable and getattr(entry, "runtime_data", None):
            return entry.runtime_data.client
    raise HomeAssistantError("No configured Lazuz account is loaded")


def _async_register_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, "query_availability"):
        return

    async def _query_availability(call: ServiceCall) -> ServiceResponse:
        client = _first_client(hass)
        slots = await client.async_available_slots(
            call.data["club_id"],
            call.data["date"],
            call.data["duration"],
            call.data.get("court_type"),
        )
        return {"slots": slots}

    async def _cancel_reservation(call: ServiceCall) -> None:
        await _first_client(hass).async_cancel_reservation(call.data["res_id"])

    async def _open_door(call: ServiceCall) -> None:
        # PHYSICAL ACTION — opens a real club door.
        await _first_client(hass).async_open_door(
            call.data["club_id"], call.data.get("res_id")
        )

    async def _get_charging_url(call: ServiceCall) -> ServiceResponse:
        url = await _first_client(hass).async_get_charging_url(call.data.get("club_id", "15"))
        return {"result": url}

    async def _pay_reservation(call: ServiceCall) -> None:
        # MOVES MONEY — charges the saved payment method.
        await _first_client(hass).async_pay_reservation(
            call.data["res_id"], call.data.get("ticket_credit")
        )

    hass.services.async_register(
        DOMAIN, "query_availability", _query_availability,
        schema=vol.Schema({
            vol.Required("club_id"): cv.string,
            vol.Required("date"): cv.string,
            vol.Required("duration"): cv.string,
            vol.Optional("court_type"): cv.string,
        }),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN, "cancel_reservation", _cancel_reservation,
        schema=vol.Schema({vol.Required("res_id"): cv.string}),
    )
    hass.services.async_register(
        DOMAIN, "open_door", _open_door,
        schema=vol.Schema({vol.Required("club_id"): cv.string, vol.Optional("res_id"): cv.string}),
    )
    hass.services.async_register(
        DOMAIN, "get_charging_url", _get_charging_url,
        schema=vol.Schema({vol.Optional("club_id"): cv.string}),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN, "pay_reservation", _pay_reservation,
        schema=vol.Schema({vol.Required("res_id"): cv.string, vol.Optional("ticket_credit"): cv.string}),
    )
