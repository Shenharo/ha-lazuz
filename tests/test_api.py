"""Pure-logic tests for the Lazuz API client (no network, no Home Assistant).

All phone numbers/codes are fake placeholders.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import MagicMock

import pytest

from custom_components.lazuz.api import (
    LazuzApiError,
    LazuzAuthError,
    LazuzClient,
    normalize_phone_il,
)

FAKE_LOCAL = "0500000000"
FAKE_E164 = "+972500000000"


@pytest.mark.parametrize("raw,expected", [
    ("0500000000", "+972500000000"),
    ("+972500000000", "+972500000000"),
    ("972500000000", "+972500000000"),
    ("050-000-0000", "+972500000000"),
    ("050 000 0000", "+972500000000"),
    ("00972500000000", "+972500000000"),
])
def test_normalize_phone_il(raw, expected):
    assert normalize_phone_il(raw) == expected


def test_headers_bearer_and_app_headers():
    c = LazuzClient(MagicMock(), "https://x", access_token="AT", device_id="DEV")
    h = c._headers()
    assert h["Authorization"] == "Bearer AT"
    assert h["x-current-token"] == "AT"
    assert h["Accept"] == "application/json"
    assert h["Content-Type"] == "application/json"
    # the app's custom headers, present on every request
    assert h["x-platform"] == "android"
    assert h["x-app-version"]  # non-empty version string
    assert h["locale"]
    assert h["x-session-id"] == "DEV"
    # no bearer when unauthenticated
    assert "Authorization" not in LazuzClient(MagicMock(), "https://x")._headers()


def test_build_verification_user_exact():
    """Must match Auth.otpVerify: {name, policyApprove, phone} — name required."""
    c = LazuzClient(MagicMock(), "https://x")
    u = c.build_verification_user(FAKE_E164, "Test User")
    assert u == {"name": "Test User", "policyApprove": True, "phone": FAKE_E164}


def test_build_signup_body_exact():
    """Must match Auth.register: {name, phone, policyApprove, email, android, version}."""
    c = LazuzClient(MagicMock(), "https://x")
    b = c.build_signup_body(FAKE_E164, "Test User", email="t@example.com")
    assert set(b) == {"name", "phone", "policyApprove", "email", "android", "version"}
    assert b["name"] == "Test User"
    assert b["phone"] == FAKE_E164
    assert b["policyApprove"] is True
    assert b["android"] == 1


def test_store_login_sets_and_requires_tokens():
    c = LazuzClient(MagicMock(), "https://x")
    c._store_login({"user": {"token": "T", "refreshToken": "R"}})
    assert c.tokens == {"access_token": "T", "refresh_token": "R"}
    with pytest.raises(LazuzAuthError):
        c._store_login({"user": {}})


class _FakeResp:
    def __init__(self, status=200, body="", headers=None):
        self.status = status
        self._body = body
        self.headers = headers or {}

    async def text(self):
        return self._body


def _session_returning(*responses):
    it = iter(responses)

    def _request(*args, **kwargs):
        resp = next(it)

        @asynccontextmanager
        async def _cm():
            yield resp
        return _cm()

    sess = MagicMock()
    sess.request = MagicMock(side_effect=_request)
    return sess


@pytest.mark.asyncio
async def test_request_success_json():
    sess = _session_returning(_FakeResp(200, '{"ok": true}'))
    c = LazuzClient(sess, "https://x")
    assert await c._request("GET", "/client-app/health", auth=False) == {"ok": True}


@pytest.mark.asyncio
async def test_request_4xx_raises():
    sess = _session_returning(_FakeResp(400, '{"reject":"bad"}'))
    c = LazuzClient(sess, "https://x")
    with pytest.raises(LazuzApiError) as e:
        await c._request("POST", "/users/signup-sms/", auth=False)
    assert e.value.status == 400


@pytest.mark.asyncio
async def test_request_401_refreshes_and_retries(monkeypatch):
    sess = _session_returning(_FakeResp(401, ""), _FakeResp(200, '{"ok":1}'))
    c = LazuzClient(sess, "https://x", access_token="old", refresh_token="R")

    async def _fake_refresh():
        c.set_tokens("new", "R2")
        return "new"

    monkeypatch.setattr(c, "async_refresh_token", _fake_refresh)
    assert await c._request("GET", "/users/reservations/") == {"ok": 1}


@pytest.mark.asyncio
async def test_refresh_reads_body_result_tokens():
    # POST /users/token -> body {result:{accessToken, refreshToken}} (app-exact)
    sess = _session_returning(
        _FakeResp(200, '{"result": {"accessToken": "NEW", "refreshToken": "NR"}}')
    )
    c = LazuzClient(sess, "https://x", refresh_token="R")
    assert await c.async_refresh_token() == "NEW"
    assert c.tokens == {"access_token": "NEW", "refresh_token": "NR"}


def test_access_token_exp_decodes_jwt():
    import base64
    import json as _json
    import time

    payload = base64.urlsafe_b64encode(
        _json.dumps({"exp": int(time.time()) + 999}).encode()
    ).decode().rstrip("=")
    jwt = f"h.{payload}.sig"
    c = LazuzClient(MagicMock(), "https://x", access_token=jwt)
    exp = c.access_token_exp()
    assert exp is not None and exp > time.time()
    # malformed token -> None, never raises
    assert LazuzClient(MagicMock(), "https://x", access_token="not-a-jwt").access_token_exp() is None


@pytest.mark.asyncio
async def test_refresh_401_raises():
    sess = _session_returning(_FakeResp(401, ""))
    c = LazuzClient(sess, "https://x", refresh_token="R")
    with pytest.raises(LazuzAuthError):
        await c.async_refresh_token()


@pytest.mark.asyncio
async def test_create_reservation_posts_to_new_endpoint():
    sess = _session_returning(_FakeResp(200, '{"created": true}'))
    c = LazuzClient(sess, "https://x", access_token="AT")
    payload = {"club_id": "5", "start_time": "20:00"}
    assert await c.async_create_reservation(payload) == {"created": True}
    args = sess.request.call_args[0]
    kwargs = sess.request.call_args.kwargs
    assert args[0] == "POST"
    assert args[1].endswith("/users/reservations/new/")
    assert kwargs["json"] == payload
    assert kwargs["headers"]["Authorization"] == "Bearer AT"


@pytest.mark.asyncio
async def test_create_reservation_5xx_raises():
    sess = _session_returning(_FakeResp(500, '{"error":"server"}'))
    c = LazuzClient(sess, "https://x", access_token="AT")
    with pytest.raises(LazuzApiError) as e:
        await c.async_create_reservation({"club_id": "5"})
    assert e.value.status == 500


@pytest.mark.asyncio
async def test_cancel_reservation_patches_cancel_endpoint():
    sess = _session_returning(_FakeResp(200, '{"ok":1}'))
    c = LazuzClient(sess, "https://x", access_token="AT")
    await c.async_cancel_reservation("R9")
    args = sess.request.call_args[0]
    kwargs = sess.request.call_args.kwargs
    assert args[0] == "PATCH"
    assert args[1].endswith("/users/reservations/cancel")
    # The app sends refundToCreditCard alongside res_id (default on); mirror it.
    assert kwargs["json"] == {"res_id": "R9", "refundToCreditCard": True}


@pytest.mark.asyncio
async def test_cancel_reservation_refund_to_wallet():
    sess = _session_returning(_FakeResp(200, '{"ok":1}'))
    c = LazuzClient(sess, "https://x", access_token="AT")
    await c.async_cancel_reservation("R9", refund_to_credit_card=False)
    assert sess.request.call_args.kwargs["json"] == {
        "res_id": "R9", "refundToCreditCard": False}


@pytest.mark.asyncio
async def test_get_partner_reservations_hits_partner_endpoint():
    sess = _session_returning(_FakeResp(200, '[{"id": 99}]'))
    c = LazuzClient(sess, "https://x", access_token="AT")
    out = await c.async_get_partner_reservations("2026-12-22", "2027-01-21")
    assert out == [{"id": 99}]
    args = sess.request.call_args[0]
    kwargs = sess.request.call_args.kwargs
    assert args[0] == "GET"
    assert args[1].endswith("/client-app/partner/reservations/")
    assert kwargs["params"] == {"from_date": "2026-12-22", "to_date": "2027-01-21"}
    assert kwargs["headers"]["Authorization"] == "Bearer AT"


@pytest.mark.asyncio
async def test_get_users_by_ids_hits_users_endpoint():
    sess = _session_returning(_FakeResp(200, '{"users": [{"id": 1, "first_name": "A"}]}'))
    c = LazuzClient(sess, "https://x", access_token="AT")
    out = await c.async_get_users_by_ids("1,2,3")
    assert out == {"users": [{"id": 1, "first_name": "A"}]}
    args = sess.request.call_args[0]
    kwargs = sess.request.call_args.kwargs
    assert args[0] == "GET"
    assert args[1].endswith("/client-app/users/")
    assert kwargs["params"] == {"usersIds": "1,2,3"}


@pytest.mark.asyncio
async def test_get_payment_requests_hits_subscription_approve_endpoint():
    # Real list source (getPaymentRequestes -> getSubscriptionForApproval).
    sess = _session_returning(_FakeResp(200, '{"status": true, "data": []}'))
    c = LazuzClient(sess, "https://x", access_token="AT")
    out = await c.async_get_payment_requests()
    assert out == {"status": True, "data": []}
    args = sess.request.call_args[0]
    assert args[0] == "GET"
    assert args[1].endswith("/client-app/user/subscription/payment/approve")
    assert sess.request.call_args.kwargs["headers"]["Authorization"] == "Bearer AT"


@pytest.mark.asyncio
async def test_approve_payment_request_patches_approve_endpoint():
    sess = _session_returning(_FakeResp(200, '{"status": true}'))
    c = LazuzClient(sess, "https://x", access_token="AT")
    await c.async_approve_payment_request("PR1")
    args = sess.request.call_args[0]
    kwargs = sess.request.call_args.kwargs
    assert args[0] == "PATCH"
    assert args[1].endswith("/client-app/user/payment-request/approve")
    assert kwargs["json"] == {"paymentRequest": "PR1"}


@pytest.mark.asyncio
async def test_reject_payment_request_patches_reject_endpoint():
    sess = _session_returning(_FakeResp(200, '{"status": true}'))
    c = LazuzClient(sess, "https://x", access_token="AT")
    await c.async_reject_payment_request("PR2")
    args = sess.request.call_args[0]
    kwargs = sess.request.call_args.kwargs
    assert args[0] == "PATCH"
    assert args[1].endswith("/client-app/user/payment-request/reject")
    assert kwargs["json"] == {"paymentId": "PR2"}


@pytest.mark.asyncio
async def test_get_payment_options_hits_payment_options_endpoint():
    sess = _session_returning(_FakeResp(200, '{"status": true, "data": {"creditCard": null}}'))
    c = LazuzClient(sess, "https://x", access_token="AT")
    await c.async_get_payment_options({"club_id": "136", "date": "2026-12-25"})
    args = sess.request.call_args[0]
    kwargs = sess.request.call_args.kwargs
    assert args[0] == "GET"
    assert args[1].endswith("/users/payment-options/")
    assert kwargs["params"] == {"club_id": "136", "date": "2026-12-25"}


@pytest.mark.asyncio
async def test_get_standby_hits_standby_endpoint_with_club_and_window():
    # Real response shape (services/standby.dart): {status, data: [Standby...]}.
    sess = _session_returning(_FakeResp(200, '{"status": true, "data": []}'))
    c = LazuzClient(sess, "https://x", access_token="AT")
    await c.async_get_standby("136", "2026-12-22", "2027-01-05")
    args = sess.request.call_args[0]
    kwargs = sess.request.call_args.kwargs
    assert args[0] == "GET"
    assert args[1].endswith("/client-app/standby")
    # extended is None and dropped by the request cleaner; the app sends the rest.
    assert kwargs["params"] == {"fromDate": "2026-12-22", "toDate": "2027-01-05", "clubId": "136"}
