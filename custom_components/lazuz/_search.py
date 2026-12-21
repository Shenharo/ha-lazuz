"""Court-finding: payload normalisation and the two search strategies.

``find_court`` is the orchestration in services.py; the parsing and the two
search branches (geo search vs. a known club/favorites) live here so each stays
small and testable on its own.
"""
from __future__ import annotations

import logging
from typing import Any

from .api import LazuzClient
from ._parse import cancel_by_time, cancelation_hours, pick_list
from .coordinator import LazuzCoordinator

_LOGGER = logging.getLogger(__name__)

# Club/favorite payloads wrap their list under different keys than reservations
# do, so they carry their own key set; the unwrap logic itself is pick_list.
_CLUB_LIST_KEYS = ("data", "items", "result", "results", "clubs", "favorites")


def _as_list(payload: Any) -> list[dict[str, Any]]:
    return pick_list(payload, _CLUB_LIST_KEYS)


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


def _in_window(t: Any, time_from: Any, time_to: Any) -> bool:
    if not isinstance(t, str):
        return True
    if time_from and t < time_from:
        return False
    if time_to and t > time_to:
        return False
    return True


async def _batch_club_slots(
    client: LazuzClient,
    clubs_found: list[dict[str, Any]],
    *,
    court_type: Any,
    category: Any,
    date: str,
    duration: str,
    time_from: Any,
    time_to: Any,
    check_nearest: Any,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Fetch slots + prices for a set of clubs in ONE /clubs-by-ids/ call.

    Shared by the geo search and the city search: both first get a list of clubs
    (by location or by text), then this single batch returns each club's
    available times and rent price together — like the app loading the clubs in
    view, never a per-club loop. Updates each ``clubs_found`` entry in place with
    its price and slot count, and returns (options, errors).
    """
    errors: list[str] = []
    options: list[dict[str, Any]] = []
    club_meta = {e["club_id"]: e for e in clubs_found if e.get("club_id") is not None}
    try:
        n = int(check_nearest)
    except (TypeError, ValueError):
        n = 15
    n = max(0, min(n, 40))
    nearest_ids = [e["club_id"] for e in sorted(
        (e for e in clubs_found if e.get("club_id") is not None),
        key=lambda e: e["distance"] if isinstance(e.get("distance"), (int, float)) else 1e12,
    )[:n]]
    if not nearest_ids:
        return options, errors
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
        # Cancellation policy (hours before start) rides along in the club object,
        # the same field the app shows before you book — no extra call.
        hours = cancelation_hours(club)
        slots = _availability_times(club)
        if cid in club_meta:
            club_meta[cid]["price"] = price
            club_meta[cid]["slot_count"] = len(slots)
            club_meta[cid]["cancelation_hours"] = hours
        for slot in slots:
            if _in_window(slot["time"], time_from, time_to):
                deadline = cancel_by_time(date, slot["time"], hours)
                options.append({"club_id": cid, "club_name": name, "distance": dist,
                                "court_type": court_type, "time": slot["time"],
                                "court_id": slot["court_id"],
                                "duration": duration,
                                "price": slot["price"] if slot["price"] not in (None, "") else price,
                                "cancelation_hours": hours,
                                "cancel_by": deadline.strftime("%Y-%m-%d %H:%M") if deadline else None})
    return options, errors


async def search_nearby(
    client: LazuzClient,
    *,
    lat: Any,
    lng: Any,
    court_type: Any,
    category: Any,
    date: str,
    duration: str,
    time_from: Any,
    time_to: Any,
    check_nearest: Any,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """The app's geo search: /club-list/ for nearby clubs, then the clubs-by-ids batch."""
    errors: list[str] = []
    clubs_found: list[dict[str, Any]] = []
    try:
        clubs = await client.async_clubs_near(str(lat), str(lng), court_type, date, duration, category)
    except Exception as err:  # noqa: BLE001
        clubs = None
        errors.append(f"club search: {err}")
    for c in _as_list(clubs):
        cid = c.get("club_id") or c.get("clubId") or c.get("id") or c.get("_id")
        name = c.get("name") or c.get("title") or c.get("clubName") or c.get("club_name")
        dist = c.get("distance") or c.get("distanceKm") or c.get("dist") or c.get("km")
        clubs_found.append({"club_id": cid, "name": name, "distance": dist, "price": None, "slot_count": 0})
    options, berrors = await _batch_club_slots(
        client, clubs_found, court_type=court_type, category=category, date=date,
        duration=duration, time_from=time_from, time_to=time_to, check_nearest=check_nearest)
    return clubs_found, options, errors + berrors


async def search_city(
    client: LazuzClient,
    term: str,
    *,
    court_type: Any,
    category: Any,
    date: str,
    duration: str,
    time_from: Any,
    time_to: Any,
    check_nearest: Any,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Search clubs by a typed place/name, as the app's search box does.

    GET /client-app/search?term=<text> returns the matching clubs; the same
    clubs-by-ids batch then fetches their slots and prices. One text call plus one
    batch call — the app's own pattern, no geocoding and no per-club loop.
    """
    errors: list[str] = []
    clubs_found: list[dict[str, Any]] = []
    try:
        res = await client.async_search_clubs(term)
    except Exception as err:  # noqa: BLE001
        res = None
        errors.append(f"city search: {err}")
    for c in _as_list(res):
        cid = c.get("club_id") or c.get("clubId") or c.get("id") or c.get("_id")
        name = c.get("name") or c.get("title") or c.get("clubName") or c.get("club_name")
        clubs_found.append({"club_id": cid, "name": name, "distance": None, "price": None, "slot_count": 0})
    options, berrors = await _batch_club_slots(
        client, clubs_found, court_type=court_type, category=category, date=date,
        duration=duration, time_from=time_from, time_to=time_to, check_nearest=check_nearest)
    return clubs_found, options, errors + berrors


async def enrich_cancellation(
    client: LazuzClient,
    options: list[dict[str, Any]],
    clubs_found: list[dict[str, Any]],
    date: str,
    *,
    max_clubs: int = 8,
) -> None:
    """Fill each option's cancellation window from per-club booking settings.

    Opt-in only: the app loads booking settings when you OPEN a club, not while
    browsing a list, so the default search makes no such call. When asked, this
    fetches settings only for the (few, capped) clubs that actually have matching
    slots — the clubs the user is considering — one at a time, and never books.
    """
    club_ids: list[Any] = []
    for o in options:
        cid = o.get("club_id")
        if cid is not None and cid not in club_ids:
            club_ids.append(cid)
    hours_by_club: dict[Any, Any] = {}
    for cid in club_ids[:max_clubs]:
        settings: Any = None
        club: Any = None
        try:
            settings = await client.async_club_settings(cid)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("club-settings %s failed: %s", cid, err)
        try:
            club = await client.async_club_info(cid)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("club detail %s failed: %s", cid, err)
        _LOGGER.debug("CANCEL-PROBE club %s settings=%s club=%s", cid, settings, club)
        hours = cancelation_hours(settings)
        if hours is None:
            hours = cancelation_hours(club)
        if hours is not None:
            hours_by_club[cid] = hours
    for o in options:
        hours = hours_by_club.get(o.get("club_id"))
        if hours is None:
            continue
        o["cancelation_hours"] = hours
        deadline = cancel_by_time(date, o.get("time"), hours)
        if deadline is not None:
            o["cancel_by"] = deadline.strftime("%Y-%m-%d %H:%M")
    for e in clubs_found:
        hours = hours_by_club.get(e.get("club_id"))
        if hours is not None:
            e["cancelation_hours"] = hours


async def search_known_clubs(
    client: LazuzClient,
    club_ids: list[Any],
    *,
    court_type: Any,
    date: str,
    duration: str,
    time_from: Any,
    time_to: Any,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Availability for a specific club or the user's favorites. Returns (options, errors)."""
    errors: list[str] = []
    options: list[dict[str, Any]] = []
    for cid in club_ids or []:
        try:
            slots = await client.async_available_slots(cid, date, duration, court_type, from_time=time_from)
        except Exception as err:  # noqa: BLE001
            errors.append(f"club {cid}: {err}")
            continue
        for slot in _availability_times(slots):
            if _in_window(slot["time"], time_from, time_to):
                options.append({"club_id": cid, "court_type": court_type,
                                "time": slot["time"], "court_id": slot["court_id"],
                                "duration": duration, "price": slot["price"]})
    return options, errors
