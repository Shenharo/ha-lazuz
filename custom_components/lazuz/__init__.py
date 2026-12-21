"""The Lazuz integration."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, cast

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import LazuzClient
from ._parse import as_list, reservation_start, reservation_title
from .booking import get_manager, prepare_booking
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_BASE_URL,
    CONF_DEVICE_ID,
    CONF_LABEL,
    CONF_NAME,
    CONF_NOTIFY_SERVICE,
    CONF_PHONE,
    CONF_REFRESH_TOKEN,
    DEFAULT_BASE,
    DOMAIN,
)
from .coordinator import LazuzCoordinator
from .entity import account_label

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.BINARY_SENSOR, Platform.BUTTON, Platform.CALENDAR, Platform.SENSOR]


@dataclass
class LazuzRuntimeData:
    client: LazuzClient
    coordinator: LazuzCoordinator


type LazuzConfigEntry = ConfigEntry[LazuzRuntimeData]


async def async_setup_entry(hass: HomeAssistant, entry: LazuzConfigEntry) -> bool:
    client = LazuzClient(
        async_get_clientsession(hass),
        entry.data.get(CONF_BASE_URL, DEFAULT_BASE),
        access_token=entry.data.get(CONF_ACCESS_TOKEN),
        refresh_token=entry.data.get(CONF_REFRESH_TOKEN),
        device_id=entry.data.get(CONF_DEVICE_ID),
    )

    def _persist_tokens(tokens: dict[str, Any]) -> None:
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data,
                  CONF_ACCESS_TOKEN: tokens.get("access_token"),
                  CONF_REFRESH_TOKEN: tokens.get("refresh_token")},
        )

    client.on_tokens_updated = _persist_tokens

    coordinator = LazuzCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = LazuzRuntimeData(client=client, coordinator=coordinator)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    get_manager(hass).async_setup()
    _async_register_services(hass)
    return True


async def _async_reload(hass: HomeAssistant, entry: LazuzConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: LazuzConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if not hass.config_entries.async_loaded_entries(DOMAIN):
        for svc in ("find_court", "query_availability", "query_reservations",
                    "cancel_reservation", "open_door", "get_charging_url",
                    "pay_reservation", "request_book", "request_cancel",
                    "confirm_request"):
            if hass.services.has_service(DOMAIN, svc):
                hass.services.async_remove(DOMAIN, svc)
        mgr = hass.data.get(DOMAIN, {}).pop("booking", None)
        if mgr is not None:
            mgr.async_unload()
    return unloaded


def _loaded_entries(hass: HomeAssistant) -> list[LazuzConfigEntry]:
    return [e for e in hass.config_entries.async_entries(DOMAIN)
            if getattr(e, "runtime_data", None)]


def _account_labels(entries: list[LazuzConfigEntry]) -> str:
    """Human list of configured account labels, for 'which account?' errors."""
    names = [account_label(e) or e.title or e.entry_id for e in entries]
    return ", ".join(n for n in names if n)


def _resolve_entry(
    hass: HomeAssistant, account: str | None = None, *, require_explicit: bool = False
) -> LazuzConfigEntry:
    """Pick which account an account-specific action runs as.

    Availability is public, so searching does not use this. Booking, cancelling,
    paying and door access do: each acts on one person's account and MUST run
    against only that account's token — never silently fall back to another
    person's. ``account`` may be a label, first name, phone (or its last digits),
    entry title or entry id.

    With ``require_explicit`` (every account-specific action), when more than one
    account is configured an ``account`` MUST be given: there is no default, so
    one person can never book, cancel or pay as another by omission. The matched
    entry is the ONLY token used downstream, so a cross-account action is
    impossible without naming — and misnaming — the other account on purpose.
    """
    entries = _loaded_entries(hass)
    if not entries:
        raise HomeAssistantError("No configured Lazuz account is loaded")
    if account not in (None, ""):
        acc = str(account).strip().lower()
        for e in entries:
            label = (e.data.get(CONF_LABEL) or e.options.get(CONF_LABEL) or "").strip().lower()
            name = (e.data.get(CONF_NAME) or "").strip().lower()
            first = name.split()[0] if name else ""
            phone = str(e.data.get(CONF_PHONE) or "")
            title = (e.title or "").lower()
            if acc and acc in {label, name, first, e.entry_id.lower(), title}:
                return e
            if phone and acc and phone.endswith(acc):
                return e
        raise HomeAssistantError(
            f"No Lazuz account matches '{account}'. Configured: {_account_labels(entries)}"
        )
    if require_explicit and len(entries) > 1:
        raise HomeAssistantError(
            "More than one Lazuz account is configured, so this action needs an "
            f"explicit 'account' (one of: {_account_labels(entries)}). Refusing to "
            "guess whose account to act on."
        )
    return entries[0]


def _resolve_runtime(
    hass: HomeAssistant, account: str | None = None, *, require_explicit: bool = False
) -> LazuzRuntimeData:
    """As ``_resolve_entry``, returning the matched account's runtime data."""
    return _resolve_entry(hass, account, require_explicit=require_explicit).runtime_data


def _first_runtime(hass: HomeAssistant) -> LazuzRuntimeData:
    """Any account's runtime, for PUBLIC availability lookups only.

    Court availability is identical whoever asks (verified: the endpoints carry
    no per-user filter), so a search may use any loaded token. Never use this for
    an account-specific action — those go through ``require_explicit``.
    """
    return _resolve_runtime(hass)


def _collect_reservations(
    entries: list[LazuzConfigEntry], now: datetime, include_past: bool = False
) -> list[dict[str, Any]]:
    """Merge reservations from several accounts, each row tagged by its owner.

    Both household members see both accounts' bookings (Omer's choice), so the
    owner must be unambiguous: every row carries ``account`` (the owner's label).
    Each account's own token already fetched its own list — this only merges.
    """
    rows: list[dict[str, Any]] = []
    for e in entries:
        label = account_label(e) or e.title
        for r in as_list(e.runtime_data.coordinator.data.get("reservations")):
            start = reservation_start(r)
            if start is not None and start.tzinfo is None:
                start = start.replace(tzinfo=timezone.utc)
            if not include_past and (start is None or start < now):
                continue
            rows.append({
                "account": label,
                "account_entry_id": e.entry_id,
                "title": reservation_title(r),
                "start": start.isoformat() if start else None,
                "raw": r,
            })
    rows.sort(key=lambda x: x["start"] or "")
    return rows


def _as_list(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for k in ("data", "items", "result", "results", "clubs", "favorites"):
            if isinstance(payload.get(k), list):
                return [x for x in payload[k] if isinstance(x, dict)]
    return []


# The server's court-type catalog is in Hebrew. Let an assistant (which often
# speaks English) resolve common sports by English name too; an alias not in the
# catalog simply falls through to the raw value, so extras are harmless.
_SPORT_ALIASES = {
    "tennis": "טניס",
    "padel": "פאדל",
    "paddle": "פאדל",
    "pickleball": "פיקלבול",
    "squash": "סקווש",
    "basketball": "כדורסל",
    "badminton": "בדמינטון",
}


def _resolve_court_type(coordinator: LazuzCoordinator, sport: str | None) -> tuple[Any, Any]:
    """Map a sport name (e.g. 'tennis'/'טניס'/'padel'/'פאדל') to (court_type, category).

    The catalog spans all sport categories, each entry tagged with its category,
    so padel resolves to both its court_type id and its category. Returns
    (None, None) when no sport is given, or (sport, None) when it is not found.
    """
    if not sport:
        return None, None
    sport_l = sport.strip().lower()
    candidates = {sport_l}
    alias = _SPORT_ALIASES.get(sport_l)
    if alias:
        candidates.add(alias.strip().lower())
    for ct in _as_list(coordinator.data.get("court_types")):
        for key in ("title", "name", "title_en", "title_he", "en", "he", "typeName"):
            val = ct.get(key)
            if isinstance(val, str) and val.strip().lower() in candidates:
                return ct.get("id", ct.get("court_type", ct.get("_id"))), ct.get("category")
    return sport, None  # pass through; server may accept the raw value


def _favorite_club_ids(coordinator: LazuzCoordinator) -> list[Any]:
    ids: list[Any] = []
    for fav in _as_list(coordinator.data.get("favorites")):
        cid = fav.get("club_id") or fav.get("clubId") or fav.get("id") or fav.get("_id")
        if cid is not None:
            ids.append(cid)
    return ids


def _club_price(club: dict[str, Any]) -> Any:
    """Per-club price shown with availability.

    The app reads it from the club object in the club-list response (native
    field ``rentPrice``), not from the per-slot availability, which carries no
    price. No extra request: it rides along with the club list we already fetch.
    """
    for key in ("rentPrice", "rent_price", "price", "fullPrice", "amount"):
        val = club.get(key)
        if val not in (None, ""):
            return val
    return None


def _slot_field(slot: dict[str, Any]) -> Any:
    return (slot.get("time") or slot.get("from") or slot.get("start") or slot.get("hour")
            or slot.get("startTime") or slot.get("start_time"))


def _availability_times(payload: Any) -> list[dict[str, Any]]:
    """Normalize an availability payload to [{time:'HH:MM', court_id, price}].

    The server's /client-app/club/availble-slots/ returns:
        {"courts": [{"courtId": N, "availbleTimeSlot": ["20:00:00", ...]}]}
    where each availbleTimeSlot is a list of "HH:MM:SS" strings. Club-list
    entries may instead embed slots under other keys, or availability may be a
    plain list of slot dicts; handle all of these and emit "HH:MM".
    """
    out: list[dict[str, Any]] = []

    def _add(value: Any, court_id: Any = None, price: Any = None) -> None:
        if isinstance(value, str) and value:
            out.append({"time": value[:5], "court_id": court_id, "price": price})
        elif isinstance(value, dict):
            tt = _slot_field(value)
            if isinstance(tt, str) and tt:
                out.append({
                    "time": tt[:5],
                    "court_id": value.get("courtId") or value.get("court_id") or court_id,
                    "price": value.get("price", price),
                })

    courts = payload.get("courts") if isinstance(payload, dict) else None
    if isinstance(courts, list):
        for court in courts:
            if not isinstance(court, dict):
                continue
            cid = court.get("courtId") or court.get("court_id") or court.get("id")
            times = (court.get("availbleTimeSlot") or court.get("availableTimeSlot")
                     or court.get("timeSlots") or court.get("slots") or court.get("hours"))
            if isinstance(times, list):
                for t in times:
                    _add(t, cid, court.get("price"))
        return out

    if isinstance(payload, list):
        for s in payload:
            _add(s)
    elif isinstance(payload, dict):
        for key in ("slots", "availableSlots", "available", "availble",
                    "availability", "times", "hours", "courtSlots"):
            val = payload.get(key)
            if isinstance(val, list):
                for s in val:
                    _add(s)
    return out


def _dedup_options(options: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse duplicate slots into one row per (club, time, duration).

    The server lists each free time once per real court plus an aggregate row
    with a null/0 court_id, so a single slot can appear several times. Keep one
    row, preferring the one that carries a real court_id (needed to book later).
    """
    best: dict[tuple[Any, ...], dict[str, Any]] = {}
    for o in options:
        key = (o.get("club_id"), o.get("time"), o.get("duration"))
        cur = best.get(key)
        if cur is None or (cur.get("court_id") in (None, 0) and o.get("court_id") not in (None, 0)):
            best[key] = o
    return list(best.values())


def _async_register_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, "find_court"):
        return

    async def _find_court(call: ServiceCall) -> ServiceResponse:
        rt = _first_runtime(hass)
        client, coordinator = rt.client, rt.coordinator
        sport = call.data.get("sport")
        date = call.data["date"]
        duration = str(call.data.get("duration", 60))
        time_from = call.data.get("time_from")
        time_to = call.data.get("time_to")
        court_type, category = _resolve_court_type(coordinator, sport)
        errors: list[str] = []
        clubs_found: list[dict[str, Any]] = []
        options: list[dict[str, Any]] = []

        def _in_window(t: Any) -> bool:
            if not isinstance(t, str):
                return True
            if time_from and t < time_from:
                return False
            if time_to and t > time_to:
                return False
            return True

        lat = call.data.get("lat")
        lng = call.data.get("lng")
        explicit_club = call.data.get("club_id")
        favs = [] if explicit_club else _favorite_club_ids(coordinator)
        # "find me a court near me": default to HA's own home location.
        if not explicit_club and not favs and (lat is None or lng is None):
            lat = hass.config.latitude if lat is None else lat
            lng = hass.config.longitude if lng is None else lng

        if lat is not None and lng is not None and not explicit_club:
            # Mirror the app's search exactly: first /club-list/ for nearby clubs
            # (id, name, distance), then ONE /clubs-by-ids/ batch call that
            # returns each club's available times AND its rent price together.
            # The app shows the price from that second call; the club list itself
            # carries neither slots nor price.
            try:
                clubs = await client.async_clubs_near(str(lat), str(lng), court_type, date, duration, category)
            except Exception as err:  # noqa: BLE001
                clubs = None
                errors.append(f"club search: {err}")
            club_meta: dict[Any, dict[str, Any]] = {}
            for c in _as_list(clubs):
                cid = c.get("club_id") or c.get("clubId") or c.get("id") or c.get("_id")
                name = c.get("name") or c.get("title") or c.get("clubName") or c.get("club_name")
                dist = c.get("distance") or c.get("distanceKm") or c.get("dist") or c.get("km")
                entry = {"club_id": cid, "name": name, "distance": dist, "price": None, "slot_count": 0}
                clubs_found.append(entry)
                if cid is not None:
                    club_meta[cid] = entry
            # Batch the nearest clubs in a single call (bounded), like the app
            # loading the clubs in view — never a per-club loop.
            try:
                check_nearest = int(call.data.get("check_nearest", 15))
            except (TypeError, ValueError):
                check_nearest = 15
            check_nearest = max(0, min(check_nearest, 40))
            nearest_ids = [e["club_id"] for e in sorted(
                (e for e in clubs_found if e.get("club_id") is not None),
                key=lambda e: e["distance"] if isinstance(e.get("distance"), (int, float)) else 1e12,
            )[:check_nearest]]
            if nearest_ids:
                try:
                    batch = await client.async_clubs_by_ids(
                        ",".join(str(i) for i in nearest_ids), date, duration, court_type, category)
                except Exception as err:  # noqa: BLE001
                    batch = None
                    errors.append(f"slots/price batch: {err}")
                for club in _as_list(batch):
                    cid = club.get("club_id") or club.get("clubId") or club.get("id") or club.get("_id")
                    meta = club_meta.get(cid, {})
                    name = meta.get("name") or club.get("name") or club.get("clubName") or club.get("club_name")
                    dist = meta.get("distance")
                    price = _club_price(club)
                    slots = _availability_times(club)
                    if cid in club_meta:
                        club_meta[cid]["price"] = price
                        club_meta[cid]["slot_count"] = len(slots)
                    for slot in slots:
                        if _in_window(slot["time"]):
                            options.append({"club_id": cid, "club_name": name, "distance": dist,
                                            "court_type": court_type, "time": slot["time"],
                                            "court_id": slot["court_id"],
                                            "duration": duration,
                                            "price": slot["price"] if slot["price"] not in (None, "") else price})
        else:
            # A specific club, or the user's favorites.
            for cid in ([explicit_club] if explicit_club else favs) or []:
                try:
                    slots = await client.async_available_slots(cid, date, duration, court_type, from_time=time_from)
                except Exception as err:  # noqa: BLE001
                    errors.append(f"club {cid}: {err}")
                    continue
                for slot in _availability_times(slots):
                    if _in_window(slot["time"]):
                        options.append({"club_id": cid, "court_type": court_type,
                                        "time": slot["time"], "court_id": slot["court_id"],
                                        "duration": duration, "price": slot["price"]})

        options = _dedup_options(options)
        options.sort(key=lambda o: (o.get("distance") if isinstance(o.get("distance"), (int, float)) else 1e12,
                                    o.get("time") or ""))
        return cast("ServiceResponse", {
            "query": {"sport": sport, "court_type": court_type, "category": category, "date": date,
                      "time_from": time_from, "time_to": time_to, "duration": duration,
                      "lat": lat, "lng": lng},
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

    async def _cancel_reservation(call: ServiceCall) -> None:
        rt = _resolve_runtime(hass, call.data.get("account"), require_explicit=True)
        await rt.client.async_cancel_reservation(call.data["res_id"])

    async def _open_door(call: ServiceCall) -> None:
        rt = _resolve_runtime(hass, call.data.get("account"), require_explicit=True)
        await rt.client.async_open_door(call.data["club_id"], call.data.get("res_id"))

    async def _get_charging_url(call: ServiceCall) -> ServiceResponse:
        rt = _resolve_runtime(hass, call.data.get("account"), require_explicit=True)
        url = await rt.client.async_get_charging_url(call.data.get("club_id", "15"))
        return {"result": url}

    async def _pay_reservation(call: ServiceCall) -> None:
        rt = _resolve_runtime(hass, call.data.get("account"), require_explicit=True)
        await rt.client.async_pay_reservation(call.data["res_id"], call.data.get("ticket_credit"))

    async def _query_reservations(call: ServiceCall) -> ServiceResponse:
        """All upcoming reservations across every account, each tagged by owner.

        Both household members see both accounts' bookings (Omer's choice), so
        each row carries ``account`` = the owner's label, making whose-is-whose
        unambiguous. Each account's own token already fetched its own list; this
        only merges them for display.
        """
        include_past = bool(call.data.get("include_past", False))
        wanted = call.data.get("account")
        entries = [_resolve_entry(hass, wanted)] if wanted else _loaded_entries(hass)
        rows = _collect_reservations(entries, datetime.now(timezone.utc), include_past)
        return cast("ServiceResponse", {"count": len(rows), "reservations": rows})

    async def _request_book(call: ServiceCall) -> ServiceResponse:
        """Create a booking REQUEST — pushes a confirm notification, books nothing.

        The reservation is created only if the account owner taps "Confirm" on the
        phone, within a few minutes. Defaults to a dry run until the create payload
        is verified against the app (see booking.build_reservation_payload).
        """
        entry = _resolve_entry(hass, call.data.get("account"), require_explicit=True)
        label = account_label(entry) or entry.title
        sport = call.data.get("sport") or "מגרש"
        club = call.data.get("club_name") or call.data.get("club_id")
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
        # user id, concrete court_id, charging default, check-price). Never books.
        params = await prepare_booking(entry, params)
        notify_service = call.data.get("notify_target") or entry.options.get(CONF_NOTIFY_SERVICE)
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
        summary = f"לבטל הזמנה? (חשבון: {label})"
        notify_service = call.data.get("notify_target") or entry.options.get(CONF_NOTIFY_SERVICE)
        return await get_manager(hass).async_create_request(
            action="cancel", entry_id=entry.entry_id,
            params={"res_id": call.data["res_id"]}, summary=summary,
            dry_run=bool(call.data.get("dry_run", False)), notify_service=notify_service,
        )

    async def _confirm_request(call: ServiceCall) -> ServiceResponse:
        """Execute a pending request by id (for a dashboard confirm button).

        Not exposed to the assistant; the normal path is the phone-tap action.
        """
        result = await get_manager(hass).async_confirm(call.data["request_id"])
        return {"result": result}

    reg = hass.services.async_register
    reg(DOMAIN, "find_court", _find_court, schema=vol.Schema({
        vol.Optional("sport"): cv.string,
        vol.Required("date"): cv.string,
        vol.Optional("time_from"): cv.string,
        vol.Optional("time_to"): cv.string,
        vol.Optional("duration"): cv.string,
        vol.Optional("club_id"): cv.string,
        vol.Optional("lat"): vol.Coerce(float),
        vol.Optional("lng"): vol.Coerce(float),
        vol.Optional("check_nearest"): vol.Coerce(int),
    }), supports_response=SupportsResponse.ONLY)
    reg(DOMAIN, "query_availability", _query_availability, schema=vol.Schema({
        vol.Required("club_id"): cv.string, vol.Required("date"): cv.string,
        vol.Optional("duration"): cv.string, vol.Optional("court_type"): cv.string,
    }), supports_response=SupportsResponse.ONLY)
    reg(DOMAIN, "cancel_reservation", _cancel_reservation,
        schema=vol.Schema({vol.Required("res_id"): cv.string, vol.Optional("account"): cv.string}))
    reg(DOMAIN, "open_door", _open_door,
        schema=vol.Schema({vol.Required("club_id"): cv.string, vol.Optional("res_id"): cv.string,
                           vol.Optional("account"): cv.string}))
    reg(DOMAIN, "get_charging_url", _get_charging_url,
        schema=vol.Schema({vol.Optional("club_id"): cv.string, vol.Optional("account"): cv.string}),
        supports_response=SupportsResponse.ONLY)
    reg(DOMAIN, "pay_reservation", _pay_reservation,
        schema=vol.Schema({vol.Required("res_id"): cv.string, vol.Optional("ticket_credit"): cv.string,
                           vol.Optional("account"): cv.string}))
    reg(DOMAIN, "query_reservations", _query_reservations, schema=vol.Schema({
        vol.Optional("account"): cv.string, vol.Optional("include_past"): cv.boolean,
    }), supports_response=SupportsResponse.ONLY)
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
    reg(DOMAIN, "request_cancel", _request_cancel, schema=vol.Schema({
        vol.Optional("account"): cv.string,
        vol.Required("res_id"): cv.string,
        vol.Optional("dry_run"): cv.boolean,
        vol.Optional("notify_target"): cv.string,
    }), supports_response=SupportsResponse.OPTIONAL)
    reg(DOMAIN, "confirm_request", _confirm_request, schema=vol.Schema({
        vol.Required("request_id"): cv.string,
    }), supports_response=SupportsResponse.OPTIONAL)
