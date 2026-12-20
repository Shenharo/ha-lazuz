"""Data update coordinator for Lazuz."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import LazuzApiError, LazuzAuthError, LazuzClient
from .const import (
    CONF_CLUB_ID,
    RESERVATION_LOOKAHEAD_DAYS,
    RESERVATION_LOOKBACK_DAYS,
    UPDATE_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)


class LazuzCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Polls read-only Lazuz data (reservations, door availability, health)."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: LazuzClient) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name="lazuz",
            update_interval=UPDATE_INTERVAL,
        )
        self.entry = entry
        self.client = client

    @property
    def club_id(self) -> Any:
        return self.entry.data.get(CONF_CLUB_ID) or self.entry.options.get(CONF_CLUB_ID)

    async def _async_update_data(self) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        start = (now - timedelta(days=RESERVATION_LOOKBACK_DAYS)).date().isoformat()
        end = (now + timedelta(days=RESERVATION_LOOKAHEAD_DAYS)).date().isoformat()
        data: dict[str, Any] = {"reservations": [], "can_open_door": None, "active_door": None}

        try:
            data["health"] = await self.client.async_health()
        except LazuzApiError as err:
            _LOGGER.debug("health check failed: %s", err)
            data["health"] = None

        try:
            data["reservations"] = await self.client.async_get_reservations(start, end)
        except LazuzAuthError as err:
            raise UpdateFailed(f"auth failed: {err}") from err
        except LazuzApiError as err:
            raise UpdateFailed(f"reservations fetch failed: {err}") from err

        club_id = self.club_id
        if club_id:
            try:
                data["can_open_door"] = await self.client.async_can_open_door(club_id)
                data["active_door"] = await self.client.async_get_active_door(now.date().isoformat())
            except LazuzApiError as err:
                _LOGGER.debug("door state fetch failed: %s", err)
        return data
