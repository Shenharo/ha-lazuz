"""Async client for the Lazuz service REST API.

Request shapes (paths, verbs, parameter names, bodies and headers) mirror the
Lazuz Android app's own HTTP client, so the server treats Home Assistant the
same as the app. These shapes were recovered from the app's native Dart code
(libapp.so, Dart 3.10.4) — the real builders in services/auth.dart and
services/request/request_service.dart — not guessed. Hosts:
  prod    https://server.lazuz.co.il

Auth (phone / SMS), exactly as the app's Auth class sends it:
  POST /users/signup-sms/     {name, phone, policyApprove, email, android,
                               version}                    -> sends an SMS code
  POST /users/verification-sms {vCode, phone,
                               user:{name, policyApprove, phone}}
                              -> {user:{token, refreshToken, ...profile}}
The missing user.name is what the earlier 500 ("Cannot read property 'split'
of undefined") was: the server splits user.name into first/last.

Every request carries the app's headers: Authorization: Bearer <accessToken>,
x-platform: android, x-app-version, locale. (See _headers.)

Refresh (app-identical): POST /users/token with Authorization: Bearer
<refreshToken>; new tokens come in the RESPONSE BODY as result.accessToken /
result.refreshToken. The app refreshes both proactively (a timer set from the
JWT exp claim) and reactively on a 401; this client does the reactive 401 path
and the coordinator schedules proactive refresh from token expiry.

One honest limitation: the app also sends x-firebase-appcheck (a Firebase App
Check attestation token) which Home Assistant cannot genuinely mint. It is
omitted. If the server ever hard-enforces App Check this is the one gap that
native-matching cannot close from HA; the live SMS test confirms whether it is
enforced (the earlier attempt reached a 500, i.e. the body was processed).
"""
from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from typing import Any, cast

import aiohttp

from .const import APP_VERSION, DEFAULT_LOCALE, PLATFORM_ANDROID, POLICY_APPROVE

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
        self.on_tokens_updated: Callable[[dict[str, Any]], None] | None = None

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
        """Headers the app sends on every request.

        The app's interceptor adds: Authorization: Bearer <token>, x-platform,
        x-app-version, locale, plus x-session-id / x-current-token and
        x-firebase-appcheck. We send the ones HA can legitimately produce and
        omit x-firebase-appcheck (a genuine Firebase App Check token cannot be
        minted outside the real app); x-session-id carries the stable per-install
        id, matching how the app scopes a session.
        """
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "x-platform": PLATFORM_ANDROID,
            "x-app-version": APP_VERSION,
            "locale": DEFAULT_LOCALE,
        }
        if self._device_id:
            headers["x-session-id"] = self._device_id
        bearer = token if token is not None else (self._access if auth else None)
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
            headers["x-current-token"] = bearer
        return headers

    # ---- auth request bodies (exact, from libapp.so Auth class) ------
    def build_verification_user(self, phone_e164: str, name: str) -> dict[str, Any]:
        """The nested `user` object the app sends to /users/verification-sms.

        Recovered verbatim from Auth.otpVerify in libapp.so:
            user = {"name": <name>, "policyApprove": <bool>, "phone": <phone>}
        The server splits user.name into first/last, so name MUST be present and
        non-empty (an empty/absent name is exactly what produced the earlier 500
        "Cannot read property 'split' of undefined").
        """
        return {
            "name": name,
            "policyApprove": POLICY_APPROVE,
            "phone": phone_e164,
        }

    def build_signup_body(
        self, phone_e164: str, name: str, email: str = ""
    ) -> dict[str, Any]:
        """The body the app sends to /users/signup-sms/ (Auth.register).

        Recovered from libapp.so: {name, phone, policyApprove, email, android,
        version}. signup-sms only triggers the SMS; the server does not gate the
        code on these extra fields, but we send the app's exact set for fidelity.
        """
        return {
            "name": name,
            "phone": phone_e164,
            "policyApprove": POLICY_APPROVE,
            "email": email,
            "android": 1,
            "version": APP_VERSION,
        }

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
    async def async_request_sms(
        self, phone_e164: str, name: str, email: str = ""
    ) -> Any:
        """POST /users/signup-sms/ — triggers the SMS code (Auth.register body).

        Returns the server's response (keys logged at debug, never values).
        """
        body = self.build_signup_body(phone_e164, name, email)
        data = await self._request("POST", "/users/signup-sms/", payload=body, auth=False)
        _LOGGER.debug("signup-sms response (keys): %s", _safe_keys(data))
        return data

    async def async_verify_sms(
        self, phone_e164: str, code: str, name: str
    ) -> dict[str, Any]:
        """POST /users/verification-sms -> stores and returns the new tokens.

        Body is exactly the app's Auth.otpVerify:
            {vCode, phone, user:{name, policyApprove, phone}}
        """
        body = {
            "vCode": code,
            "phone": phone_e164,
            "user": self.build_verification_user(phone_e164, name),
        }
        data = await self._request("POST", "/users/verification-sms", payload=body, auth=False)
        self._store_login(data)
        return cast("dict[str, Any]", data)

    def _store_login(self, data: Any) -> None:
        """Store tokens from a verification response: {user:{token, refreshToken}}."""
        user = (data or {}).get("user") if isinstance(data, dict) else None
        if not user or not user.get("token"):
            raise LazuzAuthError("verification response had no user token")
        self.set_tokens(user.get("token"), user.get("refreshToken"))

    async def async_refresh_token(self) -> str:
        """POST /users/token to rotate tokens — exactly as the app does.

        From DartRequest.refreshAuthToken in libapp.so: the request carries
        Authorization: Bearer <refreshToken> (plus the standard app headers) and
        the new pair comes back in the RESPONSE BODY under `result`:
            {"result": {"accessToken": "...", "refreshToken": "..."}}
        """
        if not self._refresh:
            raise LazuzAuthError("no refresh token available")
        url = f"{self._base}/users/token"
        try:
            async with self._session.request(
                "POST", url, headers=self._headers(token=self._refresh),
                timeout=REQUEST_TIMEOUT,
            ) as resp:
                body = await resp.text()
                if resp.status == 401:
                    raise LazuzAuthError("refresh token rejected (401) — re-auth required")
                if resp.status >= 400:
                    raise LazuzApiError(f"refresh -> {resp.status}", resp.status, body[:300])
                try:
                    data = json.loads(body) if body else {}
                except ValueError:
                    data = {}
                result = data.get("result", data) if isinstance(data, dict) else {}
                new_access = result.get("accessToken") or result.get("token")
                new_refresh = result.get("refreshToken") or self._refresh
                if not new_access:
                    raise LazuzAuthError("refresh response had no accessToken")
                self.set_tokens(new_access, new_refresh)
                return cast("str", new_access)
        except aiohttp.ClientError as err:
            raise LazuzApiError(f"refresh transport error: {err}") from err

    # ---- proactive refresh (the app's JWT-exp timer, poll-driven) ----
    def access_token_exp(self) -> int | None:
        """Decode the access token's JWT `exp` (unix seconds), or None.

        The app decodes the JWT and schedules renewal before expiry
        (DartRequest._decodePayload / _setTimerForTokensRenewal). We decode the
        same claim and refresh ahead of expiry on each poll, which is the
        server-equivalent behaviour without a standalone timer.
        """
        if not self._access:
            return None
        try:
            payload_b64 = self._access.split(".")[1]
            payload_b64 += "=" * (-len(payload_b64) % 4)
            import base64

            claims = json.loads(base64.urlsafe_b64decode(payload_b64))
            exp = claims.get("exp")
            return int(exp) if exp is not None else None
        except (ValueError, IndexError, KeyError, TypeError):
            return None

    async def async_ensure_valid_token(self, skew: int = 120) -> None:
        """Refresh proactively if the access token expires within `skew` seconds."""
        import time

        exp = self.access_token_exp()
        if exp is not None and self._refresh and exp - time.time() <= skew:
            _LOGGER.debug("access token near expiry; proactively refreshing")
            await self.async_refresh_token()

    # ---- reservations ------------------------------------------------
    async def async_get_reservations(self, start: str, end: str) -> Any:
        return await self._request("GET", "/users/reservations/", params={"start": start, "end": end})

    async def async_get_partner_reservations(self, from_date: str, to_date: str) -> Any:
        """GET /client-app/partner/reservations/ — bookings where this user is an
        invited partner (someone else booked and added them). Read-only.

        A SEPARATE endpoint from /users/reservations/ (which returns only bookings
        the user created); the app's reservations screen loads both. Same
        app-identical query params the app sends (getReservationsAsPartner).
        """
        return await self._request(
            "GET", "/client-app/partner/reservations/",
            params={"from_date": from_date, "to_date": to_date},
        )

    async def async_get_users_by_ids(self, user_ids: str) -> Any:
        """GET /client-app/users/ — resolve a comma-separated list of user ids to
        their public profiles (the app's getUsersByIds), used to show a partner
        booking's booker name. Read-only; callers keep only names, never phones.
        """
        return await self._request(
            "GET", "/client-app/users/", params={"usersIds": user_ids})

    async def async_get_payment_requests(self) -> Any:
        """GET /client-app/user/subscription/payment/approve — the pending
        payment requests shown on the app's reservations screen (its
        getPaymentRequestes -> Payment.getSubscriptionForApproval, res_service
        decompile). Response is the {status, data:[PaymentRequestModel]} envelope.
        Read-only: approving or rejecting is a separate, confirmed action.
        """
        return await self._request("GET", "/client-app/user/subscription/payment/approve")

    async def async_approve_payment_request(self, payment_request: Any) -> Any:
        """PATCH /client-app/user/payment-request/approve — APPROVE (pay) a
        payment request (Payment.approvePaymentRequest, body {paymentRequest}).
        MONEY-MOVING: only ever reached by a user-confirmed, non-dry-run request.
        """
        return await self._request(
            "PATCH", "/client-app/user/payment-request/approve",
            payload={"paymentRequest": payment_request})

    async def async_reject_payment_request(self, payment_id: Any) -> Any:
        """PATCH /client-app/user/payment-request/reject — decline a payment
        request (Payment.rejectPaymentRequest, body {paymentId}). Only reached by
        a user-confirmed request.
        """
        return await self._request(
            "PATCH", "/client-app/user/payment-request/reject",
            payload={"paymentId": payment_id})

    async def async_get_payment_options(self, params: dict[str, Any]) -> Any:
        """GET /users/payment-options/ — the payment methods available for a
        booking (ReservationServiceImpl.getAvailablePaymentOptions, query from
        PaymentOptionsRequest.toJson; response {status, data: AvailablePayment
        Options{creditCard, tickets, walletCredit}}). Read-only.
        """
        return await self._request("GET", "/users/payment-options/", params=params)

    async def async_get_receipts(self, start: str, end: str) -> Any:
        return await self._request("GET", "/users/reservations/receipts/", params={"start": start, "end": end})

    async def async_check_price(self, reservation: dict[str, Any]) -> Any:
        return await self._request(
            "GET", "/users/reservations/actions/check-price",
            params={"reservation": json.dumps(reservation)},
        )

    async def async_cancel_reservation(self, res_id: Any, refund_to_credit_card: bool = True) -> Any:
        # The app always sends refundToCreditCard alongside res_id (reservation.dart
        # cancel; its refund screen defaults the toggle on), so mirror it 1:1.
        # True = refund to the card, False = refund to the Lazuz wallet.
        return await self._request(
            "PATCH", "/users/reservations/cancel",
            payload={"res_id": res_id, "refundToCreditCard": refund_to_credit_card})

    async def async_pay_reservation(self, res_id: Any, ticket_credit: Any = None) -> Any:
        return await self._request(
            "PATCH", "/users/reservations/pay/", payload={"res_id": res_id, "ticketCredit": ticket_credit}
        )

    async def async_make_court_reservation(self, res_id: Any) -> Any:
        return await self._request("GET", "/client-app/reservation/court", params={"resId": res_id})

    async def async_create_reservation(self, payload: dict[str, Any]) -> Any:
        """POST /users/reservations/new/ — CREATE a booking. MONEY-MOVING.

        Path and body mirror the app exactly (res_service.dart / create_res_payload.dart,
        build 40303): the trailing slash is the app's, and the body is the nested
        CreateReservationPayload that booking.build_reservation_payload assembles.
        Never reached by a service call or the assistant directly, and never in
        tests or a dry run: only a user-confirmed, complete booking request executes it.
        """
        return await self._request("POST", "/users/reservations/new/", payload=payload)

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

    async def async_club_settings(self, club_id: Any) -> Any:
        """GET /client-app/club-settings/ — the club's ClubSettings.

        Carries cancelation_time (hours before start) among other per-club rules;
        this is where the app reads the cancellation window, distinct from the
        booking/settings (payment-options) endpoint.
        """
        return await self._request(
            "GET", "/client-app/club-settings/", params={"club_id": club_id})

    async def async_search_clubs(self, term: str) -> Any:
        """Text search for clubs by name or place, as the app's search box does.

        GET /client-app/search?term=<text> returns {"results": [club, ...]}. This
        is exactly what the app's search field sends (one call, no polling); the
        normal clubs-by-ids batch then fetches those clubs' slots and prices.
        """
        return await self._request(
            "GET", "/client-app/search", params={"term": term})

    async def async_club_info(self, club_id: Any) -> Any:
        return await self._request("GET", "/client-app/clubs/", params={"club_id": club_id})

    async def async_booking_settings(self, club_id: Any) -> Any:
        return await self._request("GET", "/client-app/clubs/booking/settings/", params={"club_id": club_id})

    async def async_court_types(self, category: Any = None) -> Any:
        """GET /client-app/court-type — the catalog is per sport category.

        The server defaults to category 1 (tennis) when none is given, so pass a
        category id to get another sport's court types (e.g. padel).
        """
        return await self._request("GET", "/client-app/court-type", params={"category": category})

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

    async def async_get_wallets(self) -> Any:
        """GET /users/wallet — the user's wallet balances (read-only).

        Mirrors the app's WalletService.getWallets, which the Wallet screen calls
        on demand (never polled in the background). Each entry is a per-club
        wallet with a monetary balance; the app's WalletModel carries id, club_id,
        name, name_english and balance. The response shape is unwrapped
        defensively by _parse.parse_wallets and verified against live data.
        """
        return await self._request("GET", "/users/wallet")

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
