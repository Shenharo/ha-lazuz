"""Tests for account resolution (cross-account guard) and reservation merging.

Pure logic over fake config entries — no network, no real Home Assistant, no
real account. All names/phones are fake placeholders.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from homeassistant.exceptions import HomeAssistantError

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


def _entry(entry_id, *, name="", label="", phone="", title="", reservations=None):
    data = {CONF_NAME: name, CONF_LABEL: label, CONF_PHONE: phone}
    coordinator = SimpleNamespace(data={"reservations": reservations or []})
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


def test_unknown_account_raises():
    a = _entry("E1", name="Alpha", label="alpha")
    hass = _hass([a])
    with pytest.raises(HomeAssistantError):
        _resolve_entry(hass, "nobody", require_explicit=True)


def test_no_accounts_loaded_raises():
    hass = _hass([])
    with pytest.raises(HomeAssistantError):
        _resolve_entry(hass, None)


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
