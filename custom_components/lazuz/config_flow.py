"""Config flow for Lazuz (phone / SMS auth)."""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
    ConfigEntry,
)
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import LazuzApiError, LazuzAuthError, LazuzClient
from .const import (
    BASE_PROD,
    BASE_STAGING,
    CONF_ACCESS_TOKEN,
    CONF_BASE_URL,
    CONF_CLUB_ID,
    CONF_CODE,
    CONF_PHONE,
    CONF_REFRESH_TOKEN,
    DEFAULT_BASE,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

BASE_CHOICES = {BASE_PROD: "Production (server.lazuz.co.il)", BASE_STAGING: "Staging (server-dev.lazuz.co.il)"}


class LazuzConfigFlow(ConfigFlow, domain=DOMAIN):
    """Two-step SMS login: phone -> request SMS -> enter code -> verify."""

    VERSION = 1

    def __init__(self) -> None:
        self._base_url: str = DEFAULT_BASE
        self._phone: str | None = None
        self._client: LazuzClient | None = None

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            self._base_url = user_input[CONF_BASE_URL]
            self._phone = str(user_input[CONF_PHONE]).strip()
            self._client = LazuzClient(async_get_clientsession(self.hass), self._base_url)
            try:
                # NOTE: this sends a real SMS to the phone number.
                await self._client.async_request_sms(self._phone)
            except (LazuzApiError, LazuzAuthError) as err:
                _LOGGER.error("signup-sms failed: %s", err)
                errors["base"] = "sms_request_failed"
            except Exception:  # noqa: BLE001
                _LOGGER.exception("unexpected error requesting SMS")
                errors["base"] = "unknown"
            if not errors:
                return await self.async_step_sms()

        schema = vol.Schema(
            {
                vol.Required(CONF_BASE_URL, default=DEFAULT_BASE): vol.In(BASE_CHOICES),
                vol.Required(CONF_PHONE): str,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_sms(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None and self._client and self._phone:
            code = str(user_input[CONF_CODE]).strip()
            try:
                await self._client.async_verify_sms(self._phone, code)
            except LazuzAuthError as err:
                _LOGGER.error("verification-sms rejected: %s", err)
                errors["base"] = "invalid_code"
            except LazuzApiError as err:
                _LOGGER.error("verification-sms failed: %s", err)
                errors["base"] = "verify_failed"
            except Exception:  # noqa: BLE001
                _LOGGER.exception("unexpected error verifying SMS")
                errors["base"] = "unknown"
            else:
                tokens = self._client.tokens
                await self.async_set_unique_id(self._phone)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=f"Lazuz ({self._phone})",
                    data={
                        CONF_BASE_URL: self._base_url,
                        CONF_PHONE: self._phone,
                        CONF_ACCESS_TOKEN: tokens["access_token"],
                        CONF_REFRESH_TOKEN: tokens["refresh_token"],
                    },
                )

        return self.async_show_form(
            step_id="sms", data_schema=vol.Schema({vol.Required(CONF_CODE): str}), errors=errors
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return LazuzOptionsFlow()


class LazuzOptionsFlow(OptionsFlow):
    """Options: set the preferred club id (enables the door entities)."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)
        current = self.config_entry.options.get(CONF_CLUB_ID, "")
        schema = vol.Schema({vol.Optional(CONF_CLUB_ID, default=current): str})
        return self.async_show_form(step_id="init", data_schema=schema)
