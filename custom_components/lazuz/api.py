"""Async client for the Lazuz service REST API.

Request shapes (paths, verbs, parameter names, bodies) mirror the Lazuz app's
own HTTP client exactly, so the server treats Home Assistant the same as the
app. Hosts:
  prod    https://server.lazuz.co.il
  staging https://server-dev.lazuz.co.il

Auth (phone / SMS):
  POST /users/signup-sms/        user object (+ android:1) -> sends an SMS code
  POST /users/verification-sms/  {phone, vCode, user}      -> {user:{token, refreshToken}}
  POST /users/login              {user}                    -> {user:{token, refreshToken}}
Authenticated requests carry  Authorization: Bearer <accessToken>.
Refresh: GET /users/token with Authorization: Bearer <refreshToken>; the new
tokens arrive in the RESPONSE HEADERS 'token' and 'refreshToken'. This mirrors
the app, which refreshes reactively on a 401 (no background timer).

Known reconstruction gap (documented for honesty): the precise field set of the
sign-up/verification `user` object is assembled in the app's native Dart
(libapp.so), which was not in the analyzed split APK. build_signup_user() below
produces a well-formed, documented reconstruction; the exact set is confirmed by
a live SMS test, and verify echoes back whatever the sign-up response returns.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any

import aiohttp

from .const import RECON_APP_VERSION, RECON_STATIC_USER

_LOGGER = logging.getLogger(__name__)

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)


class LazuzError(Exception):
    """Base error."""


class LazuzAuthError(LazuzError):
    """Authentication / token problem (HTTP 401, or a rejected credential)."""


class LazuzApiError(LazuzError):
    """Any other non-2xx response or transport failure."""

    def __init__(self, message: str, status: int | None = None, body: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.body = body


def normalize_phone_il(phone: str) -> str:
    """Return an Israeli number in E.164 (+972…).

    The server validates strictly: an Israeli number in the local 0-prefixed
    form is rejected ('Phone is not valid'), while the E.164 '+972…' form is
    accepted. We normalize here so the integration always sends an accepted form.
    """
    p = re.sub(r"[\s()-]", "", phone.strip())
    if p.startswith("+"):
        return p
    if p.startswith("00"):
        return "+" + p[2:]
    if p.startswith("972"):
        return "+" + p
    if p.startswith("0"):
        return "+972" + p[1:]
    return "+972" + p


class LazuzClient:
    """Thin async wrapper over the Lazuz REST API."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        base_url: str,
        access_token: str | None = None,
        refresh_token: str | None = None,
        device_id: str | None = None,
    ) -> None:
        self._session = session
        self._base = base_url.rstrip("/")
        self._access = access_token
        self._refresh = refresh_token
        self._device_id = device_id
        # Called with {"access_token":.., "refresh_token":..} whenever tokens rotate.
        self.on_tokens_updated = None

    # ---- token state -------------------------------------------------
    @property
    def tokens(self) -> dict[str, str | None]:
        return {"access_token": self._access, "refresh_token": self._refresh}

    @property
    def device_id(self) -> str | None:
        return self._device_id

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

    # ---- the reconstructed sign-up user object -----------------------
    def build_signup_user(self, phone_e164: str, name: str | None = None) -> dict[str, Any]:
        """Build the `user` object sent to sign-up / verification.

        Mirrors the app as closely as the available code allows. Fields marked
        (recon) are reconstructed because the native model was not in the APK;
        each is a sensible, well-formed value, not a dummy. The exact set is
        confirmed by the live SMS test and refined from libapp.so when available.
        """
        user: dict[str, Any] = {
            "phone": phone_e164,            # E.164, as the server validates
            **RECON_STATIC_USER,            # android:1, platform:"android" (seen in the app)
            "deviceId": self._device_id,    # (recon) stable per-install id, like the app's
            "appVersion": RECON_APP_VERSION,  # (recon) plausible client version
        }
        if name:
            # (recon) some back ends split a display name into first/last; sending
            # a name avoids a server-side `.split` on an undefined field.
            user["name"] = name
        return user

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
        try:
            async with self._session.request(
                method, url, params=clean_params, json=payload,
                headers=self._headers(auth=auth), timeout=REQUEST_TIMEOUT,
            ) as resp:
                body = await resp.text()
                if resp.status == 401 and auth and _retry and self._refresh:
                    _LOGGER.debug("401 on %s %s; refreshing token (app-identical reactive refresh)", method, path)
                    await self.async_refresh_token()
                    return await self._request(
                        method, path, params=params, payload=payload, auth=auth, _retry=False
                    )
                if resp.status == 401:
                    raise LazuzAuthError(f"{method} {path} -> 401")
                if resp.status >= 400:
                    raise LazuzApiError(f"{method} {path} -> {resp.status}", resp.status, body[:300])
                if not body:
                    return None
                try:
                    return json.loads(body)
                except ValueError:
                    return body
        except aiohttp.ClientError as err:
            raise LazuzApiError(f"{method} {path} transport error: {err}") from err

    # ---- health ------------------------------------------------------
    async def async_health(self) -> Any:
        """GET /client-app/health — unauthenticated connectivity probe."""
        return await self._request("GET", "/client-app/health", auth=False)

    async def async_min_version(self) -> Any:
        return await self._request("GET", "/client-app/info/version/", auth=False)

    # ---- auth --------------------------------------------------------
    async def async_request_sms(self, phone_e164: str, user: dict[str, Any] | None = None) -> Any:
        """POST /users/signup-sms/ — triggers an SMS. Sends the full user object.

        Returns the server's response (logged at debug) so the morning test can
        confirm whether sign-up returns a user object to echo into verification.
        """
        body = dict(user or self.build_signup_user(phone_e164))
        body.setdefault("phone", phone_e164)
        body["android"] = 1
        data = await self._request("POST", "/users/signup-sms/", payload=body, auth=False)
        _LOGGER.debug("signup-sms response (keys): %s", _safe_keys(data))
        return data

    async def async_verify_sms(
        self, phone_e164: str, code: str, user: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """POST /users/verification-sms/ -> stores and returns the new tokens."""
        body = {"phone": phone_e164, "vCode": code, "user": user or self.build_signup_user(phone_e164)}
        data = await self._request("POST", "/users/verification-sms/", payload=body, auth=False)
        self._store_login(data)
        return data

    async def async_login(self, credentials: dict[str, Any]) -> dict[str, Any]:
        data = await self._request("POST", "/users/login", payload=credentials, auth=False)
        self._store_login(data)
        return data

    def _store_login(self, data: Any) -> None:
        user = (data or {}).get("user") if isinstance(data, dict) else None
        if not user or not user.get("token"):
            raise LazuzAuthError("login/verification response had no user token")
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
                raise LazuzAuthError("refresh token rejected (401) — re-auth required")
            if resp.status >= 400:
                raise LazuzApiError(f"refresh -> {resp.status}", resp.status)
            new_access = resp.headers.get("token")
            new_refresh = resp.headers.get("refreshToken") or self._refresh
            if not new_access:
                raise LazuzAuthError("refresh gave no 'token' header")
            self.set_tokens(new_access, new_refresh)
            return new_access

    # ---- reservations ------------------------------------------------
    async def async_get_reservations(self, start: str, end: str) -> Any:
        return await self._request("GET", "/users/reservations/", params={"start": start, "end": end})

    async def async_get_receipts(self, start: str, end: str) -> Any:
        return await self._request("GET", "/users/reservations/receipts/", params={"start": start, "end": end})

    async def async_check_price(self, reservation: dict[str, Any]) -> Any:
        return await self._request(
            "GET", "/users/reservations/actions/check-price",
            params={"reservation": json.dumps(reservation)},
        )

    async def async_cancel_reservation(self, res_id: Any) -> Any:
        return await self._request("PATCH", "/users/reservations/cancel", payload={"res_id": res_id})

    async def async_pay_reservation(self, res_id: Any, ticket_credit: Any = None) -> Any:
        return await self._request(
            "PATCH", "/users/reservations/pay/", payload={"res_id": res_id, "ticketCredit": ticket_credit}
        )

    async def async_make_court_reservation(self, res_id: Any) -> Any:
        return await self._request("GET", "/client-app/reservation/court", params={"resId": res_id})

    # ---- clubs / courts / availability -------------------------------
    async def async_available_slots(
        self, club_id: Any, date: str, duration: Any, court_type: Any = None,
        from_time: str | None = None, external_club_id: Any = None,
    ) -> Any:
        return await self._request(
            "GET", "/client-app/club/availble-slots/",
            params={"club_id": club_id, "date": date, "duration": duration,
                    "court_type": court_type, "external_club_id": external_club_id,
                    "from_time": from_time},
        )

    async def async_clubs_near(
        self, lat: str, lng: str, court_type: Any, date: str, duration: Any, category: Any = None
    ) -> Any:
        return await self._request(
            "GET", "/client-app/club-list/",
            params={"lat": lat, "lng": lng, "court_type": court_type, "date": date,
                    "duration": duration, "category": category},
        )

    async def async_clubs_by_ids(
        self, club_ids: str, date: str, duration: Any, court_type: Any = None, category: Any = None
    ) -> Any:
        return await self._request(
            "GET", "/client-app/clubs-by-ids/",
            params={"clubIds": club_ids, "duration": duration, "date": date,
                    "court_type": court_type, "category": category},
        )

    async def async_club_info(self, club_id: Any) -> Any:
        return await self._request("GET", "/client-app/clubs/", params={"club_id": club_id})

    async def async_booking_settings(self, club_id: Any) -> Any:
        return await self._request("GET", "/client-app/clubs/booking/settings/", params={"club_id": club_id})

    async def async_court_types(self) -> Any:
        return await self._request("GET", "/client-app/court-type")

    async def async_categories(self) -> Any:
        return await self._request("GET", "/client-app/category")

    # ---- favorites ---------------------------------------------------
    async def async_get_favorites(self) -> Any:
        return await self._request("GET", "/client-app/favorite/")

    async def async_add_favorite(self, club_id: Any) -> Any:
        return await self._request("POST", "/client-app/favorite/", payload={"club_id": club_id})

    async def async_remove_favorite(self, club_id: Any) -> Any:
        return await self._request("DELETE", f"/users/favorite/{club_id}")

    async def async_user_clubs(self, user_id: Any) -> Any:
        return await self._request("GET", f"/users/clubs/{user_id}")

    # ---- access controller (doors) ----------------------------------
    async def async_can_open_door(self, club_id: Any) -> Any:
        return await self._request(
            "GET", "/client-app/access-controller/action/canUserOpen", params={"club_id": club_id}
        )

    async def async_get_active_door(self, date: str) -> Any:
        return await self._request(
            "GET", "/client-app/access-controller/action/get-active", params={"date": date}
        )

    async def async_open_door(self, club_id: Any, res_id: Any = None) -> Any:
        """GET open-door-user — PHYSICAL ACTION. Never called in tests."""
        return await self._request(
            "GET", "/client-app/access-controller/action/open-door-user",
            params={"club_id": club_id, "resId": res_id},
        )

    # ---- standby -----------------------------------------------------
    async def async_get_standby(
        self, club_id: Any, from_date: str | None = None, to_date: str | None = None
    ) -> Any:
        return await self._request(
            "GET", "/client-app/standby",
            params={"fromDate": from_date, "toDate": to_date, "clubId": club_id, "extended": None},
        )

    async def async_add_standby(self, standby: dict[str, Any]) -> Any:
        return await self._request("POST", "/client-app/standby/", payload={"standby": standby})

    async def async_remove_standby(self, standby_id: Any) -> Any:
        return await self._request("DELETE", f"/client-app/standby/{standby_id}")

    # ---- charging ----------------------------------------------------
    async def async_get_charging_url(self, club_id: Any = "15") -> Any:
        return await self._request("POST", "/charging/card/get-redirect-url/", payload={"club_id": club_id})

    # ---- user / misc read-only --------------------------------------
    async def async_get_tickets(self, club_id: Any = None) -> Any:
        return await self._request("GET", "/users/tickets/", params={"club_id": club_id} if club_id else None)

    async def async_get_notifications(self) -> Any:
        return await self._request("GET", "/users/notifications/")

    async def async_get_payment_methods(self) -> Any:
        return await self._request("GET", "/users/payment-methods/")

    async def async_get_lang(self) -> Any:
        return await self._request("GET", "/users/settings/lang/")

    async def async_register_push_token(self, token: str) -> Any:
        """POST /client-app/notification-tokens/ — the app's separate push registration."""
        return await self._request("POST", "/client-app/notification-tokens/", payload={"registrationToken": token})


def _safe_keys(data: Any) -> Any:
    """Return only the key names of a response (never values/tokens) for logging."""
    if isinstance(data, dict):
        return sorted(data.keys())
    if isinstance(data, list):
        return f"list[{len(data)}]"
    return type(data).__name__
