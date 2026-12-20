"""Config-flow tests (require pytest-homeassistant-custom-component). Fake values only."""
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResultType

from custom_components.lazuz.const import DOMAIN

FAKE_LOCAL = "0500000000"
FAKE_E164 = "+972500000000"


def _mock_client():
    client = AsyncMock()
    client.build_signup_user = lambda phone, name=None: {"phone": phone}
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
            result["flow_id"], {"base_url": "https://server.lazuz.co.il", "phone": FAKE_LOCAL}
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
            result["flow_id"], {"base_url": "https://server.lazuz.co.il", "phone": FAKE_LOCAL}
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "0000"})
        assert result["type"] == FlowResultType.FORM
        assert result["errors"]["base"] == "verify_failed"
