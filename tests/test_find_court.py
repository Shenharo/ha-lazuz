"""Pure-logic tests for the find_court parsing helpers (no network, no HA setup).

These cover the availability/price normalisation and de-duplication that
find_court relies on, with fabricated payloads shaped like the real endpoints.
"""
from __future__ import annotations

from custom_components.lazuz._search import (
    _as_list,
    _availability_times,
    _club_price,
    _dedup_options,
    _slot_field,
)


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
