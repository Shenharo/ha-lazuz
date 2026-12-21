"""Data update coordinator for Lazuz."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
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
    """Polls read-only Lazuz data (reservations, favorites, catalog, door state)."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: LazuzClient) -> None:
        super().__init__(hass, _LOGGER, name="lazuz", update_interval=UPDATE_INTERVAL)
        self.entry = entry
        self.client = client
        # Static catalog — the court-type list almost never changes, so fetch it
        # once and reuse it rather than hitting the server every poll.
        self._court_types: Any = None

    @property
    def club_id(self) -> Any:
        return self.entry.options.get(CONF_CLUB_ID) or self.entry.data.get(CONF_CLUB_ID)

    async def _async_update_data(self) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        start = (now - timedelta(days=RESERVATION_LOOKBACK_DAYS)).date().isoformat()
        end = (now + timedelta(days=RESERVATION_LOOKAHEAD_DAYS)).date().isoformat()
        data: dict[str, Any] = {
            "reservations": [], "favorites": [], "court_types": [],
            "can_open_door": None, "active_door": None,
        }
        # Proactive token renewal before expiry (mirrors the app's JWT timer).
        try:
            await self.client.async_ensure_valid_token()
        except LazuzAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except LazuzApiError as err:
            _LOGGER.debug("proactive refresh skipped: %s", err)

        try:
            data["reservations"] = await self.client.async_get_reservations(start, end)
            data["favorites"] = await self.client.async_get_favorites()
        except LazuzAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except LazuzApiError as err:
            raise UpdateFailed(f"fetch failed: {err}") from err

        if self._court_types is None:
            try:
                self._court_types = await self.client.async_court_types()
            except LazuzApiError as err:
                _LOGGER.debug("court-type catalog fetch failed: %s", err)
        data["court_types"] = self._court_types or []

        if self.club_id:
            try:
                data["can_open_door"] = await self.client.async_can_open_door(self.club_id)
                data["active_door"] = await self.client.async_get_active_door(now.date().isoformat())
            except LazuzApiError as err:
                _LOGGER.debug("door state fetch failed: %s", err)
        return data
