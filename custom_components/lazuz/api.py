"""Lazuz backend API client.

Async client for the Lazuz service REST API.
Base URLs:
  prod    https://server.lazuz.co.il
  staging https://server-dev.lazuz.co.il

Auth (phone / SMS):
  POST /users/signup-sms/        -> sends an SMS code
  POST /users/verification-sms/  body {phone, vCode, user} -> {user:{token, refreshToken}}
  POST /users/login              body {user}               -> {user:{token, refreshToken}}
Authenticated calls use header  Authorization: Bearer <accessToken>.
Refresh: GET /users/token with Authorization: Bearer <refreshToken>;
         new tokens are returned in the RESPONSE HEADERS 'token' and 'refreshToken'.

NOTE (verify against the live server):
  * The exact `user` object shape for signup/verification is not fully known; we send
    the minimum ({phone, android:1}) and surface server errors.
  * Firebase App Check may be enforced server-side; if so these REST calls could be
    rejected without a valid attestation token.
"""
from __future__ import annotations

import json
import logging
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)


class LazuzError(Exception):
    """Base error."""


class LazuzAuthError(LazuzError):
    """Authentication / token problem (e.g. HTTP 401)."""


class LazuzApiError(LazuzError):
    """Non-auth API error."""


class LazuzClient:
    """Thin async wrapper over the Lazuz REST API."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        base_url: str,
        access_token: str | None = None,
        refresh_token: str | None = None,
    ) -> None:
        self._session = session
        self._base = base_url.rstrip("/")
        self._access = access_token
        self._refresh = refresh_token
        # Called with ({"access_token":..,"refresh_token":..}) whenever tokens rotate.
        self.on_tokens_updated = None

    # ---- token state -------------------------------------------------
    @property
    def tokens(self) -> dict[str, str | None]:
        return {"access_token": self._access, "refresh_token": self._refresh}

    def set_tokens(self, access_token: str | None, refresh_token: str | None) -> None:
        self._access = access_token
        self._refresh = refresh_token
        if self.on_tokens_updated:
            self.on_tokens_updated(self.tokens)

    def _headers(self, auth: bool = True, token: str | None = None) -> dict[str, str]:
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        bearer = token if token is not None else (self._access if auth else None)
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
        return headers

    # ---- low-level request ------------------------------------------
    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
        auth: bool = True,
        _retry: bool = True,
    ) -> Any:
        url = f"{self._base}{path}"
        clean_params = (
            {k: v for k, v in params.items() if v is not None} if params else None
        )
        async with self._session.request(
            method,
            url,
            params=clean_params,
            json=payload,
            headers=self._headers(auth=auth),
            timeout=REQUEST_TIMEOUT,
        ) as resp:
            body = await resp.text()
            if resp.status == 401 and auth and _retry and self._refresh:
                _LOGGER.debug("401 on %s %s; refreshing token", method, path)
                await self.async_refresh_token()
                return await self._request(
                    method, path, params=params, payload=payload, auth=auth, _retry=False
                )
            if resp.status == 401:
                raise LazuzAuthError(f"{method} {path} -> 401 {body[:200]}")
            if resp.status >= 400:
                raise LazuzApiError(f"{method} {path} -> {resp.status} {body[:200]}")
            if not body:
                return None
            try:
                return json.loads(body)
            except ValueError:
                return body

    # ---- health ------------------------------------------------------
    async def async_health(self) -> Any:
        """GET /client-app/health — safe, unauthenticated connectivity probe."""
        return await self._request("GET", "/client-app/health", auth=False)

    # ---- auth --------------------------------------------------------
    async def async_request_sms(self, phone: str, user: dict[str, Any] | None = None) -> Any:
        """POST /users/signup-sms/ — triggers an SMS code to `phone`.

        WARNING: this sends a real SMS. Only call when the user asked to sign in.
        """
        body: dict[str, Any] = dict(user or {})
        body.setdefault("phone", phone)
        body["android"] = 1
        return await self._request("POST", "/users/signup-sms/", payload=body, auth=False)

    async def async_verify_sms(
        self, phone: str, code: str, user: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """POST /users/verification-sms/ -> stores and returns the new tokens."""
        body = {"phone": phone, "vCode": code, "user": user or {"phone": phone}}
        data = await self._request("POST", "/users/verification-sms/", payload=body, auth=False)
        self._store_login(data)
        return data

    async def async_login(self, credentials: dict[str, Any]) -> dict[str, Any]:
        """POST /users/login (email/password style) -> stores and returns tokens."""
        data = await self._request("POST", "/users/login", payload=credentials, auth=False)
        self._store_login(data)
        return data

    def _store_login(self, data: Any) -> None:
        user = (data or {}).get("user") if isinstance(data, dict) else None
        if not user:
            raise LazuzAuthError("login/verification response had no 'user' with tokens")
        self.set_tokens(user.get("token"), user.get("refreshToken"))

    async def async_refresh_token(self) -> str:
        """GET /users/token with the refresh token; new tokens come in headers."""
        if not self._refresh:
            raise LazuzAuthError("no refresh token available")
        url = f"{self._base}/users/token"
        async with self._session.request(
            "GET", url, headers=self._headers(token=self._refresh), timeout=REQUEST_TIMEOUT
        ) as resp:
            if resp.status == 401:
                raise LazuzAuthError("refresh token rejected (401) — re-login required")
            if resp.status >= 400:
                raise LazuzApiError(f"refresh -> {resp.status}")
            new_access = resp.headers.get("token")
            new_refresh = resp.headers.get("refreshToken") or self._refresh
            if not new_access:
                raise LazuzAuthError("refresh succeeded but no 'token' header returned")
            self.set_tokens(new_access, new_refresh)
            return new_access

    # ---- reservations ------------------------------------------------
    async def async_get_reservations(self, start: str, end: str) -> Any:
        """GET /users/reservations/?start=&end= — the user's bookings in a range."""
        return await self._request(
            "GET", "/users/reservations/", params={"start": start, "end": end}
        )

    async def async_get_receipts(self, start: str, end: str) -> Any:
        return await self._request(
            "GET", "/users/reservations/receipts/", params={"start": start, "end": end}
        )

    async def async_check_price(self, reservation: dict[str, Any]) -> Any:
        return await self._request(
            "GET",
            "/users/reservations/actions/check-price",
            params={"reservation": json.dumps(reservation)},
        )

    async def async_cancel_reservation(self, res_id: Any) -> Any:
        """PATCH /users/reservations/cancel {res_id}. Real cancellation."""
        return await self._request(
            "PATCH", "/users/reservations/cancel", payload={"res_id": res_id}
        )

    async def async_pay_reservation(self, res_id: Any, ticket_credit: Any = None) -> Any:
        """PATCH /users/reservations/pay/ — MOVES MONEY. Never call in tests."""
        return await self._request(
            "PATCH",
            "/users/reservations/pay/",
            payload={"res_id": res_id, "ticketCredit": ticket_credit},
        )

    # ---- availability / clubs ---------------------------------------
    async def async_available_slots(
        self,
        club_id: Any,
        date: str,
        duration: Any,
        court_type: Any = None,
        from_time: str | None = None,
        external_club_id: Any = None,
    ) -> Any:
        return await self._request(
            "GET",
            "/client-app/club/availble-slots/",
            params={
                "club_id": club_id,
                "date": date,
                "duration": duration,
                "court_type": court_type,
                "external_club_id": external_club_id,
                "from_time": from_time,
            },
        )

    async def async_get_favorites(self) -> Any:
        return await self._request("GET", "/client-app/favorite/")

    # ---- access controller (doors) ----------------------------------
    async def async_can_open_door(self, club_id: Any) -> Any:
        """GET canUserOpen?club_id — read-only check."""
        return await self._request(
            "GET",
            "/client-app/access-controller/action/canUserOpen",
            params={"club_id": club_id},
        )

    async def async_get_active_door(self, date: str) -> Any:
        """GET get-active?date — read-only: any reservation with door access now."""
        return await self._request(
            "GET",
            "/client-app/access-controller/action/get-active",
            params={"date": date},
        )

    async def async_open_door(self, club_id: Any, res_id: Any = None) -> Any:
        """GET open-door-user — PHYSICAL ACTION. Never call in tests."""
        return await self._request(
            "GET",
            "/client-app/access-controller/action/open-door-user",
            params={"club_id": club_id, "resId": res_id},
        )

    # ---- charging ----------------------------------------------------
    async def async_get_charging_url(self, club_id: Any = "15") -> Any:
        """POST /charging/card/get-redirect-url/ — payment redirect URL."""
        return await self._request(
            "POST", "/charging/card/get-redirect-url/", payload={"club_id": club_id}
        )

    # ---- misc read-only ---------------------------------------------
    async def async_get_standby(
        self, club_id: Any, from_date: str | None = None, to_date: str | None = None
    ) -> Any:
        return await self._request(
            "GET",
            "/client-app/standby",
            params={"fromDate": from_date, "toDate": to_date, "clubId": club_id, "extended": None},
        )

    async def async_get_tickets(self, club_id: Any = None) -> Any:
        return await self._request(
            "GET", "/users/tickets/", params={"club_id": club_id} if club_id else None
        )

    async def async_get_notifications(self) -> Any:
        return await self._request("GET", "/users/notifications/")

    async def async_get_payment_methods(self) -> Any:
        return await self._request("GET", "/users/payment-methods/")
