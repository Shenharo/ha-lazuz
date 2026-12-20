"""Coordinator tests (require pytest-homeassistant-custom-component)."""
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed

from custom_components.lazuz.api import LazuzAuthError
from custom_components.lazuz.coordinator import LazuzCoordinator


def _entry():
    e = MagicMock()
    e.options = {}
    e.data = {}
    return e


@pytest.mark.asyncio
async def test_update_populates(hass):
    client = AsyncMock()
    client.async_health = AsyncMock(return_value={"ok": 1})
    client.async_get_reservations = AsyncMock(return_value=[{"start": "2026-12-26T08:00:00"}])
    client.async_get_favorites = AsyncMock(return_value=[{"club_id": 15}])
    client.async_court_types = AsyncMock(return_value=[])
    coord = LazuzCoordinator(hass, _entry(), client)
    data = await coord._async_update_data()
    assert data["reservations"] and data["favorites"]


@pytest.mark.asyncio
async def test_update_auth_failure(hass):
    client = AsyncMock()
    client.async_health = AsyncMock(return_value=None)
    client.async_get_reservations = AsyncMock(side_effect=LazuzAuthError("401"))
    coord = LazuzCoordinator(hass, _entry(), client)
    with pytest.raises(ConfigEntryAuthFailed):
        await coord._async_update_data()
