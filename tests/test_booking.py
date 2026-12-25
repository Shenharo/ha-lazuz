"""Tests for the confirmation-gated booking/cancel flow (no network, no real HA).

Everything is mocked: no Lazuz API call, no reservation, no notification leaves
the test. All ids/values are fake placeholders.
"""
from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from homeassistant.exceptions import HomeAssistantError

from custom_components.lazuz import booking
from custom_components.lazuz.api import LazuzApiError
from custom_components.lazuz.const import ACTION_CONFIRM, ACTION_DISMISS, CONF_USER


class _FakeHass:
    """Minimal hass stand-in for the booking manager."""

    def __init__(self) -> None:
        self.bus = MagicMock()
        self.bus.async_listen = MagicMock(return_value=MagicMock())
        self.services = MagicMock()
        self.services.async_call = AsyncMock()
        self._entries: dict[str, object] = {}
        self.config_entries = SimpleNamespace(
            async_get_entry=lambda eid: self._entries.get(eid)
        )
        self.data: dict = {}

    def set_entry(self, entry_id: str, client: object) -> None:
        self._entries[entry_id] = SimpleNamespace(
            runtime_data=SimpleNamespace(client=client)
        )


@pytest.fixture(autouse=True)
def _no_timer(monkeypatch):
    """Replace async_call_later with a no-op returning an unsub callback."""
    monkeypatch.setattr(booking, "async_call_later", lambda *a, **k: MagicMock())
    yield


def _client() -> SimpleNamespace:
    return SimpleNamespace(
        async_cancel_reservation=AsyncMock(return_value={"cancelled": True}),
        async_create_reservation=AsyncMock(return_value={"created": True}),
    )


def _token(mgr: booking.LazuzBookingManager, out: dict) -> str:
    """The confirmation token, which only the notification carries."""
    return mgr._pending[out["request_id"]].confirm_token


async def _tap(mgr: booking.LazuzBookingManager, out: dict, action: str = ACTION_CONFIRM) -> None:
    """The owner's tap on the notification."""
    await mgr._on_action(SimpleNamespace(data={"action": f"{action}_{_token(mgr, out)}"}))


# ---- build_reservation_payload (nested shape, verified vs the app) -------
def test_build_payload_is_nested_with_four_top_keys():
    p = booking.build_reservation_payload({
        "club_id": "5", "court_id": "7", "court_type": "3",
        "date": "2026-12-26", "start_time": "20:00", "duration": "60", "price": "35",
    })
    # outer body is {reservation, ticketCredit, chargingDetails, partners}
    assert set(p) == {"reservation", "ticketCredit", "chargingDetails", "partners"}
    r = p["reservation"]
    assert r["club_id"] == "5"
    assert r["court_id"] == "7"
    assert r["start_time"] == "20:00"
    # date falls back to both start_date and end_date
    assert r["start_date"] == "2026-12-26"
    assert r["end_date"] == "2026-12-26"
    assert r["duration"] == "60"
    # solo-booking defaults
    assert r["partners"] == [] and p["partners"] == []
    assert r["partner_m"] is False
    assert r["splitPayment"] is False
    assert p["ticketCredit"] is None and p["chargingDetails"] is None
    # notMemberForce omitted unless set
    assert "notMemberForce" not in r


def test_build_payload_client_id_falls_back_to_user_id_and_notmemberforce():
    p = booking.build_reservation_payload({"club_id": "5", "user_id": 42, "notMemberForce": True})
    r = p["reservation"]
    assert r["client_id"] == 42
    assert r["created_by_user"] == 42
    assert r["duration"] == 60
    assert r["title"] == ""
    assert r["notMemberForce"] is True


def test_missing_for_real_booking_lists_absent_values():
    missing = booking._missing_for_real_booking({"club_id": "5"})
    assert "chargingTypeId" in missing and "client_id" in missing and "price" in missing
    # a complete set reports nothing missing
    full = {k: "x" for k in booking.REQUIRED_FOR_REAL_BOOKING}
    assert booking._missing_for_real_booking(full) == []


# ---- request creation + notification -------------------------------------
@pytest.mark.asyncio
async def test_request_requires_notify_service():
    mgr = booking.LazuzBookingManager(_FakeHass())
    with pytest.raises(HomeAssistantError):
        await mgr.async_create_request(
            action="book", entry_id="E1", params={}, summary="s",
            dry_run=True, notify_service=None,
        )


@pytest.mark.asyncio
async def test_request_fires_confirm_and_dismiss_actions():
    hass = _FakeHass()
    mgr = booking.LazuzBookingManager(hass)
    out = await mgr.async_create_request(
        action="book", entry_id="E1",
        params={"club_id": "5", "date": "2026-12-26", "start_time": "20:00"},
        summary="book?", dry_run=True, notify_service="notify.mobile_app_phone",
    )
    assert out["status"] == "awaiting_confirmation"
    assert out["dry_run"] is True
    assert mgr.pending_count == 1
    domain, service, payload = hass.services.async_call.call_args[0][:3]
    assert domain == "notify"
    assert service == "mobile_app_phone"  # "notify." prefix stripped
    actions = payload["data"]["actions"]
    token = _token(mgr, out)
    labels = {a["action"] for a in actions}
    assert labels == {f"{ACTION_CONFIRM}_{token}", f"{ACTION_DISMISS}_{token}"}
    # Whoever made the request must not be able to confirm it.
    assert token not in str(out)


# ---- confirm / dismiss / expiry via the event path -----------------------
@pytest.mark.asyncio
async def test_phone_confirm_executes_cancel_on_its_own_account():
    hass = _FakeHass()
    client = _client()
    hass.set_entry("E1", client)
    other = _client()
    hass.set_entry("E2", other)
    mgr = booking.LazuzBookingManager(hass)
    out = await mgr.async_create_request(
        action="cancel", entry_id="E1", params={"res_id": "R9"},
        summary="cancel?", dry_run=False, notify_service="notify.x",
    )
    await _tap(mgr, out)
    client.async_cancel_reservation.assert_awaited_once_with("R9", True)
    # the OTHER account's token is never touched
    other.async_cancel_reservation.assert_not_called()
    assert mgr.pending_count == 0


@pytest.mark.asyncio
async def test_dismiss_executes_nothing():
    hass = _FakeHass()
    client = _client()
    hass.set_entry("E1", client)
    mgr = booking.LazuzBookingManager(hass)
    out = await mgr.async_create_request(
        action="cancel", entry_id="E1", params={"res_id": "R9"},
        summary="cancel?", dry_run=False, notify_service="notify.x",
    )
    await _tap(mgr, out, ACTION_DISMISS)
    client.async_cancel_reservation.assert_not_called()
    assert mgr.pending_count == 0


@pytest.mark.asyncio
async def test_unrelated_action_event_ignored():
    hass = _FakeHass()
    client = _client()
    hass.set_entry("E1", client)
    mgr = booking.LazuzBookingManager(hass)
    out = await mgr.async_create_request(
        action="cancel", entry_id="E1", params={"res_id": "R9"},
        summary="c", dry_run=False, notify_service="notify.x",
    )
    await mgr._on_action(SimpleNamespace(data={"action": "SOME_OTHER_APP_ACTION"}))
    assert mgr.pending_count == 1  # still pending, nothing consumed
    client.async_cancel_reservation.assert_not_called()


@pytest.mark.asyncio
async def test_book_dry_run_confirmed_posts_nothing():
    hass = _FakeHass()
    client = _client()
    hass.set_entry("E1", client)
    mgr = booking.LazuzBookingManager(hass)
    out = await mgr.async_create_request(
        action="book", entry_id="E1",
        params={"club_id": "5", "court_id": "7", "date": "2026-12-26", "start_time": "20:00"},
        summary="book?", dry_run=True, notify_service="notify.x",
    )
    await _tap(mgr, out)
    assert mgr.pending_count == 0
    client.async_create_reservation.assert_not_called()


@pytest.mark.asyncio
async def test_book_real_incomplete_is_refused_not_sent():
    # A non-dry-run booking with runtime values missing must NOT be sent.
    hass = _FakeHass()
    client = _client()
    hass.set_entry("E1", client)
    mgr = booking.LazuzBookingManager(hass)
    out = await mgr.async_create_request(
        action="book", entry_id="E1",
        params={"club_id": "5", "court_id": "7", "court_type": "3",
                "date": "2026-12-26", "start_time": "20:00", "duration": "60"},
        summary="book?", dry_run=False, notify_service="notify.x",
    )
    with pytest.raises(HomeAssistantError):
        await _tap(mgr, out)
    client.async_create_reservation.assert_not_called()


@pytest.mark.asyncio
async def test_book_real_complete_posts_nested_payload():
    hass = _FakeHass()
    client = _client()
    hass.set_entry("E1", client)
    mgr = booking.LazuzBookingManager(hass)
    params = {
        "title": "Tennis", "club_id": "5", "court_id": "7", "court_type": "3",
        "user_id": 42, "date": "2026-12-26", "start_time": "20:00",
        "end_date": "2026-12-26", "end_time": "21:00", "duration": "60",
        "chargingTypeId": "1", "booking_type": "regular", "gameType": "single", "price": "35",
    }
    out = await mgr.async_create_request(
        action="book", entry_id="E1", params=params,
        summary="book?", dry_run=False, notify_service="notify.x",
    )
    await _tap(mgr, out)
    client.async_create_reservation.assert_awaited_once()
    body = client.async_create_reservation.call_args[0][0]
    assert set(body) == {"reservation", "ticketCredit", "chargingDetails", "partners"}
    assert body["reservation"]["club_id"] == "5"
    assert body["reservation"]["client_id"] == 42
    assert body["reservation"]["start_date"] == "2026-12-26"


@pytest.mark.asyncio
async def test_request_id_does_not_confirm():
    """The id the caller gets back is not a key to the action."""
    hass = _FakeHass()
    client = _client()
    hass.set_entry("E1", client)
    mgr = booking.LazuzBookingManager(hass)
    out = await mgr.async_create_request(
        action="cancel", entry_id="E1", params={"res_id": "R9"},
        summary="c", dry_run=False, notify_service="notify.x",
    )
    await mgr._on_action(SimpleNamespace(data={"action": f"{ACTION_CONFIRM}_{out['request_id']}"}))
    client.async_cancel_reservation.assert_not_called()
    assert mgr.pending_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("action", "params"), [
    ("cancel", {"res_id": "R9"}), ("pay", {"res_id": "R9"}), ("open_door", {"club_id": "5"}),
    ("approve_payment", {"payment_request": "P1"}), ("reject_payment", {"payment_id": "P1"}),
    ("book", {"club_id": "5"}),
])
async def test_dry_run_never_acts(action, params):
    hass = _FakeHass()
    client = AsyncMock()
    hass.set_entry("E1", client)
    mgr = booking.LazuzBookingManager(hass)
    out = await mgr.async_create_request(
        action=action, entry_id="E1", params=params,
        summary="s", dry_run=True, notify_service="notify.x",
    )
    assert "ניסיון" in hass.services.async_call.call_args[0][2]["message"]
    await _tap(mgr, out)
    assert client.mock_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("action", "params", "method", "args"), [
    ("pay", {"res_id": "R9", "ticket_credit": None}, "async_pay_reservation", ("R9", None)),
    ("open_door", {"club_id": "5", "res_id": None}, "async_open_door", ("5", None)),
])
async def test_pay_and_door_run_only_after_the_tap(action, params, method, args):
    hass = _FakeHass()
    client = AsyncMock()
    hass.set_entry("E1", client)
    mgr = booking.LazuzBookingManager(hass)
    out = await mgr.async_create_request(
        action=action, entry_id="E1", params=params,
        summary="s", dry_run=False, notify_service="notify.x",
    )
    assert client.mock_calls == []
    await _tap(mgr, out)
    getattr(client, method).assert_awaited_once_with(*args)


def test_confirmation_goes_only_to_the_configured_service():
    entry = SimpleNamespace(options={"notify_service": "notify.owner"})
    assert booking.confirmation_service(entry) == "notify.owner"
    assert booking.confirmation_service(entry, "owner") == "notify.owner"
    with pytest.raises(HomeAssistantError):
        booking.confirmation_service(entry, "notify.someone_else")
    # Not configured: the caller's choice is not a substitute.
    assert booking.confirmation_service(SimpleNamespace(options={}), "notify.x") is None


@pytest.mark.asyncio
async def test_expired_event_confirm_does_not_execute():
    hass = _FakeHass()
    client = _client()
    hass.set_entry("E1", client)
    mgr = booking.LazuzBookingManager(hass)
    out = await mgr.async_create_request(
        action="cancel", entry_id="E1", params={"res_id": "R9"},
        summary="c", dry_run=False, notify_service="notify.x",
    )
    mgr._pending[out["request_id"]].expires = time.time() - 1
    await _tap(mgr, out)
    client.async_cancel_reservation.assert_not_called()
    assert mgr.pending_count == 0


@pytest.mark.asyncio
async def test_execute_skips_when_account_unloaded():
    hass = _FakeHass()  # no entry registered
    mgr = booking.LazuzBookingManager(hass)
    req = booking.PendingAction(
        request_id="x", action="cancel", entry_id="GONE",
        params={"res_id": "R9"}, summary="c", dry_run=False, expires=time.time() + 60,
    )
    assert await mgr.async_execute(req) is None  # no crash


def test_get_manager_is_singleton_per_hass():
    hass = _FakeHass()
    a = booking.get_manager(hass)
    b = booking.get_manager(hass)
    assert a is b


# ---- enrichment helpers (prepare_booking) --------------------------------
def test_plus_minutes():
    assert booking._plus_minutes("20:00", 60) == "21:00"
    assert booking._plus_minutes("20:30", "90") == "22:00"
    assert booking._plus_minutes("bad", 60) is None


def test_pick_court_id_matches_start_time():
    slots = {"courts": [
        {"courtId": 1, "availbleTimeSlot": ["18:00:00", "19:00:00"]},
        {"courtId": 2, "availbleTimeSlot": ["20:00:00", "21:00:00"]},
    ]}
    assert booking._pick_court_id(slots, "20:00") == 2
    assert booking._pick_court_id(slots, "08:00") is None


def test_extract_price_prefers_price_then_fullprice_and_nested():
    assert booking._extract_price({"price": 35, "fullPrice": 40}) == 35
    assert booking._extract_price({"fullPrice": 40}) == 40
    assert booking._extract_price({"data": {"price": 50}}) == 50
    assert booking._extract_price({}) is None


def test_charging_default_only_autopicks_a_single_option():
    one = {"paymentOptions": [{"chargingTypeId": 7, "is_paid_reservation": False}]}
    assert booking._charging_default(one) == (7, False)
    many = {"paymentOptions": [{"chargingTypeId": 7}, {"chargingTypeId": 9}]}
    assert booking._charging_default(many) == (None, None)
    assert booking._charging_default({}) == (None, None)


def _entry_with_client(user_id=99, slots=None, settings=None, price_resp=None):
    client = SimpleNamespace(
        async_available_slots=AsyncMock(
            return_value=slots or {"courts": [{"courtId": 501, "availbleTimeSlot": ["20:00:00", "21:00:00"]}]}),
        async_booking_settings=AsyncMock(
            return_value=settings or {"paymentOptions": [{"chargingTypeId": 7, "is_paid_reservation": False}]}),
        async_club_settings=AsyncMock(return_value={"cancelation_time": 24}),
        async_get_payment_options=AsyncMock(return_value={"data": {"creditCard": True}}),
        async_check_price=AsyncMock(return_value=price_resp or {"price": 35, "fullPrice": 40}),
    )
    return SimpleNamespace(
        data={CONF_USER: {"user_id": user_id}},
        runtime_data=SimpleNamespace(client=client),
    )


@pytest.mark.asyncio
async def test_prepare_booking_fills_runtime_values_and_satisfies_guard():
    entry = _entry_with_client()
    params = {"club_id": "136", "court_type": "3", "date": "2026-12-22",
              "start_time": "20:00", "duration": "60",
              "booking_type": "regular", "gameType": "single"}
    p = await booking.prepare_booking(entry, params)
    assert p["client_id"] == 99 and p["created_by_user"] == 99
    assert p["court_id"] == 501
    assert p["start_date"] == "2026-12-22" and p["end_date"] == "2026-12-22"
    assert p["end_time"] == "21:00"
    # How to pay is the owner's choice, never filled in for them.
    assert "chargingTypeId" not in p
    assert p["cancelation_hours"] == 24
    assert p["price"] == 35
    assert booking._missing_for_real_booking(p) == ["chargingTypeId"]


@pytest.mark.asyncio
async def test_prepare_booking_is_soft_on_api_errors():
    client = SimpleNamespace(
        async_available_slots=AsyncMock(side_effect=LazuzApiError("x")),
        async_booking_settings=AsyncMock(side_effect=LazuzApiError("x")),
        async_club_settings=AsyncMock(side_effect=LazuzApiError("x")),
        async_get_payment_options=AsyncMock(side_effect=LazuzApiError("x")),
        async_check_price=AsyncMock(side_effect=LazuzApiError("x")),
    )
    entry = SimpleNamespace(data={CONF_USER: {"user_id": 5}},
                            runtime_data=SimpleNamespace(client=client))
    params = {"club_id": "1", "court_type": "3", "date": "2026-12-22",
              "start_time": "20:00", "duration": "60"}
    p = await booking.prepare_booking(entry, params)  # must not raise
    assert p["client_id"] == 5 and p["end_time"] == "21:00"
    # unresolved values keep a real booking blocked
    assert booking._missing_for_real_booking(p)


@pytest.mark.asyncio
async def test_prepare_booking_overrides_supplied_price_with_check_price():
    # A caller's price (e.g. a dashboard's indicative number) must never win over
    # the real per-account price: the confirmation has to show what this account
    # actually pays. check-price returns 35; the passed 999 is discarded.
    entry = _entry_with_client(price_resp={"price": 35})
    params = {"club_id": "136", "court_type": "3", "date": "2026-12-22",
              "start_time": "20:00", "duration": "60", "price": "999"}
    p = await booking.prepare_booking(entry, params)
    assert p["price"] == 35


@pytest.mark.asyncio
async def test_prepare_booking_drops_supplied_price_when_check_price_fails():
    # If the real price can't be fetched, show no price rather than a possibly
    # wrong supplied one — the confirmation then says the price is unknown.
    client = SimpleNamespace(
        async_available_slots=AsyncMock(
            return_value={"courts": [{"courtId": 501, "availbleTimeSlot": ["20:00:00"]}]}),
        async_booking_settings=AsyncMock(return_value={}),
        async_club_settings=AsyncMock(return_value={"cancelation_time": 3}),
        async_get_payment_options=AsyncMock(return_value={"data": {}}),
        async_check_price=AsyncMock(side_effect=LazuzApiError("x")),
    )
    entry = SimpleNamespace(data={CONF_USER: {"user_id": 7}},
                            runtime_data=SimpleNamespace(client=client))
    params = {"club_id": "136", "court_type": "3", "date": "2026-12-22",
              "start_time": "20:00", "duration": "60", "price": "60"}
    p = await booking.prepare_booking(entry, params)
    assert p["price"] is None


@pytest.mark.asyncio
async def test_attach_prices_per_club_fills_null_price_once_per_club():
    # One check-price call per club that has no price; the result is applied to
    # all that club's slots. A club that already has a price is left untouched.
    client = SimpleNamespace(async_check_price=AsyncMock(return_value={"price": 10}))
    entry = SimpleNamespace(data={CONF_USER: {"user_id": 99}},
                            runtime_data=SimpleNamespace(client=client))
    options = [
        {"club_id": "136", "court_id": 632, "court_type": 3, "time": "10:00", "duration": "60", "price": None},
        {"club_id": "136", "court_id": 632, "court_type": 3, "time": "11:00", "duration": "60", "price": None},
        {"club_id": "270", "court_id": 1880, "court_type": 9, "time": "12:00", "duration": "60", "price": 198},
    ]
    await booking.attach_prices_per_club(entry, options, "2026-12-26")
    assert all(o["price"] == 10 for o in options if o["club_id"] == "136")
    assert [o for o in options if o["club_id"] == "270"][0]["price"] == 198
    assert client.async_check_price.await_count == 1  # 136 only; 270 already priced


@pytest.mark.asyncio
async def test_attach_prices_leaves_none_when_check_price_fails():
    # No price comes back -> the slots keep None (shown as nothing, no stand-in).
    client = SimpleNamespace(async_check_price=AsyncMock(side_effect=LazuzApiError("x")))
    entry = SimpleNamespace(data={CONF_USER: {"user_id": 99}},
                            runtime_data=SimpleNamespace(client=client))
    options = [{"club_id": "136", "court_id": 632, "court_type": 3,
                "time": "10:00", "duration": "60", "price": None}]
    await booking.attach_prices_per_club(entry, options, "2026-12-26")
    assert options[0]["price"] is None


@pytest.mark.asyncio
async def test_price_for_slot_none_without_a_time():
    client = SimpleNamespace(async_check_price=AsyncMock(return_value={"price": 10}))
    entry = SimpleNamespace(data={CONF_USER: {"user_id": 5}},
                            runtime_data=SimpleNamespace(client=client))
    assert await booking.price_for_slot(entry, {"club_id": "136"}, "2026-12-26") is None
    assert client.async_check_price.await_count == 0  # no time -> no call
