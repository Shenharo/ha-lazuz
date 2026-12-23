"""Pure-logic tests for defensive payload parsing."""
from datetime import datetime

from custom_components.lazuz._parse import (
    LAZUZ_TZ,
    active_reservations,
    as_list,
    cancel_by_time,
    cancelation_hours,
    envelope_rows,
    has_payload_data,
    safe_shape,
    standby_entries,
    without_private,
    parse_dt,
    parse_users,
    parse_wallets,
    partner_rows,
    payment_requests,
    reservation_booker_id,
    reservation_cancel_until,
    reservation_end,
    reservation_start,
    reservation_title,
    to_number,
    user_display_name,
    without_contact_details,
)


def test_as_list_variants():
    assert as_list([{"a": 1}, "x", {"b": 2}]) == [{"a": 1}, {"b": 2}]
    assert as_list({"reservations": [{"a": 1}]}) == [{"a": 1}]
    assert as_list({"data": [{"a": 1}]}) == [{"a": 1}]
    assert as_list({"nope": 1}) == []
    assert as_list(42) == []


def test_partner_rows_unwraps_envelope():
    # The live partner endpoint wraps rows in {status, data, errorCode, message}.
    env = {"status": True, "errorCode": None, "message": "",
           "data": {"reservations": [{"id": 1}, {"id": 2}]}}
    assert partner_rows(env) == [{"id": 1}, {"id": 2}]


def test_partner_rows_data_is_bare_list():
    assert partner_rows({"status": True, "data": [{"id": 9}]}) == [{"id": 9}]


def test_partner_rows_data_date_keyed_is_flattened():
    env = {"status": True, "data": {"2026-12-23": [{"id": 1}], "2026-12-27": [{"id": 2}, {"id": 3}]}}
    ids = sorted(r["id"] for r in partner_rows(env))
    assert ids == [1, 2, 3]


def test_partner_rows_bare_list_and_empty():
    # Owned-style bare list still works; empties never raise.
    assert partner_rows([{"id": 5}]) == [{"id": 5}]
    assert partner_rows({"status": False, "data": {}}) == []
    assert partner_rows({"status": True, "data": {"reservations": []}}) == []
    assert partner_rows(None) == []


def test_envelope_rows_is_the_shared_unwrap():
    # partner_rows is an alias of the generic envelope_rows.
    assert envelope_rows is partner_rows
    assert envelope_rows({"status": True, "data": {"items": [{"a": 1}]}}) == [{"a": 1}]


def test_safe_shape_and_has_payload_data():
    assert safe_shape({"status": True, "data": [1, 2]}) == {"status": "bool", "data": "list[2]"}
    assert safe_shape([{}, {}]) == "list[2]"
    assert safe_shape(7) == "int"
    assert has_payload_data({"status": True, "data": {"reservations": [{"id": 1}]}}) is True
    assert has_payload_data({"status": True, "data": {"reservations": []}}) is False
    assert has_payload_data([]) is False
    assert has_payload_data([{"id": 1}]) is True


def test_without_private_drops_phone_email_keeps_name():
    r = {"name": "דנה", "phone": "+972500000000", "email": "x@y.com", "paid": True}
    assert without_private(r) == {"name": "דנה", "paid": True}


def test_standby_entries_envelope_and_fields():
    # Real shape, from services/standby.dart: {status, data: [Standby...]} where
    # data is the list itself; each row is Standby.fromJson with these exact keys
    # (models/standby.dart Standby.fromJson): id, user_id, club_id, court_id,
    # court_type, date, start_time, end_time.
    env = {"status": True, "data": [
        {"id": 77, "user_id": 700, "club_id": 136, "court_id": 632,
         "court_type": 1, "date": "2026-12-24", "start_time": "18:00:00",
         "end_time": "19:00:00"},
    ]}
    rows = standby_entries(env)
    assert len(rows) == 1
    row = rows[0]
    assert row["standby_id"] == 77
    assert row["club_id"] == 136
    assert row["date"] == "2026-12-24"
    assert row["start_time"] == "18:00:00"
    assert row["end_time"] == "19:00:00"
    assert row["court_type"] == 1
    assert row["raw"]["court_id"] == 632 and row["raw"]["user_id"] == 700
    assert standby_entries({"status": True, "data": []}) == []
    assert standby_entries(None) == []


def test_payment_requests_model_fields_and_pii_scrub():
    # Real shape (GET /client-app/user/subscription/payment/approve): {status,
    # data:[PaymentRequestModel]} (models/payment_request.dart). name + lName is
    # the player; phone/address must never be kept.
    env = {"status": True, "data": [
        {"id": 55, "resId": 700123, "club_id": 136, "clubName": "Test Club",
         "resTitle": "Court 1", "name": "Testy", "lName": "Tester", "price": 25,
         "singlePrice": 25, "numberOfPayment": 1, "status": "pending",
         "phone": "+972500000000", "address": "somewhere", "email": "x@y.com"},
    ]}
    rows = payment_requests(env)
    assert len(rows) == 1
    r = rows[0]
    assert r["request_id"] == 55
    assert r["res_id"] == 700123
    assert r["club_id"] == 136
    assert r["club_name"] == "Test Club"
    assert r["title"] == "Court 1"
    assert r["player"] == "Testy Tester"
    assert r["amount"] == 25.0
    assert r["installments"] == 1
    assert r["status"] == "pending"
    # PII must be scrubbed from raw.
    for k in ("phone", "address", "email"):
        assert k not in r["raw"]
    assert payment_requests({"status": True, "data": []}) == []
    assert payment_requests(None) == []


def test_reservation_cancel_until():
    assert reservation_cancel_until({"cancel_until": "2027-01-02T18:30:00"}) == datetime(2027, 1, 2, 18, 30, tzinfo=LAZUZ_TZ)
    assert reservation_cancel_until({"cancelUntil": "2027-01-02T18:30:00"}) == datetime(2027, 1, 2, 18, 30, tzinfo=LAZUZ_TZ)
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
    assert reservation_start({"start": "2026-12-26T08:00:00"}) == datetime(2026, 12, 26, 8, 0, tzinfo=LAZUZ_TZ)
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


# Shape of a live /users/reservations row; every value here is a placeholder.
LIVE_ROW = {
    "id": 1, "club_id": 2, "court_id": 3, "cTitle": " Court 1 ",
    "start_date": "2027-01-02", "end_date": "2027-01-02",
    "start_time": "18:30:00", "end_time": "19:30:00",
    "cancel_until": "2027-01-02T10:30:00.000Z", "canceled": None,
    "name": "Test", "email": "test@example.com", "phone": "+972500000000",
}


def test_live_row_split_date_and_time():
    assert reservation_start(LIVE_ROW) == datetime(2027, 1, 2, 18, 30, tzinfo=LAZUZ_TZ)
    assert reservation_end(LIVE_ROW) == datetime(2027, 1, 2, 19, 30, tzinfo=LAZUZ_TZ)
    # 18:30 in Israel winter time is 16:30 UTC
    assert reservation_start(LIVE_ROW).utcoffset().total_seconds() == 2 * 3600


def test_live_row_summer_time():
    start = reservation_start({"start_date": "2027-07-02", "start_time": "18:30:00"})
    assert start.utcoffset().total_seconds() == 3 * 3600


def test_live_row_date_as_full_timestamp():
    row = {"start_date": "2027-01-02T00:00:00.000Z", "start_time": "18:30:00"}
    assert reservation_start(row) == datetime(2027, 1, 2, 18, 30, tzinfo=LAZUZ_TZ)


def test_malformed_split_time_is_none():
    assert reservation_start({"start_date": "2027-01-02", "start_time": "soon"}) is None
    assert reservation_start({"start_date": "2027-01-02", "start_time": None}) is None


def test_reservation_end_past_midnight():
    row = {**LIVE_ROW, "start_time": "23:00:00", "end_time": "00:00:00"}
    assert reservation_end(row) == datetime(2027, 1, 3, 0, 0, tzinfo=LAZUZ_TZ)


def test_cancel_until_z_suffix_is_israel_time():
    # 8-hour window before an 18:30 court
    assert reservation_cancel_until(LIVE_ROW) == datetime(2027, 1, 2, 10, 30, tzinfo=LAZUZ_TZ)


def test_title_is_the_court_not_the_owner():
    assert reservation_title(LIVE_ROW) == "Court 1"
    assert reservation_title({}) == "Reservation"


def test_active_reservations_drops_cancelled():
    assert active_reservations([LIVE_ROW, {**LIVE_ROW, "canceled": 1}]) == [LIVE_ROW]


def test_without_contact_details():
    clean = without_contact_details(LIVE_ROW)
    assert not {"name", "email", "phone"} & clean.keys()
    assert clean["cTitle"] == LIVE_ROW["cTitle"]


def test_epoch_start_is_exact_moment():
    when = datetime(2027, 1, 2, 18, 30, tzinfo=LAZUZ_TZ)
    assert reservation_start({"start": when.timestamp()}) == when
# ---- partner-booking name resolution (names only, never phone) -----------

def test_reservation_booker_id_prefers_created_by_user():
    assert reservation_booker_id({"created_by_user": 711, "client_id": 1}) == 711
    # falls back to client_id when created_by_user is absent
    assert reservation_booker_id({"client_id": 777}) == 777
    assert reservation_booker_id({}) is None


def test_user_display_name_first_last_then_name():
    assert user_display_name({"first_name": "Dana", "last_name": "Levi"}) == "Dana Levi"
    assert user_display_name({"first_name": "Dana"}) == "Dana"
    assert user_display_name({"name": "Dana L."}) == "Dana L."
    assert user_display_name({}) is None


def test_user_display_name_never_returns_phone():
    # a user object with only a phone yields no name (phone is never a name)
    assert user_display_name({"phone": "0541234567"}) is None


def test_parse_users_maps_ids_to_names_and_drops_phone():
    payload = {"users": [
        {"id": 711, "first_name": "Dana", "last_name": "Levi", "phone": "0541234567"},
        {"user_id": 722, "name": "Noa"},
        {"id": 5, "phone": "0500000000"},  # no name -> skipped
    ]}
    out = parse_users(payload)
    assert out == {"711": "Dana Levi", "722": "Noa"}
    # no phone number leaks into the mapping
    assert "0541234567" not in str(out)


def test_parse_users_bare_list_and_empty():
    assert parse_users([{"id": 1, "first_name": "A"}]) == {"1": "A"}
    assert parse_users(None) == {}
    assert parse_users({"nope": 1}) == {}
