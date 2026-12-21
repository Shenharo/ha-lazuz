"""Config flow for Lazuz (phone / SMS auth, with reauth)."""
from __future__ import annotations

import logging
import uuid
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

from .api import LazuzApiError, LazuzAuthError, LazuzClient, normalize_phone_il
from .const import (
    BASE_PROD,
    BASE_STAGING,
    CONF_ACCESS_TOKEN,
    CONF_BASE_URL,
    CONF_CLUB_ID,
    CONF_CODE,
    CONF_DEVICE_ID,
    CONF_LABEL,
    CONF_NAME,
    CONF_PHONE,
    CONF_REFRESH_TOKEN,
    CONF_USER,
    DEFAULT_BASE,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

BASE_CHOICES = {
    BASE_PROD: "Production (server.lazuz.co.il)",
    BASE_STAGING: "Staging (server-dev.lazuz.co.il)",
}


class LazuzConfigFlow(ConfigFlow, domain=DOMAIN):
    """Two-step SMS login: phone -> request SMS -> code -> verify. Supports reauth."""

    VERSION = 1

    def __init__(self) -> None:
        self._base_url: str = DEFAULT_BASE
        self._phone: str | None = None
        self._name: str | None = None
        self._device_id: str | None = None
        self._client: LazuzClient | None = None
        self._reauth_entry: ConfigEntry | None = None

    def _new_client(self) -> LazuzClient:
        return LazuzClient(async_get_clientsession(self.hass), self._base_url, device_id=self._device_id)

    async def _send_sms(self) -> dict[str, str]:
        """Trigger the SMS. Returns {} on success or {'base': error} on failure."""
        assert self._client and self._phone
        try:
            await self._client.async_request_sms(self._phone, self._name or "")
        except LazuzAuthError as err:
            _LOGGER.error("signup-sms rejected: %s", err)
            return {"base": "sms_request_failed"}
        except LazuzApiError as err:
            _LOGGER.error("signup-sms failed: %s", err)
            return {"base": "sms_request_failed"}
        except Exception:  # noqa: BLE001
            _LOGGER.exception("unexpected error requesting SMS")
            return {"base": "unknown"}
        return {}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            self._base_url = user_input[CONF_BASE_URL]
            self._phone = normalize_phone_il(str(user_input[CONF_PHONE]))
            self._name = str(user_input.get(CONF_NAME, "")).strip()
            if not self._name:
                # The server splits user.name on verification, so it must be set.
                errors["base"] = "name_required"
            else:
                self._device_id = self._device_id or uuid.uuid4().hex
                self._client = self._new_client()
                errors = await self._send_sms()
                if not errors:
                    return await self.async_step_sms()

        schema = vol.Schema({
            vol.Required(CONF_BASE_URL, default=DEFAULT_BASE): vol.In(BASE_CHOICES),
            vol.Required(CONF_PHONE): str,
            vol.Required(CONF_NAME): str,
        })
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_sms(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None and self._client and self._phone:
            code = str(user_input[CONF_CODE]).strip()
            try:
                resp = await self._client.async_verify_sms(
                    self._phone, code, self._name or ""
                )
            except LazuzAuthError as err:
                _LOGGER.error("verification rejected: %s", err)
                errors["base"] = "invalid_code"
            except LazuzApiError as err:
                _LOGGER.error("verification failed: %s", err)
                errors["base"] = "verify_failed"
            except Exception:  # noqa: BLE001
                _LOGGER.exception("unexpected error verifying SMS")
                errors["base"] = "unknown"
            else:
                tokens = self._client.tokens
                echoed_user = resp.get("user") if isinstance(resp, dict) else None
                label = (self._name or "").split()[0] if self._name else ""
                data = {
                    CONF_BASE_URL: self._base_url,
                    CONF_PHONE: self._phone,
                    CONF_NAME: self._name,
                    CONF_LABEL: label,
                    CONF_DEVICE_ID: self._device_id,
                    CONF_ACCESS_TOKEN: tokens["access_token"],
                    CONF_REFRESH_TOKEN: tokens["refresh_token"],
                    CONF_USER: echoed_user,
                }
                if self._reauth_entry:
                    return self.async_update_reload_and_abort(
                        self._reauth_entry, data={**self._reauth_entry.data, **data}
                    )
                await self.async_set_unique_id(self._phone)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title=f"Lazuz ({label or self._phone})", data=data)

        return self.async_show_form(
            step_id="sms", data_schema=vol.Schema({vol.Required(CONF_CODE): str}), errors=errors
        )

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        self._reauth_entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        assert self._reauth_entry
        errors: dict[str, str] = {}
        if user_input is not None:
            self._base_url = self._reauth_entry.data[CONF_BASE_URL]
            self._phone = self._reauth_entry.data[CONF_PHONE]
            self._name = self._reauth_entry.data.get(CONF_NAME)
            self._device_id = self._reauth_entry.data.get(CONF_DEVICE_ID) or uuid.uuid4().hex
            self._client = self._new_client()
            errors = await self._send_sms()
            if not errors:
                return await self.async_step_sms()
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({}),
            description_placeholders={"phone": self._reauth_entry.data.get(CONF_PHONE, "")},
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return LazuzOptionsFlow()


class LazuzOptionsFlow(OptionsFlow):
    """Options: per-account display label, and a preferred club id (door entities)."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)
        current_club = self.config_entry.options.get(CONF_CLUB_ID, "")
        current_label = (self.config_entry.options.get(CONF_LABEL)
                         or self.config_entry.data.get(CONF_LABEL) or "")
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema({
                vol.Optional(CONF_LABEL, default=current_label): str,
                vol.Optional(CONF_CLUB_ID, default=current_club): str,
            }),
        )
