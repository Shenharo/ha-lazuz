"""Services live at the component level, independent of any config entry.

Runs against an in-memory Home Assistant (CI; the pytest-homeassistant harness
does not run under the local py3.13 shim). Nothing reaches Lazuz.
"""
from __future__ import annotations

import pytest

from homeassistant.exceptions import ServiceValidationError
from homeassistant.setup import async_setup_component

from custom_components.lazuz.const import DOMAIN
from custom_components.lazuz.services import SERVICES


async def test_async_setup_registers_services_without_any_entry(hass):
    # Component setup alone registers every service — no config entry needed.
    # This is what keeps them from vanishing during an entry reload or when an
    # entry's first refresh fails at startup.
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()
    for svc in SERVICES:
        assert hass.services.has_service(DOMAIN, svc), svc


async def test_account_service_without_entry_raises_validation_error(hass):
    # With the services present but no account loaded, an account-specific call
    # surfaces as a clean ServiceValidationError, not "service not found".
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "cancel_reservation", {"res_id": "1"}, blocking=True
        )
