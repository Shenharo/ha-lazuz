"""Pure-logic tests for defensive payload parsing."""
from datetime import datetime

from custom_components.lazuz._parse import (
    as_list,
    cancel_by_time,
    cancelation_hours,
    parse_dt,
    reservation_cancel_until,
    reservation_start,
)


def test_as_list_variants():
    assert as_list([{"a": 1}, "x", {"b": 2}]) == [{"a": 1}, {"b": 2}]
    assert as_list({"reservations": [{"a": 1}]}) == [{"a": 1}]
    assert as_list({"data": [{"a": 1}]}) == [{"a": 1}]
    assert as_list({"nope": 1}) == []
    assert as_list(42) == []


def test_reservation_cancel_until():
    assert reservation_cancel_until({"cancel_until": "2027-01-02T18:30:00"}) == datetime(2027, 1, 2, 18, 30)
    assert reservation_cancel_until({"cancelUntil": "2027-01-02T18:30:00"}) == datetime(2027, 1, 2, 18, 30)
    assert reservation_cancel_until({}) is None
    assert reservation_cancel_until({"cancel_until": ""}) is None


def test_cancelation_hours():
    assert cancelation_hours({"cancelation_time": 24}) == 24
    assert cancelation_hours({"settings": {"cancelation_time": 12}}) == 12
    # club-settings endpoint wraps the object under "results"
    assert cancelation_hours({"results": {"club_id": 1, "cancelation_time": 6}}) == 6
    assert cancelation_hours({"cancelationTime": 6}) == 6
    assert cancelation_hours({}) is None
    assert cancelation_hours({"cancelation_time": ""}) is None


def test_cancel_by_time():
    # 2 hours before an 18:00 slot -> 16:00 same day
    assert cancel_by_time("2026-12-26", "18:00", 2) == datetime(2026, 12, 26, 16, 0)
    assert cancel_by_time("2026-12-26", "18:00", None) is None
    assert cancel_by_time(None, "18:00", 2) is None


def test_parse_dt():
    assert parse_dt("2026-12-26T08:00:00") == datetime(2026, 12, 26, 8, 0)
    assert parse_dt("2026-12-26T08:00:00Z").year == 2026
    assert parse_dt(1797800000).year >= 2026
    assert parse_dt(1797800000000).year >= 2026
    assert parse_dt("not-a-date") is None
    assert parse_dt(None) is None


def test_reservation_start():
    assert reservation_start({"start": "2026-12-26T08:00:00"}) == datetime(2026, 12, 26, 8, 0)
    assert reservation_start({"startTime": "2026-12-26T09:00:00"}).hour == 9
    assert reservation_start({"irrelevant": 1}) is None
