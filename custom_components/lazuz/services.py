"""Lazuz service registration and handlers."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, cast

import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util

from .api import LazuzError
from ._parse import (
    cancel_by_time,
    has_payload_data,
    payment_requests,
    safe_shape,
    standby_entries,
)
from ._resolve import (
    _collect_reservations,
    _first_runtime,
    _loaded_entries,
    _reservation_deadline,
    _resolve_entry,
    _resolve_runtime,
    collect_wallets,
    find_payment_request,
    payment_summary,
    reservation_summary,
)
from ._search import (
    _dedup_options,
    _favorite_club_ids,
    _resolve_court_type,
    enrich_cancellation,
    search_city,
    search_known_clubs,
    search_nearby,
)
from .booking import (
    attach_prices_per_club,
    confirmation_service,
    get_manager,
    prepare_booking,
    request_open_door,
)
from .const import DOMAIN
from .entity import account_label

_LOGGER = logging.getLogger(__name__)

# The household plays only at the three Azor clubs; standby is per-club (the GET
# needs a clubId), so a cross-club "my standby" view queries these by default.
AZOR_CLUB_IDS = ("136", "137", "270")

SERVICES = (
    "find_court", "query_availability", "query_reservations", "cancel_reservation",
    "open_door", "get_charging_url", "pay_reservation", "request_book",
    "request_cancel", "get_wallets", "query_standby",
    "query_split_payment", "request_approve_payment", "request_reject_payment",
)


def async_unregister_services(hass: HomeAssistant) -> None:
    for svc in SERVICES:
        if hass.services.has_service(DOMAIN, svc):
            hass.services.async_remove(DOMAIN, svc)


def async_register_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, "find_court"):
        return

    async def _find_court(call: ServiceCall) -> ServiceResponse:
        # Which courts are free is the same for everyone, but the PRICE is
        # per-account (the app shows ClubSlots.rentPrice, which the server
        # personalises to the logged-in user: a member of a municipal club sees
        # the subsidised price, a non-member sees the general one or none). So
        # when a viewer is named — e.g. a per-account dashboard — fetch as that
        # account, so its prices are the viewer's own. Without one, any loaded
        # account is fine for a plain availability search.
        account = call.data.get("account")
        entry = _resolve_entry(hass, account)  # account None -> first loaded account
        rt = entry.runtime_data
        client, coordinator = rt.client, rt.coordinator
        sport = call.data.get("sport")
        date = call.data["date"]
        duration = str(call.data.get("duration", 60))
        time_from = call.data.get("time_from")
        time_to = call.data.get("time_to")
        court_type, category = _resolve_court_type(coordinator, sport)

        lat = call.data.get("lat")
        lng = call.data.get("lng")
        explicit_club = call.data.get("club_id")
        city = call.data.get("city")
        # A specific club or a named place overrides the favorites default.
        favs = [] if (explicit_club or city) else _favorite_club_ids(coordinator)
        # "find me a court near me": default to HA's own home location.
        if not explicit_club and not city and not favs and (lat is None or lng is None):
            lat = hass.config.latitude if lat is None else lat
            lng = hass.config.longitude if lng is None else lng

        clubs_found: list[dict[str, Any]] = []
        options: list[dict[str, Any]] = []
        errors: list[str] = []
        if explicit_club:
            options, errors = await search_known_clubs(
                client, [explicit_club], court_type=court_type, date=date,
                duration=duration, time_from=time_from, time_to=time_to)
        elif city:
            # Named place: the app's own search box (/client-app/search), overriding
            # favorites and the home default.
            clubs_found, options, errors = await search_city(
                client, city, court_type=court_type, category=category, date=date,
                duration=duration, time_from=time_from, time_to=time_to,
                check_nearest=call.data.get("check_nearest", 15))
        elif lat is not None and lng is not None:
            clubs_found, options, errors = await search_nearby(
                client, lat=lat, lng=lng, court_type=court_type, category=category,
                date=date, duration=duration, time_from=time_from, time_to=time_to,
                check_nearest=call.data.get("check_nearest", 15))
        else:
            options, errors = await search_known_clubs(
                client, favs, court_type=court_type, date=date, duration=duration,
                time_from=time_from, time_to=time_to)

        options = _dedup_options(options)
        options.sort(key=lambda o: (o.get("distance") if isinstance(o.get("distance"), (int, float)) else 1e12,
                                    o.get("time") or ""))
        # Opt-in: fetch each candidate club's cancellation window (booking
        # settings), only for the clubs that have slots. Off by default so a
        # plain search keeps the app's exact call pattern.
        if call.data.get("with_cancellation") and options:
            await enrich_cancellation(client, options, clubs_found, date)
        # Opt-in: fill the account's own price per club via check-price (one call
        # per club) when the availability list carried none. Off by default so a
        # plain/nearby search keeps the app's exact call pattern; the per-account
        # dashboard turns it on for its handful of clubs.
        if call.data.get("with_price") and options:
            await attach_prices_per_club(entry, options, date)
        return cast("ServiceResponse", {
            "query": {"sport": sport, "court_type": court_type, "category": category, "date": date,
                      "time_from": time_from, "time_to": time_to, "duration": duration,
                      "city": city, "lat": lat, "lng": lng},
            "count": len(options),
            "clubs_found": clubs_found,
            "options": options,
            "errors": errors,
        })

    async def _query_availability(call: ServiceCall) -> ServiceResponse:
        rt = _first_runtime(hass)
        slots = await rt.client.async_available_slots(
            call.data["club_id"], call.data["date"], str(call.data.get("duration", 60)),
            call.data.get("court_type"),
        )
        return {"slots": slots}

    async def _open_door(call: ServiceCall) -> ServiceResponse:
        """Create a door-opening REQUEST — opens nothing until the owner taps Confirm."""
        entry = _resolve_entry(hass, call.data.get("account"), require_explicit=True)
        return await request_open_door(
            hass, entry, call.data["club_id"], call.data.get("res_id"),
            dry_run=bool(call.data.get("dry_run", False)))

    async def _get_charging_url(call: ServiceCall) -> ServiceResponse:
        rt = _resolve_runtime(hass, call.data.get("account"), require_explicit=True)
        url = await rt.client.async_get_charging_url(call.data.get("club_id", "15"))
        return {"result": url}

    async def _pay_reservation(call: ServiceCall) -> ServiceResponse:
        """Create a payment REQUEST — pays nothing until the owner taps Confirm."""
        entry = _resolve_entry(hass, call.data.get("account"), require_explicit=True)
        label = account_label(entry) or entry.title
        res_id = call.data["res_id"]
        return await get_manager(hass).async_create_request(
            action="pay", entry_id=entry.entry_id,
            params={"res_id": res_id, "ticket_credit": call.data.get("ticket_credit")},
            summary=f"לשלם על הזמנה? (חשבון: {label})\n{reservation_summary(entry, res_id)}",
            dry_run=bool(call.data.get("dry_run", False)),
            notify_service=confirmation_service(entry),
        )

    async def _query_reservations(call: ServiceCall) -> ServiceResponse:
        """All upcoming reservations across every account, each tagged by owner.

        Both household members see both accounts' bookings (Omer's choice), so
        each row carries ``account`` = the owner's label, making whose-is-whose
        unambiguous. Rows also carry ``is_partner`` and ``booked_by`` for games
        someone else booked and invited the account to. Each account's own token
        already fetched its own lists; this
        only merges them for display.
        """
        include_past = bool(call.data.get("include_past", False))
        wanted = call.data.get("account")
        entries = [_resolve_entry(hass, wanted)] if wanted else _loaded_entries(hass)
        rows = _collect_reservations(entries, datetime.now(timezone.utc), include_past)
        return cast("ServiceResponse", {"count": len(rows), "reservations": rows})

    async def _get_wallets(call: ServiceCall) -> ServiceResponse:
        """Each account's Lazuz wallet balances, per club, tagged by owner (read-only).

        Fetched on demand only — one GET /users/wallet per account, like the app's
        wallet screen — with no background polling. Each account is read with its
        own token; both members see both accounts' balances (Omer's choice), so
        every row is labelled by owner.
        """
        wanted = call.data.get("account")
        entries = [_resolve_entry(hass, wanted)] if wanted else _loaded_entries(hass)
        return cast("ServiceResponse", await collect_wallets(entries))

    async def _query_standby(call: ServiceCall) -> ServiceResponse:
        """Waiting-list (standby) entries — read-only, fetched on demand.

        No background polling (like the wallet screen). Standby is per-club in
        the app (GET /client-app/standby needs a clubId), so this queries the
        given club, else the household's Azor clubs, each account with its own
        token. A response that carries data but yields no rows is logged as a
        warning (unexpected shape) rather than silently dropped. Read-only:
        joining or leaving a list is a separate request-only action.
        """
        wanted = call.data.get("account")
        entries = [_resolve_entry(hass, wanted)] if wanted else _loaded_entries(hass)
        club_ids = [str(call.data["club_id"])] if call.data.get("club_id") else list(AZOR_CLUB_IDS)
        now = datetime.now(timezone.utc)
        from_date = call.data.get("from_date") or now.date().isoformat()
        to_date = call.data.get("to_date") or (now + timedelta(days=14)).date().isoformat()
        rows: list[dict[str, Any]] = []
        errors: list[str] = []
        for e in entries:
            label = account_label(e) or e.title
            for cid in club_ids:
                try:
                    payload = await e.runtime_data.client.async_get_standby(cid, from_date, to_date)
                except LazuzError as err:
                    errors.append(f"{label}/{cid}: {err}")
                    continue
                parsed = standby_entries(payload)
                _LOGGER.debug("standby club %s shape=%s rows=%d", cid, safe_shape(payload), len(parsed))
                if not parsed and has_payload_data(payload):
                    _LOGGER.warning(
                        "standby: club %s returned data but no rows parsed; shape=%s",
                        cid, safe_shape(payload))
                for row in parsed:
                    rows.append({"account": label, "account_entry_id": e.entry_id, **row})
        return cast("ServiceResponse", {"count": len(rows), "standby": rows, "errors": errors})

    async def _query_split_payment(call: ServiceCall) -> ServiceResponse:
        """Pending payment requests (split-payment "pay your share" and the like),
        read-only, on demand (no polling).

        Mirrors the app's reservations screen, which lists these from
        GET /client-app/user/subscription/payment/approve (getPaymentRequestes ->
        Payment.getSubscriptionForApproval) as PaymentRequestModel rows. Approving
        pays money and rejecting declines, so each is a SEPARATE confirmed action
        (request_approve_payment / request_reject_payment) — never done here. Names
        are shown as the app shows them; phone/address/email are never returned.
        """
        wanted = call.data.get("account")
        entries = [_resolve_entry(hass, wanted)] if wanted else _loaded_entries(hass)
        rows: list[dict[str, Any]] = []
        errors: list[str] = []
        for e in entries:
            label = account_label(e) or e.title
            try:
                payload = await e.runtime_data.client.async_get_payment_requests()
            except LazuzError as err:
                errors.append(f"{label}: {err}")
                continue
            parsed = payment_requests(payload)
            _LOGGER.debug("payment-requests %s shape=%s rows=%d", label, safe_shape(payload), len(parsed))
            if not parsed and has_payload_data(payload):
                _LOGGER.warning(
                    "payment-requests: %s returned data but no rows parsed; shape=%s",
                    label, safe_shape(payload))
            for row in parsed:
                rows.append({"account": label, "account_entry_id": e.entry_id, **row})
        return cast("ServiceResponse", {"count": len(rows), "payment_requests": rows, "errors": errors})

    async def _request_approve_payment(call: ServiceCall) -> ServiceResponse:
        """Create an APPROVE (pay) REQUEST for a payment request — pushes a confirm
        notification, pays nothing. The payment runs only if the account owner taps
        Confirm, and defaults to a dry run: the first real payment is the owner's to
        make and tap, like the first real booking.
        """
        entry = _resolve_entry(hass, call.data.get("account"), require_explicit=True)
        label = account_label(entry) or entry.title
        notify_service = confirmation_service(entry, call.data.get("notify_target"))
        row = await find_payment_request(entry, call.data["payment_request"])
        summary = f"לאשר ולשלם בקשת תשלום? (חשבון: {label})\n{payment_summary(row)}"
        return await get_manager(hass).async_create_request(
            action="approve_payment", entry_id=entry.entry_id,
            params={"payment_request": call.data["payment_request"]}, summary=summary,
            dry_run=bool(call.data.get("dry_run", True)), notify_service=notify_service,
        )

    async def _request_reject_payment(call: ServiceCall) -> ServiceResponse:
        """Create a DECLINE REQUEST for a payment request — pushes a confirm
        notification, declines nothing until the account owner taps Confirm.
        """
        entry = _resolve_entry(hass, call.data.get("account"), require_explicit=True)
        label = account_label(entry) or entry.title
        notify_service = confirmation_service(entry, call.data.get("notify_target"))
        row = await find_payment_request(entry, call.data["payment_id"])
        summary = f"לדחות בקשת תשלום? (חשבון: {label})\n{payment_summary(row)}"
        return await get_manager(hass).async_create_request(
            action="reject_payment", entry_id=entry.entry_id,
            params={"payment_id": call.data["payment_id"]}, summary=summary,
            dry_run=bool(call.data.get("dry_run", False)), notify_service=notify_service,
        )

    async def _request_book(call: ServiceCall) -> ServiceResponse:
        """Create a booking REQUEST — pushes a confirm notification, books nothing.

        The reservation is created only if the account owner taps "Confirm" on the
        phone, within a few minutes. Defaults to a dry run until the create payload
        is verified against the app (see booking.build_reservation_payload).
        """
        entry = _resolve_entry(hass, call.data.get("account"), require_explicit=True)
        label = account_label(entry) or entry.title
        sport = call.data.get("sport") or "מגרש"
        # The name is the caller's text; the id is what gets booked, so show both.
        club_id = call.data["club_id"]
        club = f"{call.data['club_name']} (מס' {club_id})" if call.data.get("club_name") else f"מועדון {club_id}"
        date = call.data["date"]
        tstart = call.data["time"]
        summary = f"להזמין {sport} ב-{club}, {date} בשעה {tstart}? (חשבון: {label})"
        params = {
            "club_id": call.data.get("club_id"),
            "court_id": call.data.get("court_id"),
            "court_type": call.data.get("court_type"),
            "date": date,
            "start_time": tstart,
            "duration": call.data.get("duration", 60),
            "price": call.data.get("price"),
            "title": call.data.get("title", ""),
            # user/club choices — passed through when given, else left for the guard
            "booking_type": call.data.get("booking_type"),
            "gameType": call.data.get("game_type"),
            "chargingTypeId": call.data.get("charging_type_id"),
        }
        # Fill the runtime-sourced values in the app's own pattern (reads only:
        # user id, concrete court_id, charging default, cancellation window,
        # check-price). Never books.
        notify_service = confirmation_service(entry, call.data.get("notify_target"))
        params = await prepare_booking(entry, params)
        price = params.get("price")
        summary += f"\nמחיר: {price} ₪" if price not in (None, "") else "\nמחיר: לא ידוע"
        # Show the cancellation policy up front, as the app does before booking.
        hours = params.get("cancelation_hours")
        deadline = cancel_by_time(date, tstart, hours)
        if deadline is not None:
            summary += f"\nניתן יהיה לבטל עד {deadline:%d/%m %H:%M}"
            if hours:
                summary += f" (עד {hours} שעות לפני)"
        return await get_manager(hass).async_create_request(
            action="book", entry_id=entry.entry_id, params=params, summary=summary,
            dry_run=bool(call.data.get("dry_run", True)), notify_service=notify_service,
        )

    async def _request_cancel(call: ServiceCall) -> ServiceResponse:
        """Create a cancellation REQUEST — pushes a confirm notification, cancels nothing.

        The cancellation runs only if the account owner taps "Confirm".
        """
        entry = _resolve_entry(hass, call.data.get("account"), require_explicit=True)
        label = account_label(entry) or entry.title
        # Show the cancel-by deadline, read from the reservation itself (the app's
        # own cancel_until field) — a warning if the window has already passed.
        res_id = str(call.data["res_id"])
        summary = f"לבטל הזמנה? (חשבון: {label})\n{reservation_summary(entry, res_id)}"
        deadline = _reservation_deadline(entry, res_id)
        if deadline is not None:
            local = dt_util.as_local(deadline)
            if dt_util.utcnow() < deadline:
                summary += f"\nניתן לבטל עד {local:%d/%m %H:%M}"
            else:
                summary += f"\n⚠️ חלון הביטול עבר ({local:%d/%m %H:%M})"
        notify_service = confirmation_service(entry, call.data.get("notify_target"))
        # The app sends refundToCreditCard with every cancel (default on = to the
        # card). Carry the user's choice through; default True to match the app.
        refund_to_credit_card = bool(call.data.get("refund_to_credit_card", True))
        where = "לכרטיס" if refund_to_credit_card else "לארנק"
        summary += f"\nהחזר {where}"
        return await get_manager(hass).async_create_request(
            action="cancel", entry_id=entry.entry_id,
            params={"res_id": call.data["res_id"],
                    "refund_to_credit_card": refund_to_credit_card},
            summary=summary,
            dry_run=bool(call.data.get("dry_run", False)), notify_service=notify_service,
        )

    reg = hass.services.async_register
    reg(DOMAIN, "find_court", _find_court, schema=vol.Schema({
        vol.Optional("account"): cv.string,
        vol.Optional("sport"): cv.string,
        vol.Required("date"): cv.string,
        vol.Optional("time_from"): cv.string,
        vol.Optional("time_to"): cv.string,
        vol.Optional("duration"): cv.string,
        vol.Optional("club_id"): cv.string,
        vol.Optional("city"): cv.string,
        vol.Optional("lat"): vol.Coerce(float),
        vol.Optional("lng"): vol.Coerce(float),
        vol.Optional("check_nearest"): vol.Coerce(int),
        vol.Optional("with_cancellation"): cv.boolean,
        vol.Optional("with_price"): cv.boolean,
    }), supports_response=SupportsResponse.ONLY)
    reg(DOMAIN, "query_availability", _query_availability, schema=vol.Schema({
        vol.Required("club_id"): cv.string, vol.Required("date"): cv.string,
        vol.Optional("duration"): cv.string, vol.Optional("court_type"): cv.string,
    }), supports_response=SupportsResponse.ONLY)
    cancel_schema = vol.Schema({
        vol.Optional("account"): cv.string,
        vol.Required("res_id"): cv.string,
        vol.Optional("refund_to_credit_card"): cv.boolean,
        vol.Optional("dry_run"): cv.boolean,
        vol.Optional("notify_target"): cv.string,
    })
    # The older name of request_cancel: the same request, the same phone tap.
    reg(DOMAIN, "cancel_reservation", _request_cancel, schema=cancel_schema,
        supports_response=SupportsResponse.OPTIONAL)
    reg(DOMAIN, "open_door", _open_door,
        schema=vol.Schema({vol.Required("club_id"): cv.string, vol.Optional("res_id"): cv.string,
                           vol.Optional("account"): cv.string, vol.Optional("dry_run"): cv.boolean}),
        supports_response=SupportsResponse.OPTIONAL)
    reg(DOMAIN, "get_charging_url", _get_charging_url,
        schema=vol.Schema({vol.Optional("club_id"): cv.string, vol.Optional("account"): cv.string}),
        supports_response=SupportsResponse.ONLY)
    reg(DOMAIN, "pay_reservation", _pay_reservation,
        schema=vol.Schema({vol.Required("res_id"): cv.string, vol.Optional("ticket_credit"): cv.string,
                           vol.Optional("account"): cv.string, vol.Optional("dry_run"): cv.boolean}),
        supports_response=SupportsResponse.OPTIONAL)
    reg(DOMAIN, "query_reservations", _query_reservations, schema=vol.Schema({
        vol.Optional("account"): cv.string, vol.Optional("include_past"): cv.boolean,
    }), supports_response=SupportsResponse.ONLY)
    reg(DOMAIN, "get_wallets", _get_wallets, schema=vol.Schema({
        vol.Optional("account"): cv.string,
    }), supports_response=SupportsResponse.ONLY)
    reg(DOMAIN, "query_standby", _query_standby, schema=vol.Schema({
        vol.Optional("account"): cv.string, vol.Optional("club_id"): cv.string,
        vol.Optional("from_date"): cv.string, vol.Optional("to_date"): cv.string,
    }), supports_response=SupportsResponse.ONLY)
    reg(DOMAIN, "query_split_payment", _query_split_payment, schema=vol.Schema({
        vol.Optional("account"): cv.string,
    }), supports_response=SupportsResponse.ONLY)
    reg(DOMAIN, "request_approve_payment", _request_approve_payment, schema=vol.Schema({
        vol.Optional("account"): cv.string,
        vol.Required("payment_request"): cv.string,
        vol.Optional("dry_run"): cv.boolean,
        vol.Optional("notify_target"): cv.string,
    }), supports_response=SupportsResponse.OPTIONAL)
    reg(DOMAIN, "request_reject_payment", _request_reject_payment, schema=vol.Schema({
        vol.Optional("account"): cv.string,
        vol.Required("payment_id"): cv.string,
        vol.Optional("dry_run"): cv.boolean,
        vol.Optional("notify_target"): cv.string,
    }), supports_response=SupportsResponse.OPTIONAL)
    reg(DOMAIN, "request_book", _request_book, schema=vol.Schema({
        vol.Optional("account"): cv.string,
        vol.Optional("sport"): cv.string,
        vol.Required("club_id"): cv.string,
        vol.Optional("club_name"): cv.string,
        vol.Optional("court_id"): cv.string,
        vol.Optional("court_type"): cv.string,
        vol.Required("date"): cv.string,
        vol.Required("time"): cv.string,
        vol.Optional("duration"): cv.string,
        vol.Optional("price"): cv.string,
        vol.Optional("title"): cv.string,
        vol.Optional("booking_type"): cv.string,
        vol.Optional("game_type"): cv.string,
        vol.Optional("charging_type_id"): cv.string,
        vol.Optional("dry_run"): cv.boolean,
        vol.Optional("notify_target"): cv.string,
    }), supports_response=SupportsResponse.OPTIONAL)
    reg(DOMAIN, "request_cancel", _request_cancel, schema=cancel_schema,
        supports_response=SupportsResponse.OPTIONAL)
