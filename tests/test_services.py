"""Tests for account resolution (cross-account guard) and reservation merging.

Pure logic over fake config entries — no network, no real Home Assistant, no
real account. All names/phones are fake placeholders.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.lazuz._resolve import (
    _account_labels,
    _collect_reservations,
    _resolve_entry,
    _resolve_runtime,
)
from custom_components.lazuz.const import (
    CONF_LABEL,
    CONF_NAME,
    CONF_PHONE,
    DOMAIN,
)


def _entry(entry_id, *, name="", label="", phone="", title="", reservations=None,
           partner_reservations=None):
    data = {CONF_NAME: name, CONF_LABEL: label, CONF_PHONE: phone}
    coordinator = SimpleNamespace(data={
        "reservations": reservations or [],
        "partner_reservations": partner_reservations or [],
    })
    return SimpleNamespace(
        entry_id=entry_id,
        title=title or f"Lazuz ({label or name})",
        data=data,
        options={},
        runtime_data=SimpleNamespace(coordinator=coordinator, client=object()),
    )


def _hass(entries):
    return SimpleNamespace(
        config_entries=SimpleNamespace(async_entries=lambda domain: list(entries))
    )


# ---- single account: no explicit account needed --------------------------
def test_single_account_resolves_without_account_arg():
    e = _entry("E1", name="Alpha One", label="alpha")
    hass = _hass([e])
    assert _resolve_entry(hass, None, require_explicit=True) is e
    assert _resolve_runtime(hass, None, require_explicit=True) is e.runtime_data


# ---- the guard: 2+ accounts + account-specific action => must be explicit --
def test_two_accounts_require_explicit_raises_without_account():
    a = _entry("E1", name="Alpha One", label="alpha")
    b = _entry("E2", name="Beta Two", label="beta")
    hass = _hass([a, b])
    with pytest.raises(HomeAssistantError) as err:
        _resolve_entry(hass, None, require_explicit=True)
    msg = str(err.value)
    assert "alpha" in msg and "beta" in msg  # tells the user which to pick


def test_two_accounts_public_lookup_defaults_to_first():
    # require_explicit=False is the availability path: any token is fine.
    a = _entry("E1", name="Alpha One", label="alpha")
    b = _entry("E2", name="Beta Two", label="beta")
    hass = _hass([a, b])
    assert _resolve_entry(hass, None, require_explicit=False) is a


# ---- explicit selection matches the right account only -------------------
def test_match_by_first_name():
    a = _entry("E1", name="Alpha One", label="alpha")
    b = _entry("E2", name="Beta Two", label="beta")
    hass = _hass([a, b])
    assert _resolve_entry(hass, "beta", require_explicit=True) is b
    assert _resolve_entry(hass, "Beta", require_explicit=True) is b  # case-insensitive


def test_match_by_phone_last_digits():
    a = _entry("E1", name="Alpha", label="alpha", phone="+972500000011")
    b = _entry("E2", name="Beta", label="beta", phone="+972500000099")
    hass = _hass([a, b])
    assert _resolve_entry(hass, "0099", require_explicit=True) is b


@pytest.mark.parametrize("short", ["9", "99", "099"])
def test_too_few_phone_digits_match_nobody(short):
    a = _entry("E1", name="Alpha", label="alpha", phone="+972500000011")
    b = _entry("E2", name="Beta", label="beta", phone="+972500000099")
    with pytest.raises(HomeAssistantError):
        _resolve_entry(_hass([a, b]), short, require_explicit=True)


def test_ambiguous_account_is_refused():
    a = _entry("E1", name="Alpha One", phone="+972500000099")
    b = _entry("E2", name="Alpha Two", phone="+972510000099")
    hass = _hass([a, b])
    for wanted in ("alpha", "0099"):
        with pytest.raises(HomeAssistantError, match="more than one"):
            _resolve_entry(hass, wanted, require_explicit=True)


def test_unknown_account_raises():
    a = _entry("E1", name="Alpha", label="alpha")
    hass = _hass([a])
    with pytest.raises(HomeAssistantError):
        _resolve_entry(hass, "nobody", require_explicit=True)


def test_no_accounts_loaded_raises():
    hass = _hass([])
    with pytest.raises(HomeAssistantError):
        _resolve_entry(hass, None)


def test_no_accounts_loaded_raises_service_validation_error():
    # Services now live at the component level and always exist, so a call made
    # while no entry is loaded must surface as a clean ServiceValidationError
    # (shown to the user), not the old "service not found" from the reload gap.
    hass = _hass([])
    with pytest.raises(ServiceValidationError):
        _resolve_entry(hass, None, require_explicit=True)


def test_account_labels_lists_all():
    a = _entry("E1", name="Alpha One", label="alpha")
    b = _entry("E2", name="Beta Two", label="beta")
    assert _account_labels([a, b]) == "alpha, beta"


# ---- reservation merge: both accounts, each row owner-tagged --------------
def _iso(dt):
    return dt.isoformat()


def test_collect_reservations_tags_owner_and_sorts():
    now = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    soon = _iso(now + timedelta(hours=5))
    later = _iso(now + timedelta(days=2))
    a = _entry("E1", label="alpha", reservations=[{"start": later, "clubName": "Club A"}])
    b = _entry("E2", label="beta", reservations=[{"start": soon, "clubName": "Club B"}])
    rows = _collect_reservations([a, b], now)
    assert len(rows) == 2
    # sorted by start: beta's (sooner) first
    assert rows[0]["account"] == "beta"
    assert rows[1]["account"] == "alpha"
    # every row knows whose it is
    assert {r["account"] for r in rows} == {"alpha", "beta"}
    assert rows[0]["title"] == "Club B"


def test_collect_reservations_filters_past_by_default():
    now = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    past = _iso(now - timedelta(days=1))
    future = _iso(now + timedelta(days=1))
    a = _entry("E1", label="alpha", reservations=[
        {"start": past, "clubName": "Old"},
        {"start": future, "clubName": "New"},
    ])
    rows = _collect_reservations([a], now)
    assert [r["title"] for r in rows] == ["New"]
    # include_past surfaces both
    rows_all = _collect_reservations([a], now, include_past=True)
    assert len(rows_all) == 2


def test_collect_reservations_carries_cancel_deadline():
    now = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    start = _iso(now + timedelta(days=1))
    open_until = _iso(now + timedelta(hours=2))   # still cancellable
    passed = _iso(now - timedelta(hours=1))        # window passed
    a = _entry("E1", label="alpha", reservations=[
        {"id": 1, "start": start, "clubName": "Open", "cancel_until": open_until},
        {"id": 2, "start": start, "clubName": "Closed", "cancel_until": passed},
        {"id": 3, "start": start, "clubName": "Unknown"},  # no cancel_until
    ])
    rows = {r["title"]: r for r in _collect_reservations([a], now)}
    assert rows["Open"]["cancellable"] is True
    assert rows["Open"]["cancel_until"] is not None
    assert rows["Closed"]["cancellable"] is False
    assert rows["Unknown"]["cancellable"] is None
    assert rows["Unknown"]["cancel_until"] is None


def test_reservation_deadline_lookup_by_id():
    from custom_components.lazuz._resolve import _reservation_deadline
    when = datetime(2027, 1, 2, 18, 30, tzinfo=timezone.utc)
    a = _entry("E1", label="alpha", reservations=[
        {"id": 42, "cancel_until": _iso(when)},
        {"id": 7, "cancel_until": _iso(when + timedelta(hours=1))},
    ])
    assert _reservation_deadline(a, "42") == when          # string id matches int id
    assert _reservation_deadline(a, "999") is None          # unknown reservation


# ---- wallet balance merge (collect_wallets) ------------------------------
import pytest  # noqa: E402

from custom_components.lazuz._resolve import collect_wallets  # noqa: E402
from custom_components.lazuz.api import LazuzApiError  # noqa: E402


class _WalletClient:
    """Fakes the one call collect_wallets makes per account: async_get_wallets."""

    def __init__(self, result=None, *, error=None):
        self._result = result
        self._error = error
        self.calls = 0

    async def async_get_wallets(self):
        self.calls += 1
        if self._error is not None:
            raise self._error
        return self._result


def _wallet_entry(entry_id, *, name="", label="", client=None):
    data = {CONF_NAME: name, CONF_LABEL: label, CONF_PHONE: ""}
    return SimpleNamespace(
        entry_id=entry_id,
        title=f"Lazuz ({label or name})",
        data=data,
        options={},
        runtime_data=SimpleNamespace(client=client, coordinator=SimpleNamespace(data={})),
    )


@pytest.mark.asyncio
async def test_collect_wallets_merges_and_labels_by_owner():
    a = _wallet_entry("E1", name="Alpha One", label="alpha",
                      client=_WalletClient({"results": [{"id": 1, "club_id": 120, "name": "Club A", "balance": 80}]}))
    b = _wallet_entry("E2", name="Beta Two", label="beta",
                      client=_WalletClient({"results": [{"id": 2, "club_id": 97, "name": "Club B", "balance": "25.5"}]}))
    out = await collect_wallets([a, b])
    assert out["count"] == 2
    assert out["errors"] == []
    # each row carries the owner label; each account read with its own client
    assert a.runtime_data.client.calls == 1 and b.runtime_data.client.calls == 1
    by_account = {r["account"]: r for r in out["wallets"]}
    assert by_account["alpha"]["club_id"] == 120 and by_account["alpha"]["balance"] == 80.0
    assert by_account["beta"]["balance"] == 25.5
    assert {"account", "account_entry_id", "wallet_id", "club_id", "club_name", "balance", "raw"} <= set(out["wallets"][0])


@pytest.mark.asyncio
async def test_collect_wallets_one_account_fails_others_survive():
    a = _wallet_entry("E1", name="Alpha", label="alpha",
                      client=_WalletClient({"results": [{"id": 1, "club_id": 5, "balance": 10}]}))
    b = _wallet_entry("E2", name="Beta", label="beta",
                      client=_WalletClient(error=LazuzApiError("boom", status=500)))
    out = await collect_wallets([a, b])
    assert out["count"] == 1                     # alpha still returned
    assert out["wallets"][0]["account"] == "alpha"
    assert len(out["errors"]) == 1 and "beta" in out["errors"][0]


@pytest.mark.asyncio
async def test_collect_wallets_empty_account_list():
    out = await collect_wallets([])
    assert out == {"count": 0, "wallets": [], "errors": []}


# ---- partner bookings merged into the reservations list ------------------

def test_collect_reservations_includes_partner_with_booker_name():
    now = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    mine = _iso(now + timedelta(days=2))
    theirs = _iso(now + timedelta(hours=3))
    a = _entry(
        "E1", label="daniela",
        reservations=[{"id": 1, "start": mine, "clubName": "My court"}],
        partner_reservations=[{
            "id": 99, "start": theirs, "clubName": "Friend court",
            "is_partner": True, "booked_by_name": "Dana Levi",
        }],
    )
    rows = {r["raw"].get("id"): r for r in _collect_reservations([a], now)}
    assert rows[1]["is_partner"] is False and rows[1]["booked_by"] is None
    assert rows[99]["is_partner"] is True and rows[99]["booked_by"] == "Dana Levi"
    assert rows[99]["account"] == "daniela"  # still shows under her


def test_collect_reservations_dedupes_partner_against_owned():
    now = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    start = _iso(now + timedelta(days=1))
    # the same booking appears in both lists (the account created it and is also
    # listed as a participant); the owned copy wins and it is not double-counted.
    a = _entry(
        "E1", label="daniela",
        reservations=[{"id": 7, "start": start, "clubName": "Court"}],
        partner_reservations=[{
            "id": 7, "start": start, "clubName": "Court",
            "is_partner": True, "booked_by_name": "Someone",
        }],
    )
    rows = _collect_reservations([a], now)
    assert len(rows) == 1
    assert rows[0]["is_partner"] is False  # kept the owned copy


def test_collect_reservations_partner_booked_by_none_when_name_unresolved():
    now = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    start = _iso(now + timedelta(days=1))
    a = _entry("E1", label="daniela", partner_reservations=[
        {"id": 5, "start": start, "clubName": "Court"},  # no booked_by_name
    ])
    rows = _collect_reservations([a], now)
    assert len(rows) == 1
    assert rows[0]["is_partner"] is True
    assert rows[0]["booked_by"] is None
