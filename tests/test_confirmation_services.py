"""Every service that moves money, cancels or opens a door only ASKS the owner.

Runs against an in-memory Home Assistant with a mocked client: nothing reaches Lazuz.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_mock_service,
)

from custom_components.lazuz.booking import get_manager
from custom_components.lazuz.button import LazuzOpenDoorButton
from custom_components.lazuz.const import DOMAIN
from custom_components.lazuz.diagnostics import async_get_config_entry_diagnostics
from custom_components.lazuz.services import async_register_services

RESERVATION = {
    "id": "77", "club_name": "Club A", "start_date": "2030-01-02",
    "start_time": "18:00:00", "price": 80,
}
PAYMENT = {"id": "P1", "name": "Test", "lName": "Player", "clubName": "Club A", "amount": 45}
ACTIONS = (
    "async_cancel_reservation", "async_pay_reservation", "async_open_door",
    "async_approve_payment_request", "async_reject_payment_request", "async_create_reservation",
)


@pytest.fixture
def lazuz(hass):
    client = AsyncMock()
    client.async_get_payment_requests.return_value = {"data": [PAYMENT]}
    entry = MockConfigEntry(
        domain=DOMAIN, title="Lazuz (Alpha)", data={"label": "Alpha", "phone": "+972500000011"},
        options={"notify_service": "notify.owner"},
    )
    entry.add_to_hass(hass)
    coordinator = SimpleNamespace(data={"reservations": [RESERVATION]}, entry=entry, club_id="5")
    entry.runtime_data = SimpleNamespace(client=client, coordinator=coordinator)
    async_register_services(hass)
    get_manager(hass).async_setup()
    yield SimpleNamespace(entry=entry, client=client, sent=async_mock_service(hass, "notify", "owner"))
    get_manager(hass).async_unload()


def _acted(client) -> list[str]:
    return [name for name in ACTIONS if getattr(client, name).await_count]


async def _tap_confirm(hass, lazuz) -> None:
    hass.bus.async_fire(
        "mobile_app_notification_action",
        {"action": lazuz.sent[-1].data["data"]["actions"][0]["action"]},
    )
    await hass.async_block_till_done()


@pytest.mark.parametrize(("service", "data", "method", "shown"), [
    ("cancel_reservation", {"res_id": "77"}, "async_cancel_reservation", ("Club A", "02/01", "80")),
    ("request_cancel", {"res_id": "77"}, "async_cancel_reservation", ("Club A", "02/01", "80")),
    ("pay_reservation", {"res_id": "77"}, "async_pay_reservation", ("Club A", "02/01", "80")),
    ("open_door", {"club_id": "5"}, "async_open_door", ("5",)),
    ("request_approve_payment", {"payment_request": "P1", "dry_run": False},
     "async_approve_payment_request", ("45", "Test Player", "Club A")),
    ("request_reject_payment", {"payment_id": "P1"},
     "async_reject_payment_request", ("45", "Test Player", "Club A")),
])
async def test_acts_only_after_the_owners_tap(hass, lazuz, service, data, method, shown):
    await hass.services.async_call(DOMAIN, service, data, blocking=True)
    assert _acted(lazuz.client) == []
    message = lazuz.sent[-1].data["message"]
    assert all(text in message for text in shown), message
    await _tap_confirm(hass, lazuz)
    assert _acted(lazuz.client) == [method]


async def test_no_service_confirms_a_request(hass, lazuz):
    assert not hass.services.has_service(DOMAIN, "confirm_request")


async def test_confirmation_cannot_be_redirected(hass, lazuz):
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN, "request_cancel", {"res_id": "77", "notify_target": "notify.other"}, blocking=True)
    assert lazuz.sent == []


async def test_unknown_payment_request_is_refused(hass, lazuz):
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN, "request_approve_payment", {"payment_request": "P2"}, blocking=True)
    assert lazuz.sent == []


async def test_booking_shows_the_club_id_and_price(hass, lazuz):
    await hass.services.async_call(
        DOMAIN, "request_book",
        {"club_id": "999", "club_name": "Club A", "date": "2030-01-02", "time": "18:00", "price": "900"},
        blocking=True)
    message = lazuz.sent[-1].data["message"]
    assert "999" in message and "900" in message


async def test_door_button_asks_first(hass, lazuz):
    button = LazuzOpenDoorButton(lazuz.entry.runtime_data.coordinator)
    button.hass = hass
    await button.async_press()
    assert _acted(lazuz.client) == []
    await _tap_confirm(hass, lazuz)
    assert _acted(lazuz.client) == ["async_open_door"]


async def test_diagnostics_hide_other_people(hass, lazuz):
    lazuz.entry.runtime_data.coordinator.data = {"partner_reservations": [
        {"id": 1, "booked_by_name": "SECRET", "partners": [{"firstName": "SECRET"}], "lName": "SECRET"}]}
    assert "SECRET" not in str(await async_get_config_entry_diagnostics(hass, lazuz.entry))
