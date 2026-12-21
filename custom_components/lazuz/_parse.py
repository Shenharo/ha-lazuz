"""Defensive parsing of unknown-shape API payloads (verify shapes with live data)."""
from __future__ import annotations

from datetime import datetime
from typing import Any

_LIST_KEYS = ("reservations", "data", "items", "result", "results")
_START_KEYS = ("start", "startTime", "start_time", "from", "date", "reservationDate", "dateTime")
_END_KEYS = ("end", "endTime", "end_time", "to", "finish")
_TITLE_KEYS = ("clubName", "club_name", "title", "name", "courtName", "court_type")
# The server stamps each reservation with an absolute "cancel until" moment
# (ReservationModel.cancel_until in the app): you may cancel while now is before
# it. The app reads this field directly and compares it to now, so we do too —
# no extra call. The club's own cancelation_time (hours before start) is what the
# server uses to compute this per reservation.
_CANCEL_KEYS = ("cancel_until", "cancelUntil", "cancelUntilDate", "cancelation_until")


def pick_list(payload: Any, keys: tuple[str, ...]) -> list[dict[str, Any]]:
    """First list-of-dicts in ``payload``: the payload itself, or under one of ``keys``.

    The single source of the "unwrap a loosely-shaped payload" logic. Callers
    differ only in which wrapper keys they expect (reservations vs clubs vs
    favorites), so each passes its own ``keys`` rather than copying the loop.
    """
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for key in keys:
            if isinstance(payload.get(key), list):
                return [x for x in payload[key] if isinstance(x, dict)]
    return []


def as_list(payload: Any) -> list[dict[str, Any]]:
    return pick_list(payload, _LIST_KEYS)


def _first(d: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for k in keys:
        if d.get(k) not in (None, ""):
            return d[k]
    return None


def parse_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    try:
        if isinstance(value, (int, float)):
            ts = float(value)
            if ts > 1e12:  # milliseconds
                ts /= 1000.0
            return datetime.fromtimestamp(ts)
        s = str(value).replace("Z", "+00:00")
        return datetime.fromisoformat(s)
    except (ValueError, OSError, OverflowError):
        return None


def reservation_start(r: dict[str, Any]) -> datetime | None:
    return parse_dt(_first(r, _START_KEYS))


def reservation_end(r: dict[str, Any]) -> datetime | None:
    return parse_dt(_first(r, _END_KEYS))


def reservation_title(r: dict[str, Any]) -> str:
    return str(_first(r, _TITLE_KEYS) or "Reservation")


def reservation_cancel_until(r: dict[str, Any]) -> datetime | None:
    """The moment until which this reservation may be cancelled, or None if absent."""
    return parse_dt(_first(r, _CANCEL_KEYS))
