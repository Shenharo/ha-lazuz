"""Confirmation-gated booking and cancellation for Lazuz.

Booking and cancelling move money and are hard to undo, so neither is ever
performed by a bare service call or by the assistant. The same goes for paying
and for opening a door. Every such service fires an actionable push notification
to the account owner's phone; ONLY their tap on "Confirm", and only within a few
minutes, executes the action. This mirrors the app's own "you tap to book" flow
and keeps the assistant (and any automation) unable to spend money on its own.

The tap is recognised by a one-time token that exists only in the notification.
It is never returned to the caller, so whoever creates a request cannot also
confirm it.

Nothing here logs reservation ids, names, phones or tokens.
"""
from __future__ import annotations

import logging
import secrets
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later

from .api import LazuzError
from ._parse import cancelation_hours
from .const import (
    ACTION_CONFIRM,
    ACTION_DISMISS,
    CONF_NOTIFY_SERVICE,
    CONF_USER,
    DOMAIN,
    EVENT_MOBILE_APP_NOTIFICATION_ACTION,
    REQUEST_TTL,
)
from .entity import account_label

_LOGGER = logging.getLogger(__name__)

_TTL_SECONDS = REQUEST_TTL.total_seconds()


@dataclass
class PendingAction:
    """One booking/cancellation awaiting the user's phone confirmation."""

    request_id: str
    action: str          # "book" | "cancel" | "pay" | "open_door" | "approve_payment" | "reject_payment"
    entry_id: str        # which account acts (its token is the only one used)
    params: dict[str, Any]
    summary: str
    dry_run: bool
    expires: float       # unix seconds
    # Known only to the notification; never returned, logged or shown.
    confirm_token: str = field(default_factory=lambda: secrets.token_urlsafe(32), repr=False)


# Values a real (non-dry-run) booking body must carry to be valid. The structure
# is verified against the app, but these come from runtime sources the app reads
# (the account's user id, the club's charging/booking settings, the sport/match
# selection, check-price) — never guessed, because a wrong-but-accepted value
# would create a real, charged reservation. Until they are supplied, real
# booking is refused and only a dry run (no POST) is allowed.
REQUIRED_FOR_REAL_BOOKING: tuple[str, ...] = (
    "club_id", "court_id", "court_type", "start_date", "start_time",
    "end_date", "end_time", "duration", "client_id", "created_by_user",
    "chargingTypeId", "booking_type", "gameType", "price",
)


def _missing_for_real_booking(params: dict[str, Any]) -> list[str]:
    """Required keys absent/empty in the BUILT body (empty list = ready to send).

    Checks the assembled reservation object, so the same fallbacks the builder
    applies (date→start/end_date, time→start_time, user_id→client/created_by)
    are honoured here too.
    """
    reservation = build_reservation_payload(params)["reservation"]
    return [k for k in REQUIRED_FOR_REAL_BOOKING if reservation.get(k) in (None, "")]


def build_reservation_payload(params: dict[str, Any]) -> dict[str, Any]:
    """Assemble the body for POST /users/reservations/new/.

    Structure VERIFIED field-by-field against the app's own decompiled builder
    (create_res_payload.dart, build 40303, libapp.so sha256 d4d2b886…1e6f1e1c):

        {"reservation": {<ReservationData, keys in app order>},
         "ticketCredit": ..., "chargingDetails": ..., "partners": [...]}

    ReservationData order: title, club_id, court_id, client_id, court_type,
    created_by_user, start_date, end_date, start_time, end_time, duration,
    chargingTypeId, partners, partner_m, is_paid_reservation, price,
    booking_type, splitPayment, gameType, (notMemberForce only if set).
    Each partner: {user_id, position, type}.

    Some values are runtime-sourced (user id, chargingTypeId, booking_type,
    gameType, price) and are never guessed here; a real booking is refused until
    they are supplied (see _missing_for_real_booking). A dry run returns whatever
    is present so the shape can be inspected. Cancellation does NOT use this — it
    is the simple, verified PATCH /users/reservations/cancel.
    """
    def g(*keys: str, default: Any = None) -> Any:
        for k in keys:
            if params.get(k) not in (None, ""):
                return params[k]
        return default

    client_id = g("client_id", "user_id")
    partners = params.get("partners") or []
    reservation: dict[str, Any] = {
        "title": g("title", default=""),
        "club_id": g("club_id"),
        "court_id": g("court_id"),
        "client_id": client_id,
        "court_type": g("court_type"),
        "created_by_user": g("created_by_user", "client_id", "user_id"),
        "start_date": g("start_date", "date"),
        "end_date": g("end_date", "date"),
        "start_time": g("start_time", "time"),
        "end_time": g("end_time"),
        "duration": g("duration", default=60),
        "chargingTypeId": g("chargingTypeId", "charging_type_id"),
        "partners": partners,
        "partner_m": params.get("partner_m", False),
        "is_paid_reservation": params.get("is_paid_reservation", False),
        "price": g("price"),
        "booking_type": g("booking_type"),
        "splitPayment": params.get("splitPayment", params.get("split_payment", False)),
        "gameType": g("gameType", "game_type"),
    }
    # notMemberForce is emitted by the app only when set.
    if params.get("notMemberForce") is not None:
        reservation["notMemberForce"] = params["notMemberForce"]

    return {
        "reservation": reservation,
        "ticketCredit": params.get("ticket_credit"),
        "chargingDetails": params.get("charging_details"),
        "partners": partners,
    }


# ---- enrichment: fill the runtime-sourced values, in the app's own pattern ---
def _account_user_id(entry: Any) -> Any:
    """The logged-in account's user id (client_id / created_by_user).

    Read from the user object the verification response echoed back and that we
    stored at login (AuthUser carries ``user_id``).
    """
    user = entry.data.get(CONF_USER) or {}
    if isinstance(user, dict):
        for k in ("user_id", "id", "_id", "userId"):
            if user.get(k) not in (None, ""):
                return user[k]
    return None


def _plus_minutes(hhmm: Any, minutes: Any) -> str | None:
    """'20:00' + 60 -> '21:00'. None on bad input."""
    try:
        base = datetime.strptime(str(hhmm)[:5], "%H:%M")
        return (base + timedelta(minutes=int(minutes))).strftime("%H:%M")
    except (ValueError, TypeError):
        return None


def _pick_court_id(slots: Any, start_time: str) -> Any:
    """A concrete courtId whose free times include start_time.

    availble-slots: {"courts":[{"courtId":N,"availbleTimeSlot":["18:00:00",...]}]}.
    A booking needs a real court_id (the availability aggregate carries none).
    """
    want = str(start_time)[:5]
    courts = slots.get("courts") if isinstance(slots, dict) else None
    if isinstance(courts, list):
        for court in courts:
            if not isinstance(court, dict):
                continue
            times = court.get("availbleTimeSlot") or court.get("availableTimeSlot") or []
            if isinstance(times, list) and any(str(t)[:5] == want for t in times):
                cid = court.get("courtId") or court.get("court_id") or court.get("id")
                if cid is not None:
                    return cid
    return None


def _extract_price(priced: Any) -> Any:
    """Price from a check-price response (price, else fullPrice)."""
    if isinstance(priced, dict):
        for k in ("price", "fullPrice", "totalPrice", "finalPrice", "amount"):
            if priced.get(k) not in (None, ""):
                return priced[k]
        for wrap in ("data", "result"):
            inner = priced.get(wrap)
            if isinstance(inner, dict):
                got = _extract_price(inner)
                if got is not None:
                    return got
    return None


def _charging_default(settings: Any) -> tuple[Any, Any]:
    """Best-effort (chargingTypeId, is_paid_reservation) from a club's settings.

    The club's paymentOptions drive the charge type; which one is the user's
    choice, so this only offers a single/first option as a default. Returns
    (None, None) when it cannot tell — then a real booking stays blocked until a
    chargingTypeId is supplied, rather than guessing a payment method.
    """
    def options(s: Any) -> list[dict[str, Any]]:
        if isinstance(s, dict):
            for k in ("paymentOptions", "chargingOptions", "chargingTypes", "options"):
                v = s.get(k)
                if isinstance(v, list):
                    return [x for x in v if isinstance(x, dict)]
            for wrap in ("data", "result", "settings"):
                if isinstance(s.get(wrap), dict):
                    got = options(s[wrap])
                    if got:
                        return got
        return []
    opts = options(settings)
    if len(opts) == 1:  # only auto-pick when there is exactly one option
        o = opts[0]
        ct = o.get("chargingTypeId") or o.get("id") or o.get("_id")
        is_paid = o.get("is_paid_reservation", o.get("isPaid"))
        return ct, is_paid
    return None, None


async def prepare_booking(entry: Any, params: dict[str, Any]) -> dict[str, Any]:
    """Fill the runtime-sourced booking values in the app's own pattern.

    Reads only (no booking): the account's user id, a concrete court_id
    (availble-slots), a default chargingTypeId (booking settings, only if a single
    option), and the price (check-price). booking_type / gameType stay as given
    (user/club choices). Any value it cannot resolve is left absent, and the
    guard then refuses a real booking rather than guessing. All failures are soft:
    enrichment never raises, so a dry run still returns the best body it can.
    """
    client = entry.runtime_data.client
    p = dict(params)

    uid = _account_user_id(entry)
    if uid is not None:
        p.setdefault("user_id", uid)
        p.setdefault("client_id", uid)
        p.setdefault("created_by_user", uid)

    p.setdefault("start_date", p.get("date"))
    p.setdefault("end_date", p.get("date"))
    start = p.get("start_time") or p.get("time")
    if start and p.get("end_time") in (None, ""):
        end = _plus_minutes(start, p.get("duration", 60))
        if end:
            p["end_time"] = end

    if p.get("court_id") in (None, "") and p.get("club_id") and p.get("date") and start:
        try:
            slots = await client.async_available_slots(
                p["club_id"], p["date"], p.get("duration", 60), p.get("court_type"), from_time=start)
            cid = _pick_court_id(slots, start)
            if cid is not None:
                p["court_id"] = cid
        except LazuzError as err:
            _LOGGER.debug("court lookup for booking failed: %s", err)

    if p.get("club_id"):
        # Cancellation window: the app reads cancelation_time from club-settings
        # (verified against the APK: results.cancelation_time), so fetch it there.
        try:
            hours = cancelation_hours(await client.async_club_settings(p["club_id"]))
        except LazuzError as err:
            _LOGGER.debug("club-settings lookup failed: %s", err)
        else:
            if hours is not None:
                p.setdefault("cancelation_hours", hours)
        # Payment methods for a booking come from /users/payment-options/ in the
        # app (AvailablePaymentOptions: creditCard / tickets / walletCredit), NOT
        # from a per-club settings endpoint. Fetch them best-effort for reference.
        # The charge type is NOT derived here, so the guard keeps a real booking
        # blocked until a chargingTypeId is supplied — the exact payment combo
        # (and the full PaymentOptionsRequest query) is confirmed only by the
        # first real booking.
        try:
            opts_query = {k: p.get(k) for k in ("club_id", "court_id", "date", "duration")}
            opts = await client.async_get_payment_options(
                {k: v for k, v in opts_query.items() if v is not None})
            data = opts.get("data") if isinstance(opts, dict) else None
            if isinstance(data, dict):
                p.setdefault("payment_options", {
                    k: data.get(k) for k in ("creditCard", "tickets", "walletCredit")})
        except LazuzError as err:
            _LOGGER.debug("payment-options lookup failed: %s", err)

    # The price is per-account and per-slot: the app always asks the server
    # (check-price) for the price THIS account pays, which reflects membership.
    # A caller-supplied price (e.g. a dashboard's indicative number) is never
    # trusted for the booking confirmation — we fetch the real one and let it
    # win. If check-price can't be reached we drop the supplied value rather
    # than show a possibly-wrong number as if it were real; the confirmation
    # then says the price is unknown.
    if p.get("club_id") and start:
        try:
            reservation = build_reservation_payload(p)["reservation"]
            p["price"] = _extract_price(await client.async_check_price(reservation))
        except LazuzError as err:
            _LOGGER.debug("check-price lookup failed: %s", err)
            p["price"] = None

    return p


async def price_for_slot(entry: Any, slot: dict[str, Any], date: Any) -> Any:
    """The account's own price for one availability slot, via check-price.

    GET /users/reservations/actions/check-price is a pure price query (verified
    a Dio GET in the app: no booking, no hold, no account side effect). Returns
    the price this account would pay for the slot, or None if it can't be read.
    """
    start = slot.get("time")
    if not start:
        return None
    p: dict[str, Any] = {
        "club_id": slot.get("club_id"),
        "court_id": slot.get("court_id"),
        "court_type": slot.get("court_type"),
        "date": date,
        "start_date": date,
        "end_date": date,
        "start_time": start,
        "end_time": _plus_minutes(start, slot.get("duration", 60)),
        "duration": slot.get("duration", 60),
    }
    uid = _account_user_id(entry)
    if uid is not None:
        p["user_id"] = uid
        p["client_id"] = uid
        p["created_by_user"] = uid
    try:
        reservation = build_reservation_payload(p)["reservation"]
        return _extract_price(await entry.runtime_data.client.async_check_price(reservation))
    except LazuzError as err:
        _LOGGER.debug("check-price for club %s failed: %s", slot.get("club_id"), err)
        return None


async def attach_prices_per_club(entry: Any, options: list[dict[str, Any]], date: Any) -> None:
    """Fill a per-club price for clubs whose availability carried none.

    The availability list often has no price (the server does not put one there;
    the app only learns the price when you go to book). To show a real price, ask
    check-price ONCE per club — a representative slot, the account's own price —
    and apply it to that club's slots. Clubs that already have a price are left as
    they are, and a club whose price can't be read keeps None (shown as nothing,
    never a stand-in). Mutates ``options`` in place.
    """
    by_club: dict[Any, list[dict[str, Any]]] = {}
    for o in options:
        by_club.setdefault(o.get("club_id"), []).append(o)
    for opts in by_club.values():
        if any(o.get("price") not in (None, "") for o in opts):
            continue
        price = await price_for_slot(entry, opts[0], date)
        if price is None:
            continue
        for o in opts:
            o["price"] = price


class LazuzBookingManager:
    """Holds pending confirmation requests and executes only confirmed ones."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._pending: dict[str, PendingAction] = {}
        self._timers: dict[str, Any] = {}
        self._unsub_event: Any = None

    @callback
    def async_setup(self) -> None:
        """Start listening for the mobile app's notification-action events."""
        if self._unsub_event is None:
            self._unsub_event = self.hass.bus.async_listen(
                EVENT_MOBILE_APP_NOTIFICATION_ACTION, self._on_action
            )

    @callback
    def async_unload(self) -> None:
        if self._unsub_event is not None:
            self._unsub_event()
            self._unsub_event = None
        for cancel in self._timers.values():
            cancel()
        self._timers.clear()
        self._pending.clear()

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    async def async_create_request(
        self,
        *,
        action: str,
        entry_id: str,
        params: dict[str, Any],
        summary: str,
        dry_run: bool,
        notify_service: str | None,
    ) -> dict[str, Any]:
        """Register a pending action and push a confirm/dismiss notification."""
        if not notify_service:
            raise HomeAssistantError(
                "No notify service is configured for Lazuz confirmations. Set one "
                "in this account's options (Settings > Devices & Services > Lazuz)."
            )
        request_id = uuid.uuid4().hex
        req = PendingAction(
            request_id=request_id,
            action=action,
            entry_id=entry_id,
            params=dict(params),
            summary=summary,
            dry_run=dry_run,
            expires=time.time() + _TTL_SECONDS,
        )
        self._pending[request_id] = req
        self._timers[request_id] = async_call_later(
            self.hass, _TTL_SECONDS, partial(self._expire, request_id)
        )
        await self._fire_notification(req, notify_service)
        _LOGGER.debug("Lazuz %s request created, awaiting phone confirmation", action)
        return {
            "request_id": request_id,
            "action": action,
            "summary": summary,
            "dry_run": dry_run,
            "expires_in_seconds": int(_TTL_SECONDS),
            "status": "awaiting_confirmation",
        }

    async def _fire_notification(self, req: PendingAction, notify_service: str) -> None:
        service = notify_service.split(".", 1)[-1]  # accept "notify.x" or "x"
        payload: dict[str, Any] = {
            "title": "Lazuz",
            "message": f"[הרצת ניסיון] {req.summary}" if req.dry_run else req.summary,
            "data": {
                "tag": f"lazuz_{req.request_id}",
                "actions": [
                    {"action": f"{ACTION_CONFIRM}_{req.confirm_token}",
                     "title": "אשר", "authenticationRequired": True},
                    {"action": f"{ACTION_DISMISS}_{req.confirm_token}",
                     "title": "בטל", "destructive": True},
                ],
            },
        }
        await self.hass.services.async_call("notify", service, payload, blocking=True)

    @callback
    def _expire(self, request_id: str, _now: Any = None) -> None:
        self._pending.pop(request_id, None)
        self._timers.pop(request_id, None)

    def _take(self, token: str) -> PendingAction | None:
        """Consume the pending request this confirmation token belongs to."""
        req = next(
            (r for r in self._pending.values()
             if secrets.compare_digest(r.confirm_token.encode(), token.encode())),
            None,
        )
        if req is None:
            return None
        self._pending.pop(req.request_id, None)
        cancel = self._timers.pop(req.request_id, None)
        if cancel:
            cancel()
        return req

    async def _on_action(self, event: Any) -> None:
        action = str(event.data.get("action") or "")
        confirm = action.startswith(f"{ACTION_CONFIRM}_")
        dismiss = action.startswith(f"{ACTION_DISMISS}_")
        if not (confirm or dismiss):
            return
        prefix = ACTION_CONFIRM if confirm else ACTION_DISMISS
        req = self._take(action[len(prefix) + 1:])
        if req is None:
            _LOGGER.debug("Lazuz confirmation for an unknown or expired request")
            return
        if dismiss:
            _LOGGER.debug("Lazuz %s request dismissed by the user", req.action)
            return
        if req.expires < time.time():
            _LOGGER.debug("Lazuz %s request expired before confirmation", req.action)
            return
        await self.async_execute(req)

    async def async_execute(self, req: PendingAction) -> Any:
        """Run a confirmed request against ONLY its own account's token."""
        entry = self.hass.config_entries.async_get_entry(req.entry_id)
        if entry is None or not getattr(entry, "runtime_data", None):
            _LOGGER.warning(
                "Confirmed Lazuz %s skipped: its account is no longer loaded", req.action
            )
            return None
        if req.dry_run:
            # Checked once, before any action, so no action can forget it.
            _LOGGER.info("Lazuz DRY-RUN %s confirmed — nothing was done", req.action)
            would_send = build_reservation_payload(req.params) if req.action == "book" else req.params
            return {"dry_run": True, "action": req.action, "would_send": would_send}
        client = entry.runtime_data.client
        if req.action == "cancel":
            result = await client.async_cancel_reservation(
                req.params["res_id"], req.params.get("refund_to_credit_card", True))
            _LOGGER.info("Lazuz cancellation executed after user confirmation")
            return result
        if req.action == "reject_payment":
            result = await client.async_reject_payment_request(req.params["payment_id"])
            _LOGGER.info("Lazuz payment request rejected after user confirmation")
            return result
        if req.action == "pay":
            result = await client.async_pay_reservation(
                req.params["res_id"], req.params.get("ticket_credit"))
            _LOGGER.info("Lazuz reservation PAID after user confirmation")
            return result
        if req.action == "open_door":
            result = await client.async_open_door(req.params["club_id"], req.params.get("res_id"))
            _LOGGER.info("Lazuz door opened after user confirmation")
            return result
        if req.action == "approve_payment":
            result = await client.async_approve_payment_request(req.params["payment_request"])
            _LOGGER.info("Lazuz payment request APPROVED (paid) after user confirmation")
            return result
        if req.action == "book":
            payload = build_reservation_payload(req.params)
            missing = _missing_for_real_booking(req.params)
            if missing:
                # Never send a real, money-moving booking with guessed/absent values.
                _LOGGER.warning("Lazuz real booking refused: payload incomplete")
                raise HomeAssistantError(
                    "Real Lazuz booking is not enabled yet: the create payload still "
                    "needs " + ", ".join(missing) + " (from the account, the club's "
                    "charging/booking settings, the sport selection and check-price). "
                    "Nothing was booked."
                )
            result = await client.async_create_reservation(payload)
            _LOGGER.info("Lazuz booking executed after user confirmation")
            return result
        _LOGGER.warning("Unknown Lazuz pending action; ignored")
        return None


def confirmation_service(entry: Any, requested: str | None = None) -> str | None:
    """The notify service an account's confirmations go to.

    Only the service set in the account's own options is ever used. A caller may
    still name one, but naming a different one is refused: otherwise whoever makes
    a request could send its confirmation to their own phone.
    """
    configured = str(entry.options.get(CONF_NOTIFY_SERVICE) or "").strip()
    if not configured:
        return None
    if requested and requested.split(".", 1)[-1] != configured.split(".", 1)[-1]:
        raise HomeAssistantError(
            "Lazuz confirmations go only to the notify service set in the account's "
            "options; 'notify_target' names a different one."
        )
    return configured


async def request_open_door(
    hass: HomeAssistant, entry: Any, club_id: Any, res_id: Any = None, *, dry_run: bool = False
) -> dict[str, Any]:
    """Ask the account's owner to confirm opening a club door (service and button)."""
    label = account_label(entry) or entry.title
    return await get_manager(hass).async_create_request(
        action="open_door", entry_id=entry.entry_id,
        params={"club_id": club_id, "res_id": res_id},
        summary=f"לפתוח את הדלת במועדון {club_id}? (חשבון: {label})",
        dry_run=dry_run, notify_service=confirmation_service(entry),
    )


def get_manager(hass: HomeAssistant) -> LazuzBookingManager:
    """Return the shared booking manager, creating it on first use."""
    store = hass.data.setdefault(DOMAIN, {})
    mgr: LazuzBookingManager | None = store.get("booking")
    if mgr is None:
        mgr = LazuzBookingManager(hass)
        store["booking"] = mgr
    return mgr
