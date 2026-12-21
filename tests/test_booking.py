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
from custom_components.lazuz.const import ACTION_CONFIRM, ACTION_DISMISS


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


# ---- build_reservation_payload -------------------------------------------
def test_build_payload_maps_and_falls_back():
    p = booking.build_reservation_payload({
        "club_id": "5", "court_id": "7", "court_type": "3",
        "date": "2026-12-26", "start_time": "20:00", "duration": "60", "price": "35",
    })
    assert p["club_id"] == "5"
    assert p["court_id"] == "7"
    assert p["start_time"] == "20:00"
    # date falls back to both start_date and end_date
    assert p["start_date"] == "2026-12-26"
    assert p["end_date"] == "2026-12-26"
    assert p["duration"] == "60"


def test_build_payload_duration_default():
    p = booking.build_reservation_payload({"club_id": "5"})
    assert p["duration"] == 60
    assert p["title"] == ""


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
    rid = out["request_id"]
    labels = {a["action"] for a in actions}
    assert f"{ACTION_CONFIRM}_{rid}" in labels
    assert f"{ACTION_DISMISS}_{rid}" in labels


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
    await mgr._on_action(SimpleNamespace(data={"action": f"{ACTION_CONFIRM}_{out['request_id']}"}))
    client.async_cancel_reservation.assert_awaited_once_with("R9")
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
    await mgr._on_action(SimpleNamespace(data={"action": f"{ACTION_DISMISS}_{out['request_id']}"}))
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
    res = await mgr.async_confirm(out["request_id"])
    assert res["dry_run"] is True and "would_send" in res
    client.async_create_reservation.assert_not_called()


@pytest.mark.asyncio
async def test_book_real_confirmed_posts_payload():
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
    await mgr.async_confirm(out["request_id"])
    client.async_create_reservation.assert_awaited_once()
    payload = client.async_create_reservation.call_args[0][0]
    assert payload["club_id"] == "5"
    assert payload["start_date"] == "2026-12-26"
    assert payload["start_time"] == "20:00"


@pytest.mark.asyncio
async def test_confirm_unknown_id_raises():
    mgr = booking.LazuzBookingManager(_FakeHass())
    with pytest.raises(HomeAssistantError):
        await mgr.async_confirm("does-not-exist")


@pytest.mark.asyncio
async def test_confirm_expired_raises_and_does_not_execute():
    hass = _FakeHass()
    client = _client()
    hass.set_entry("E1", client)
    mgr = booking.LazuzBookingManager(hass)
    out = await mgr.async_create_request(
        action="cancel", entry_id="E1", params={"res_id": "R9"},
        summary="c", dry_run=False, notify_service="notify.x",
    )
    mgr._pending[out["request_id"]].expires = time.time() - 1
    with pytest.raises(HomeAssistantError):
        await mgr.async_confirm(out["request_id"])
    client.async_cancel_reservation.assert_not_called()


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
    await mgr._on_action(SimpleNamespace(data={"action": f"{ACTION_CONFIRM}_{out['request_id']}"}))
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
