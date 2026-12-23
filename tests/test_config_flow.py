"""Config-flow tests (require pytest-homeassistant-custom-component). Fake values only."""
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service

from custom_components.lazuz.const import DOMAIN

FAKE_LOCAL = "0500000000"
FAKE_E164 = "+972500000000"


def _mock_client():
    client = AsyncMock()
    client.tokens = {"access_token": "AT", "refresh_token": "RT"}
    client.async_request_sms = AsyncMock(return_value={"ok": True})
    client.async_verify_sms = AsyncMock(return_value={"user": {"token": "AT", "refreshToken": "RT"}})
    return client


@pytest.mark.asyncio
async def test_user_flow_success(hass):
    with patch("custom_components.lazuz.config_flow.LazuzClient", return_value=_mock_client()):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
        assert result["type"] == FlowResultType.FORM
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"phone": FAKE_LOCAL, "name": "Test User"}
        )
        assert result["step_id"] == "sms"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "0000"})
        assert result["type"] == FlowResultType.CREATE_ENTRY
        assert result["data"]["phone"] == FAKE_E164
        assert result["data"]["access_token"] == "AT"
        assert result["data"]["device_id"]


@pytest.mark.asyncio
async def test_user_flow_bad_verify(hass):
    from custom_components.lazuz.api import LazuzApiError
    client = _mock_client()
    client.async_verify_sms = AsyncMock(side_effect=LazuzApiError("boom", 500))
    with patch("custom_components.lazuz.config_flow.LazuzClient", return_value=client):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"phone": FAKE_LOCAL, "name": "Test User"}
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "0000"})
        assert result["type"] == FlowResultType.FORM
        assert result["errors"]["base"] == "verify_failed"


PHONE = "notify.mobile_app_test_phone"


async def _submit(hass, **extra):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"phone": FAKE_LOCAL, "name": "Test User", **extra})


async def test_setup_stores_the_confirming_phone(hass):
    async_mock_service(hass, "notify", "mobile_app_test_phone")
    with (
        patch("custom_components.lazuz.config_flow.LazuzClient", return_value=_mock_client()),
        patch("custom_components.lazuz.async_setup_entry", return_value=True),
    ):
        result = await _submit(hass, notify_service=PHONE)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "0000"})
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["options"] == {"notify_service": PHONE}


async def test_setup_requires_a_phone_when_there_is_one(hass):
    async_mock_service(hass, "notify", "mobile_app_test_phone")
    client = _mock_client()
    with patch("custom_components.lazuz.config_flow.LazuzClient", return_value=client):
        with pytest.raises(InvalidData):
            await _submit(hass)
        blank = await _submit(hass, notify_service=" ")
        unknown = await _submit(hass, notify_service="notify.nobody")
    assert blank["errors"] == {"notify_service": "notify_required"}
    assert unknown["errors"] == {"notify_service": "notify_not_found"}
    client.async_request_sms.assert_not_called()


async def test_options_change_the_confirming_phone(hass):
    async_mock_service(hass, "notify", "mobile_app_test_phone")
    entry = MockConfigEntry(domain=DOMAIN, data={"label": "Test"})
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"label": "Test", "notify_service": "notify.nobody"})
    assert result["errors"] == {"notify_service": "notify_not_found"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"label": "Test", "notify_service": "mobile_app_test_phone"})
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.options["notify_service"] == PHONE
