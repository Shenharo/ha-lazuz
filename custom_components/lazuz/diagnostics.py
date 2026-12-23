"""Diagnostics for Lazuz (tokens and phone redacted)."""
from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import LazuzConfigEntry
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_LABEL,
    CONF_NAME,
    CONF_NOTIFY_SERVICE,
    CONF_PHONE,
    CONF_REFRESH_TOKEN,
    CONF_USER,
)

TO_REDACT = {
    CONF_ACCESS_TOKEN, CONF_REFRESH_TOKEN, CONF_PHONE, CONF_USER, CONF_NAME,
    "token", "refreshToken", "phone", "name", "email", "device_id",
    "x-session-id", "x-current-token", "Authorization",
    # Other people's details inside reservation rows, and what names the household.
    "booked_by_name", "partners", "partner", "users", "mobile", "phoneNumber",
    "phone_number", "address", "firstName", "first_name", "lastName", "last_name",
    "lName", "fullName", "full_name", CONF_LABEL, CONF_NOTIFY_SERVICE,
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: LazuzConfigEntry
) -> dict[str, Any]:
    coordinator = entry.runtime_data.coordinator
    return {
        "entry_data": async_redact_data(dict(entry.data), TO_REDACT),
        "options": async_redact_data(dict(entry.options), TO_REDACT),
        "data": async_redact_data(coordinator.data or {}, TO_REDACT),
    }
