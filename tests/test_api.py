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


def test_headers_bearer():
    c = LazuzClient(MagicMock(), "https://x", access_token="AT")
    h = c._headers()
    assert h["Authorization"] == "Bearer AT"
    assert h["Accept"] == "application/json"
    assert h["Content-Type"] == "application/json"
    assert "Authorization" not in LazuzClient(MagicMock(), "https://x")._headers()


def test_build_signup_user():
    c = LazuzClient(MagicMock(), "https://x", device_id="DEV")
    u = c.build_signup_user(FAKE_E164, name="Test User")
    assert u["phone"] == FAKE_E164
    assert u["android"] == 1
    assert u["platform"] == "android"
    assert u["deviceId"] == "DEV"
    assert "appVersion" in u
    assert u["name"] == "Test User"
    assert "name" not in c.build_signup_user(FAKE_E164)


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
async def test_refresh_reads_header_tokens():
    sess = _session_returning(_FakeResp(200, "", {"token": "NEW", "refreshToken": "NR"}))
    c = LazuzClient(sess, "https://x", refresh_token="R")
    assert await c.async_refresh_token() == "NEW"
    assert c.tokens == {"access_token": "NEW", "refresh_token": "NR"}


@pytest.mark.asyncio
async def test_refresh_401_raises():
    sess = _session_returning(_FakeResp(401, ""))
    c = LazuzClient(sess, "https://x", refresh_token="R")
    with pytest.raises(LazuzAuthError):
        await c.async_refresh_token()
