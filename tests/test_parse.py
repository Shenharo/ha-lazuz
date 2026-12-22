"""Pure-logic tests for defensive payload parsing."""
from datetime import datetime

from custom_components.lazuz._parse import (
    as_list,
    cancel_by_time,
    cancelation_hours,
    parse_dt,
    parse_wallets,
    reservation_cancel_until,
    reservation_start,
    to_number,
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


def test_to_number_coerces_and_rejects():
    assert to_number(12) == 12.0
    assert to_number(12.5) == 12.5
    assert to_number("40") == 40.0
    assert to_number("1,234.5") == 1234.5
    assert to_number(0) == 0.0          # a zero balance is a real value
    assert to_number("") is None
    assert to_number("abc") is None
    assert to_number(None) is None
    assert to_number(True) is None      # bool is not a balance


def test_parse_wallets_results_wrapper():
    # The app's WalletModel: id, club_id, name, name_english, balance.
    payload = {"results": [
        {"id": 7, "club_id": 120, "name": "מועדון א", "name_english": "Club A", "balance": 80},
        {"id": 9, "club_id": 97, "name": "מועדון ב", "balance": "25.5"},
    ]}
    rows = parse_wallets(payload)
    assert len(rows) == 2
    assert rows[0] == {
        "wallet_id": 7, "club_id": 120, "club_name": "מועדון א",
        "balance": 80.0, "raw": payload["results"][0],
    }
    assert rows[1]["balance"] == 25.5
    assert rows[1]["club_name"] == "מועדון ב"


def test_parse_wallets_bare_list_and_zero_balance():
    rows = parse_wallets([{"id": 1, "club_id": 5, "balance": 0}])
    assert rows[0]["balance"] == 0.0        # preserved, not dropped to None
    assert rows[0]["wallet_id"] == 1


def test_parse_wallets_missing_balance_stays_none():
    rows = parse_wallets({"results": [{"id": 1, "club_id": 5, "name": "C"}]})
    assert rows[0]["balance"] is None       # absent != zero


def test_parse_wallets_empty_and_malformed():
    assert parse_wallets(None) == []
    assert parse_wallets({}) == []
    assert parse_wallets({"results": []}) == []
    assert parse_wallets({"nope": 1}) == []
    # non-dict rows are ignored by pick_list
    assert parse_wallets(["x", 3, {"id": 2, "balance": 10}]) == [
        {"wallet_id": 2, "club_id": None, "club_name": None, "balance": 10.0, "raw": {"id": 2, "balance": 10}}
    ]
