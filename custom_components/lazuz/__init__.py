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
    CONF_DEVICE_ID,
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
    _async_register_services(hass)
    return True


async def _async_reload(hass: HomeAssistant, entry: LazuzConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: LazuzConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if not hass.config_entries.async_loaded_entries(DOMAIN):
        for svc in ("find_court", "query_availability", "cancel_reservation",
                    "open_door", "get_charging_url", "pay_reservation"):
            if hass.services.has_service(DOMAIN, svc):
                hass.services.async_remove(DOMAIN, svc)
    return unloaded


def _first_runtime(hass: HomeAssistant) -> LazuzRuntimeData:
    for entry in hass.config_entries.async_entries(DOMAIN):
        if getattr(entry, "runtime_data", None):
            return entry.runtime_data
    raise HomeAssistantError("No configured Lazuz account is loaded")


def _as_list(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for k in ("data", "items", "result", "results", "clubs", "favorites"):
            if isinstance(payload.get(k), list):
                return [x for x in payload[k] if isinstance(x, dict)]
    return []


def _resolve_court_type(coordinator: LazuzCoordinator, sport: str | None) -> Any:
    """Map a sport name (e.g. 'tennis'/'טניס') to the server's court_type id."""
    if not sport:
        return None
    sport_l = sport.strip().lower()
    for ct in _as_list(coordinator.data.get("court_types")):
        for key in ("title", "name", "title_en", "title_he", "en", "he"):
            val = ct.get(key)
            if isinstance(val, str) and val.strip().lower() == sport_l:
                return ct.get("id", ct.get("court_type", ct.get("_id")))
    return sport  # pass through; server may accept the raw value


def _favorite_club_ids(coordinator: LazuzCoordinator) -> list[Any]:
    ids: list[Any] = []
    for fav in _as_list(coordinator.data.get("favorites")):
        cid = fav.get("club_id") or fav.get("clubId") or fav.get("id") or fav.get("_id")
        if cid is not None:
            ids.append(cid)
    return ids


def _async_register_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, "find_court"):
        return

    async def _find_court(call: ServiceCall) -> ServiceResponse:
        rt = _first_runtime(hass)
        client, coordinator = rt.client, rt.coordinator
        sport = call.data.get("sport")
        date = call.data["date"]
        duration = str(call.data.get("duration", 60))
        time_from = call.data.get("time_from")
        time_to = call.data.get("time_to")
        court_type = _resolve_court_type(coordinator, sport)
        club_ids = [call.data["club_id"]] if call.data.get("club_id") else _favorite_club_ids(coordinator)

        options: list[dict[str, Any]] = []
        errors: list[str] = []
        for cid in club_ids or []:
            try:
                slots = await client.async_available_slots(cid, date, duration, court_type, from_time=time_from)
            except Exception as err:  # noqa: BLE001
                errors.append(f"club {cid}: {err}")
                continue
            for slot in _as_list(slots) or (slots if isinstance(slots, list) else []):
                t = slot.get("time") or slot.get("from") or slot.get("start") or slot.get("hour")
                if time_from and isinstance(t, str) and t < time_from:
                    continue
                if time_to and isinstance(t, str) and t > time_to:
                    continue
                options.append({
                    "club_id": cid,
                    "court_type": court_type,
                    "time": t,
                    "duration": duration,
                    "price": slot.get("price"),
                    "raw": slot,
                })
        return {
            "query": {"sport": sport, "court_type": court_type, "date": date,
                      "time_from": time_from, "time_to": time_to, "duration": duration,
                      "clubs_searched": club_ids},
            "count": len(options),
            "options": options,
            "errors": errors,
        }

    async def _query_availability(call: ServiceCall) -> ServiceResponse:
        rt = _first_runtime(hass)
        slots = await rt.client.async_available_slots(
            call.data["club_id"], call.data["date"], str(call.data.get("duration", 60)),
            call.data.get("court_type"),
        )
        return {"slots": slots}

    async def _cancel_reservation(call: ServiceCall) -> None:
        await _first_runtime(hass).client.async_cancel_reservation(call.data["res_id"])

    async def _open_door(call: ServiceCall) -> None:
        await _first_runtime(hass).client.async_open_door(call.data["club_id"], call.data.get("res_id"))

    async def _get_charging_url(call: ServiceCall) -> ServiceResponse:
        url = await _first_runtime(hass).client.async_get_charging_url(call.data.get("club_id", "15"))
        return {"result": url}

    async def _pay_reservation(call: ServiceCall) -> None:
        await _first_runtime(hass).client.async_pay_reservation(call.data["res_id"], call.data.get("ticket_credit"))

    reg = hass.services.async_register
    reg(DOMAIN, "find_court", _find_court, schema=vol.Schema({
        vol.Optional("sport"): cv.string,
        vol.Required("date"): cv.string,
        vol.Optional("time_from"): cv.string,
        vol.Optional("time_to"): cv.string,
        vol.Optional("duration"): cv.string,
        vol.Optional("club_id"): cv.string,
    }), supports_response=SupportsResponse.ONLY)
    reg(DOMAIN, "query_availability", _query_availability, schema=vol.Schema({
        vol.Required("club_id"): cv.string, vol.Required("date"): cv.string,
        vol.Optional("duration"): cv.string, vol.Optional("court_type"): cv.string,
    }), supports_response=SupportsResponse.ONLY)
    reg(DOMAIN, "cancel_reservation", _cancel_reservation,
        schema=vol.Schema({vol.Required("res_id"): cv.string}))
    reg(DOMAIN, "open_door", _open_door,
        schema=vol.Schema({vol.Required("club_id"): cv.string, vol.Optional("res_id"): cv.string}))
    reg(DOMAIN, "get_charging_url", _get_charging_url,
        schema=vol.Schema({vol.Optional("club_id"): cv.string}), supports_response=SupportsResponse.ONLY)
    reg(DOMAIN, "pay_reservation", _pay_reservation,
        schema=vol.Schema({vol.Required("res_id"): cv.string, vol.Optional("ticket_credit"): cv.string}))
