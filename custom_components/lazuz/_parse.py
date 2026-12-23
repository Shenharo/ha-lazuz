"""Defensive parsing of unknown-shape API payloads (verify shapes with live data)."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

# Lazuz reports court times as Israel wall-clock time, with no offset.
LAZUZ_TZ = ZoneInfo("Asia/Jerusalem")

_LIST_KEYS = ("reservations", "data", "items", "result", "results")
_START_KEYS = ("start", "startTime", "start_time", "from", "date", "reservationDate", "dateTime")
_END_KEYS = ("end", "endTime", "end_time", "to", "finish")
# "name" on a live row is the account owner's own name, so every court key wins over it.
_TITLE_KEYS = ("clubName", "club_name", "title", "cTitle", "courtName", "name", "court_type")
# The account owner's contact details, echoed back on every live row.
_CONTACT_KEYS = frozenset({"name", "email", "phone"})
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


def envelope_rows(payload: Any) -> list[dict[str, Any]]:
    """Rows from a Lazuz ``client-app`` response.

    Many of these endpoints wrap their payload in the envelope
    ``{status, data, errorCode, message}``, where ``data`` carries the rows
    (an object), unlike the older ``/users/`` endpoints that return a bare
    list. Unwrap ``data``, then take the rows: a list under a known key, or,
    failing that, every list-of-dicts value flattened (which also covers a
    date-keyed grouping). A bare list or a single object are both handled.
    """
    inner = payload
    if isinstance(payload, dict) and isinstance(payload.get("data"), (dict, list)):
        inner = payload["data"]
    rows = as_list(inner)
    if not rows and isinstance(inner, dict):
        rows = [x for v in inner.values() if isinstance(v, list)
                for x in v if isinstance(x, dict)]
    return rows


# The invited-partner reservations endpoint uses the envelope above.
partner_rows = envelope_rows


def active_reservations(payload: Any) -> list[dict[str, Any]]:
    """The reservations in ``payload`` that have not been cancelled."""
    return [r for r in as_list(payload) if not r.get("canceled")]


def without_contact_details(r: dict[str, Any]) -> dict[str, Any]:
    """A reservation row minus the owner's name, email and phone.

    For anything Home Assistant stores or shows (state attributes are written to
    the recorder database).
    """
    return {k: v for k, v in r.items() if k not in _CONTACT_KEYS}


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
            return datetime.fromtimestamp(ts, LAZUZ_TZ)
        s = str(value).replace("Z", "+00:00")
        return datetime.fromisoformat(s)
    except (ValueError, OSError, OverflowError):
        return None


def _aware(value: datetime | None) -> datetime | None:
    """Attach Israel time to a datetime that carries no offset."""
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=LAZUZ_TZ)


def _reservation_dt(
    r: dict[str, Any], date_key: str, time_key: str, keys: tuple[str, ...]
) -> datetime | None:
    """A reservation moment, always timezone-aware.

    Live rows split it in two (``start_date`` "2027-01-02" + ``start_time``
    "18:30:00"); a single full timestamp under one of ``keys`` also works.
    """
    if r.get(date_key) and r.get(time_key):
        joined = parse_dt(f"{str(r[date_key])[:10]}T{r[time_key]}")
        if joined is not None:
            return _aware(joined)
    return _aware(parse_dt(_first(r, keys)))


def reservation_start(r: dict[str, Any]) -> datetime | None:
    return _reservation_dt(r, "start_date", "start_time", _START_KEYS)


def reservation_end(r: dict[str, Any]) -> datetime | None:
    """The end moment; one at or before the start means it runs past midnight."""
    end = _reservation_dt(r, "end_date", "end_time", _END_KEYS)
    start = reservation_start(r)
    if end is not None and start is not None and end <= start:
        end += timedelta(days=1)
    return end


def reservation_title(r: dict[str, Any]) -> str:
    return str(_first(r, _TITLE_KEYS) or "Reservation").strip()


def reservation_booker_id(r: dict[str, Any]) -> Any:
    """Who created this booking — the app's ``created_by_user`` (a user id), with
    ``client_id`` as a fallback. For a partner booking this is the other person
    who booked and invited you; for your own it is you.
    """
    return _first(r, ("created_by_user", "createdByUser", "client_id", "clientId"))


def reservation_cancel_until(r: dict[str, Any]) -> datetime | None:
    """The moment until which this reservation may be cancelled, or None if absent.

    The server writes Israel wall-clock time but suffixes it with "Z": an 08:00
    court with a 3-hour window comes back as "05:00:00.000Z". Reading that as UTC
    would show a deadline 2-3 hours after the real one, so the "Z" is dropped.
    """
    value = _first(r, _CANCEL_KEYS)
    if isinstance(value, str):
        value = value.removesuffix("Z")
    return _aware(parse_dt(value))


# A club's "cancel until N hours before start" policy. The app reads it from the
# club object / booking settings (field cancelation_time, in hours) and shows it
# before you book; we read the same field from data we already fetch.
_CANCEL_HOURS_KEYS = (
    "cancelation_time", "cancelationTime", "cancelation",
    "cancellation_time", "cancelationHours",
)


def cancelation_hours(obj: Any) -> Any:
    """Hours-before-start cancellation window from a club object or its settings."""
    def _find(s: Any) -> Any:
        if isinstance(s, dict):
            for k in _CANCEL_HOURS_KEYS:
                if s.get(k) not in (None, ""):
                    return s.get(k)
            for wrap in ("data", "result", "results", "settings"):
                if isinstance(s.get(wrap), dict):
                    got = _find(s[wrap])
                    if got is not None:
                        return got
        return None
    return _find(obj)


def cancel_by_time(date: Any, time_hhmm: Any, hours: Any) -> datetime | None:
    """A slot's cancel-by moment: (date + time) minus `hours`, or None if unknown."""
    try:
        h = float(hours)
    except (TypeError, ValueError):
        return None
    base = parse_dt(f"{date}T{time_hhmm}") if date and time_hhmm else None
    if base is None:
        return None
    return base - timedelta(hours=h)


# ---- wallet balances (GET /users/wallet) ----------------------------------
# The app's WalletService.getWallets returns per-club wallets, each a monetary
# balance (WalletModel: id, club_id, name, name_english, balance, ...). Lazuz
# list payloads wrap under "results"; we unwrap defensively and keep the raw row
# so the exact live shape is never guessed away.
_WALLET_LIST_KEYS = ("wallets", "results", "data", "items", "result")
_WALLET_ID_KEYS = ("id", "wallet_id", "walletId", "_id")
_WALLET_CLUB_KEYS = ("club_id", "clubId")
_WALLET_NAME_KEYS = ("name", "name_english", "club_name", "clubName")
_WALLET_BALANCE_KEYS = ("balance", "amount", "wallet_amount", "walletAmount", "total")


def to_number(value: Any) -> float | None:
    """Best-effort numeric coercion for a balance-like field (None if not numeric)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        s = value.strip().replace(",", "")
        if not s:
            return None
        try:
            return float(s)
        except ValueError:
            return None
    return None


def parse_wallets(payload: Any) -> list[dict[str, Any]]:
    """Normalize a /users/wallet payload into per-wallet rows.

    Each row carries wallet_id, club_id, club_name and a numeric balance, plus the
    raw entry (so the dashboard can read any field the live shape turns out to
    have). A zero balance is preserved; a missing balance stays None rather than
    being shown as 0.
    """
    rows: list[dict[str, Any]] = []
    for w in pick_list(payload, _WALLET_LIST_KEYS):
        rows.append(
            {
                "wallet_id": _first(w, _WALLET_ID_KEYS),
                "club_id": _first(w, _WALLET_CLUB_KEYS),
                "club_name": _first(w, _WALLET_NAME_KEYS),
                "balance": to_number(_first(w, _WALLET_BALANCE_KEYS)),
                "raw": w,
            }
        )
    return rows


_USER_LIST_KEYS = ("users", "results", "data", "items", "result")
_USER_ID_KEYS = ("id", "user_id", "userId", "_id", "client_id")
_USER_NAME_KEYS = ("name", "full_name", "fullName", "display_name")


def user_display_name(u: dict[str, Any]) -> str | None:
    """A person's display name from a user object: first + last, else a name field.

    Deliberately never returns phone or email — only the name parts the app shows
    for a partner/booker. Returns None when no name is present.
    """
    first = str(u.get("first_name") or u.get("firstName") or "").strip()
    last = str(u.get("last_name") or u.get("lastName") or "").strip()
    full = (first + " " + last).strip()
    if full:
        return full
    name = _first(u, _USER_NAME_KEYS)
    if name:
        s = str(name).strip()
        return s or None
    return None


def parse_users(payload: Any) -> dict[str, str]:
    """Map user id -> display name from a /client-app/users payload (names only).

    Used to turn a partner booking's booker id into a name. Phone numbers in the
    payload are never read or stored.
    """
    out: dict[str, str] = {}
    for u in pick_list(payload, _USER_LIST_KEYS):
        uid = _first(u, _USER_ID_KEYS)
        name = user_display_name(u)
        if uid is not None and name:
            out[str(uid)] = name
    return out


_PRIVATE_KEYS = frozenset({
    "email", "phone", "mobile", "phoneNumber", "phone_number", "address",
})


def without_private(r: dict[str, Any]) -> dict[str, Any]:
    """A row minus contact details (email/phone/address); keeps the player name
    the app itself shows."""
    return {k: v for k, v in r.items() if k not in _PRIVATE_KEYS}


def safe_shape(payload: Any) -> Any:
    """PII-safe description of a payload's shape: keys and list counts, never values."""
    if isinstance(payload, dict):
        return {k: (f"list[{len(v)}]" if isinstance(v, list) else type(v).__name__)
                for k, v in payload.items()}
    if isinstance(payload, list):
        return f"list[{len(payload)}]"
    return type(payload).__name__


def has_payload_data(payload: Any) -> bool:
    """True when a response seems to carry rows — so that zero parsed rows from
    it signals an unexpected shape worth a warning, not a genuine empty.
    """
    if isinstance(payload, list):
        return len(payload) > 0
    if isinstance(payload, dict):
        inner = payload.get("data", payload)
        if isinstance(inner, list):
            return len(inner) > 0
        if isinstance(inner, dict):
            return any(isinstance(v, list) and v for v in inner.values())
    return False


_STANDBY_ID_KEYS = ("id", "standby_id", "standbyId", "_id")
_STANDBY_CLUB_KEYS = ("club_id", "clubId")
_STANDBY_DATE_KEYS = ("date", "start_date", "startDate")
_STANDBY_COURT_KEYS = ("court_type", "courtType", "category", "court_id", "courtId")
_AMOUNT_KEYS = ("amount", "price", "share", "sum")
_PR_ID_KEYS = ("id", "purchaseId", "_id")


def standby_entries(payload: Any) -> list[dict[str, Any]]:
    """Waiting-list entries from a /client-app/standby response.

    Best-effort field mapping (the Standby model is not in the recovered app
    sources, so field names are provisional until confirmed against a real
    entry); ``raw`` carries the whole row minus the owner's name/email/phone so
    nothing is lost and no PII is stored. Envelope-aware via envelope_rows.
    """
    rows: list[dict[str, Any]] = []
    for r in envelope_rows(payload):
        rows.append({
            "standby_id": _first(r, _STANDBY_ID_KEYS),
            "club_id": _first(r, _STANDBY_CLUB_KEYS),
            "date": _first(r, _STANDBY_DATE_KEYS),
            "start_time": _first(r, _START_KEYS),
            "end_time": _first(r, _END_KEYS),
            "court_type": _first(r, _STANDBY_COURT_KEYS),
            "raw": without_contact_details(r),
        })
    return rows


def payment_requests(payload: Any) -> list[dict[str, Any]]:
    """Pending payment requests (split-payment "pay your share" and the like).

    From a /client-app/user/subscription/payment/approve response, mapped from
    the app's PaymentRequestModel (models/payment_request.dart): the player's
    name (``name`` + ``lName``, as the app shows it), club, amount, instalments
    and status. Phone, address and email are never kept; ``raw`` is the row
    minus those. Envelope-aware via envelope_rows ({status, data:[...]}).
    """
    rows: list[dict[str, Any]] = []
    for r in envelope_rows(payload):
        first = str(r.get("name") or "").strip()
        last = str(r.get("lName") or "").strip()
        player = (first + " " + last).strip() or None
        rows.append({
            "request_id": _first(r, _PR_ID_KEYS),
            "res_id": r.get("resId"),
            "club_id": _first(r, _STANDBY_CLUB_KEYS),
            "club_name": r.get("clubName"),
            "title": r.get("resTitle") or r.get("courtTitle"),
            "player": player,
            "amount": to_number(_first(r, _AMOUNT_KEYS)),
            "single_price": to_number(r.get("singlePrice")),
            "installments": r.get("numberOfPayment"),
            "status": r.get("status"),
            "raw": without_private(r),
        })
    return rows
