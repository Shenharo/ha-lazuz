"""Pure-logic tests for the find_court parsing helpers (no network, no HA setup).

These cover the availability/price normalisation and de-duplication that
find_court relies on, with fabricated payloads shaped like the real endpoints.
"""
from __future__ import annotations

import pytest

from custom_components.lazuz._search import (
    _as_list,
    _availability_times,
    _club_price,
    _dedup_options,
    _slot_field,
    enrich_cancellation,
    search_city,
)


class _FakeClient:
    """Fakes the two calls search_city makes: /search then /clubs-by-ids."""

    def __init__(self, search_result, batch_result):
        self._search = search_result
        self._batch = batch_result
        self.terms: list[str] = []
        self.batched_ids: list[str] = []

    async def async_search_clubs(self, term):
        self.terms.append(term)
        return self._search

    async def async_clubs_by_ids(self, club_ids, date, duration, court_type=None, category=None):
        self.batched_ids.append(club_ids)
        return self._batch


def test_as_list_handles_list_and_wrapped():
    assert _as_list([{"a": 1}, "x", {"b": 2}]) == [{"a": 1}, {"b": 2}]
    assert _as_list({"clubs": [{"id": 1}]}) == [{"id": 1}]
    assert _as_list({"data": [{"id": 2}]}) == [{"id": 2}]
    assert _as_list({"nothing": 1}) == []
    assert _as_list(None) == []


def test_club_price_reads_rentprice_first():
    assert _club_price({"rentPrice": 60, "price": 999}) == 60
    assert _club_price({"price": 35}) == 35
    assert _club_price({"fullPrice": 40}) == 40
    assert _club_price({}) is None
    assert _club_price({"rentPrice": ""}) is None  # empty is not a price


def test_slot_field_picks_a_time():
    assert _slot_field({"time": "20:00"}) == "20:00"
    assert _slot_field({"start": "19:00"}) == "19:00"
    assert _slot_field({"startTime": "18:00"}) == "18:00"
    assert _slot_field({}) is None


def test_availability_times_from_courts_shape():
    # /club/availble-slots/: {"courts":[{"courtId":N,"availbleTimeSlot":["HH:MM:SS"]}]}
    payload = {"courts": [
        {"courtId": 7, "availbleTimeSlot": ["20:00:00", "21:00:00"]},
        {"courtId": 8, "availbleTimeSlot": ["18:00:00"]},
    ]}
    out = _availability_times(payload)
    assert {"time": "20:00", "court_id": 7, "price": None} in out
    assert {"time": "21:00", "court_id": 7, "price": None} in out
    assert {"time": "18:00", "court_id": 8, "price": None} in out
    assert len(out) == 3
    # times are trimmed to HH:MM
    assert all(len(o["time"]) == 5 for o in out)


def test_availability_times_from_flat_list():
    payload = {"availableSlots": [{"time": "09:00:00", "courtId": 3, "price": 50}]}
    out = _availability_times(payload)
    assert out == [{"time": "09:00", "court_id": 3, "price": 50}]


def test_dedup_options_prefers_real_court_id():
    options = [
        {"club_id": 1, "time": "20:00", "duration": "60", "court_id": None},
        {"club_id": 1, "time": "20:00", "duration": "60", "court_id": 7},
        {"club_id": 1, "time": "21:00", "duration": "60", "court_id": 0},
    ]
    out = _dedup_options(options)
    # the 20:00 duplicate collapses to the row carrying a real court_id
    by_time = {o["time"]: o for o in out}
    assert len(out) == 2
    assert by_time["20:00"]["court_id"] == 7
    assert "21:00" in by_time


@pytest.mark.asyncio
async def test_search_city_finds_clubs_by_term_then_batches_slots():
    # /client-app/search returns clubs by text; the clubs-by-ids batch returns
    # each club's available times (the app's two-call pattern).
    search = {"results": [{"id": 42, "name": "Gan Yavne Tennis"}]}
    batch = [{"id": 42, "name": "Gan Yavne Tennis", "rentPrice": 60,
              "courts": [{"courtId": 7, "availbleTimeSlot": ["20:00:00", "21:00:00"]}]}]
    client = _FakeClient(search, batch)
    clubs_found, options, errors = await search_city(
        client, "גן יבנה", court_type=3, category=1, date="2026-12-21",
        duration="60", time_from="17:00", time_to=None, check_nearest=15)
    assert client.terms == ["גן יבנה"]       # one text call
    assert client.batched_ids == ["42"]      # one batch call, the app's pattern
    assert errors == []
    assert {o["time"] for o in options} == {"20:00", "21:00"}
    assert all(o["club_id"] == 42 and o["price"] == 60 for o in options)
    assert clubs_found[0]["slot_count"] == 2


@pytest.mark.asyncio
async def test_search_city_attaches_cancellation_policy():
    # The club object carries cancelation_time (hours); each option gets a
    # computed cancel-by moment (slot start minus those hours).
    search = {"results": [{"id": 9, "name": "C"}]}
    batch = [{"id": 9, "cancelation_time": 2,
              "courts": [{"courtId": 1, "availbleTimeSlot": ["18:00:00"]}]}]
    clubs_found, options, _ = await search_city(
        _FakeClient(search, batch), "x", court_type=3, category=1,
        date="2026-12-26", duration="60", time_from=None, time_to=None, check_nearest=15)
    assert options[0]["cancelation_hours"] == 2
    assert options[0]["cancel_by"] == "2026-12-26 16:00"
    assert clubs_found[0]["cancelation_hours"] == 2


class _SettingsClient:
    """Fakes per-club booking-settings lookups for enrich_cancellation."""

    def __init__(self, hours_by_club):
        self._hours = hours_by_club
        self.looked_up: list = []

    async def async_booking_settings(self, club_id):
        self.looked_up.append(club_id)
        h = self._hours.get(club_id)
        return {"cancelation_time": h} if h is not None else {}


@pytest.mark.asyncio
async def test_enrich_cancellation_fills_only_clubs_with_slots():
    options = [
        {"club_id": 1, "time": "18:00", "cancel_by": None, "cancelation_hours": None},
        {"club_id": 1, "time": "19:00", "cancel_by": None, "cancelation_hours": None},
        {"club_id": 2, "time": "20:00", "cancel_by": None, "cancelation_hours": None},
    ]
    clubs_found = [{"club_id": 1}, {"club_id": 2}, {"club_id": 3}]  # 3 has no slots
    client = _SettingsClient({1: 3, 2: 24})
    await enrich_cancellation(client, options, clubs_found, "2026-12-26")
    # only clubs that appear in options are looked up (distinct), never club 3
    assert sorted(client.looked_up) == [1, 2]
    assert options[0]["cancelation_hours"] == 3
    assert options[0]["cancel_by"] == "2026-12-26 15:00"   # 18:00 minus 3h
    assert options[2]["cancelation_hours"] == 24
    assert options[2]["cancel_by"] == "2026-12-25 20:00"   # 20:00 minus 24h
    assert clubs_found[0]["cancelation_hours"] == 3


@pytest.mark.asyncio
async def test_search_city_respects_time_window():
    search = {"results": [{"id": 1, "name": "C"}]}
    batch = [{"id": 1, "courts": [{"courtId": 2, "availbleTimeSlot": ["16:00:00", "20:00:00"]}]}]
    _, options, _ = await search_city(
        _FakeClient(search, batch), "x", court_type=3, category=1, date="d",
        duration="60", time_from="17:00", time_to=None, check_nearest=15)
    assert [o["time"] for o in options] == ["20:00"]  # 16:00 filtered out


@pytest.mark.asyncio
async def test_search_city_no_matches_returns_empty():
    client = _FakeClient({"results": []}, [])
    clubs_found, options, errors = await search_city(
        client, "nowhere", court_type=None, category=None, date="d",
        duration="60", time_from=None, time_to=None, check_nearest=15)
    assert clubs_found == [] and options == [] and errors == []
    assert client.batched_ids == []  # no clubs -> no batch call
