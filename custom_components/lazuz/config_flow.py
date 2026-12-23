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
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import SelectSelector, SelectSelectorConfig, SelectSelectorMode

from .api import LazuzApiError, LazuzAuthError, LazuzClient, normalize_phone_il
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_BASE_URL,
    CONF_CLUB_ID,
    CONF_CODE,
    CONF_DEVICE_ID,
    CONF_LABEL,
    CONF_NAME,
    CONF_NOTIFY_SERVICE,
    CONF_PHONE,
    CONF_REFRESH_TOKEN,
    CONF_USER,
    DEFAULT_BASE,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

NOTIFY = "notify"


def _phones(hass: HomeAssistant) -> list[str]:
    """Phones with the companion app: the only targets that can show Confirm buttons."""
    return sorted(
        f"{NOTIFY}.{name}"
        for name in hass.services.async_services_for_domain(NOTIFY)
        if name.startswith("mobile_app_")
    )


def _notify_field(hass: HomeAssistant, current: str = "") -> dict[Any, Any]:
    """The form field for the phone that confirms this account's actions.

    Required as soon as there is a phone to choose. Without one, the account can
    still be added to see courts and reservations.
    """
    phones = _phones(hass)
    # Preselect only what is already set: with several phones, guessing could send
    # one person's confirmations to another.
    default = {"default": current} if current else {}
    marker = vol.Required if phones else vol.Optional
    return {
        marker(CONF_NOTIFY_SERVICE, **default): SelectSelector(SelectSelectorConfig(
            options=phones, custom_value=True, mode=SelectSelectorMode.DROPDOWN,
        ))
    }


def _check_notify(hass: HomeAssistant, value: Any) -> tuple[str, dict[str, str]]:
    """The service as ``notify.<name>``, and a form error when it cannot be used."""
    name = str(value or "").strip().removeprefix(f"{NOTIFY}.")
    if not name:
        return "", {CONF_NOTIFY_SERVICE: "notify_required"} if _phones(hass) else {}
    if not hass.services.has_service(NOTIFY, name):
        return f"{NOTIFY}.{name}", {CONF_NOTIFY_SERVICE: "notify_not_found"}
    return f"{NOTIFY}.{name}", {}


class LazuzConfigFlow(ConfigFlow, domain=DOMAIN):
    """Two-step SMS login: phone -> request SMS -> code -> verify. Supports reauth."""

    VERSION = 1

    def __init__(self) -> None:
        self._base_url: str = DEFAULT_BASE
        self._phone: str | None = None
        self._name: str | None = None
        self._device_id: str | None = None
        self._notify_service: str = ""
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
            _LOGGER.debug("signup-sms rejected (likely a bad phone number): %s", err)
            return {"base": "sms_request_failed"}
        except LazuzApiError as err:
            _LOGGER.warning("signup-sms failed (Lazuz server): %s", err)
            return {"base": "sms_request_failed"}
        except Exception:  # noqa: BLE001
            _LOGGER.exception("unexpected error requesting SMS")
            return {"base": "unknown"}
        return {}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            self._phone = normalize_phone_il(str(user_input[CONF_PHONE]))
            self._name = str(user_input.get(CONF_NAME, "")).strip()
            # Checked before the SMS goes out, so a mistake here does not cost a code.
            self._notify_service, errors = _check_notify(self.hass, user_input.get(CONF_NOTIFY_SERVICE))
            if not self._name:
                # The server splits user.name on verification, so it must be set.
                errors["base"] = "name_required"
            if not errors:
                self._device_id = self._device_id or uuid.uuid4().hex
                self._client = self._new_client()
                errors = await self._send_sms()
                if not errors:
                    return await self.async_step_sms()

        schema = vol.Schema({
            vol.Required(CONF_PHONE): str,
            vol.Required(CONF_NAME): str,
            **_notify_field(self.hass),
        })
        # Keep what was typed when the form comes back with an error.
        schema = self.add_suggested_values_to_schema(schema, user_input)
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
                _LOGGER.debug("verification rejected (wrong or expired code): %s", err)
                errors["base"] = "invalid_code"
            except LazuzApiError as err:
                _LOGGER.warning("verification failed (Lazuz server): %s", err)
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
                return self.async_create_entry(
                    title=f"Lazuz ({label or self._phone})", data=data,
                    options={CONF_NOTIFY_SERVICE: self._notify_service} if self._notify_service else {},
                )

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
    """Options: per-account label, preferred club id, and the confirmation notify service."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            notify, errors = _check_notify(self.hass, user_input.get(CONF_NOTIFY_SERVICE))
            if not errors:
                return self.async_create_entry(title="", data={**user_input, CONF_NOTIFY_SERVICE: notify})
        current_club = self.config_entry.options.get(CONF_CLUB_ID, "")
        current_label = (self.config_entry.options.get(CONF_LABEL)
                         or self.config_entry.data.get(CONF_LABEL) or "")
        current_notify = self.config_entry.options.get(CONF_NOTIFY_SERVICE, "")
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema({
                vol.Optional(CONF_LABEL, default=current_label): str,
                vol.Optional(CONF_CLUB_ID, default=current_club): str,
                **_notify_field(self.hass, current_notify),
            }),
            errors=errors,
        )
