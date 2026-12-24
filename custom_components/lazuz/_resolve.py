"""Account resolution and cross-account reservation merging.

The cross-account guard lives here: picking which account an account-specific
action runs as, and refusing to guess when more than one is configured.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util import dt as dt_util

from ._parse import (
    active_reservations,
    as_list,
    parse_wallets,
    payment_requests,
    reservation_cancel_until,
    reservation_start,
    reservation_title,
    without_contact_details,
)
from .api import LazuzError
from .const import CONF_LABEL, CONF_NAME, CONF_PHONE, DOMAIN
from .entity import account_label
from .models import LazuzConfigEntry, LazuzRuntimeData


# Fewer trailing digits than this could be a list position or a typo.
MIN_PHONE_DIGITS = 4


def _loaded_entries(hass: HomeAssistant) -> list[LazuzConfigEntry]:
    return [e for e in hass.config_entries.async_entries(DOMAIN)
            if getattr(e, "runtime_data", None)]


def _account_labels(entries: list[LazuzConfigEntry]) -> str:
    """Human list of configured account labels, for 'which account?' errors."""
    names = [account_label(e) or e.title or e.entry_id for e in entries]
    return ", ".join(n for n in names if n)


def _matches_account(entry: LazuzConfigEntry, acc: str) -> bool:
    """Whether ``acc`` (stripped, lower-case) names this account."""
    label = (entry.data.get(CONF_LABEL) or entry.options.get(CONF_LABEL) or "").strip().lower()
    name = (entry.data.get(CONF_NAME) or "").strip().lower()
    first = name.split()[0] if name else ""
    if acc in {label, name, first, entry.entry_id.lower(), (entry.title or "").lower()}:
        return True
    phone = str(entry.data.get(CONF_PHONE) or "")
    digits = acc.lstrip("+")
    return digits.isdigit() and len(digits) >= MIN_PHONE_DIGITS and phone.endswith(digits)


def _resolve_entry(
    hass: HomeAssistant, account: str | None = None, *, require_explicit: bool = False
) -> LazuzConfigEntry:
    """Pick which account an account-specific action runs as.

    Availability is public, so searching does not use this. Booking, cancelling,
    paying and door access do: each acts on one person's account and MUST run
    against only that account's token — never silently fall back to another
    person's. ``account`` may be a label, first name, phone (or at least its last
    four digits), entry title or entry id. If it fits more than one account it is
    refused rather than resolved to the first.

    With ``require_explicit`` (every account-specific action), when more than one
    account is configured an ``account`` MUST be given: there is no default, so
    one person can never book, cancel or pay as another by omission. The matched
    entry is the ONLY token used downstream, so a cross-account action is
    impossible without naming — and misnaming — the other account on purpose.
    """
    entries = _loaded_entries(hass)
    if not entries:
        # The services live at the component level now, so they always exist;
        # being called while no account entry is loaded is a user-facing
        # validation error, not a crash. (ServiceValidationError subclasses
        # HomeAssistantError.)
        raise ServiceValidationError("No configured Lazuz account is loaded")
    if account not in (None, ""):
        acc = str(account).strip().lower()
        matches = [e for e in entries if acc and _matches_account(e, acc)]
        if len(matches) == 1:
            return matches[0]
        if matches:
            raise HomeAssistantError(
                f"'{account}' matches more than one Lazuz account "
                f"({_account_labels(matches)}). Refusing to guess whose account to act on."
            )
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


def _find_reservation(entry: LazuzConfigEntry, res_id: str) -> dict[str, Any] | None:
    for r in as_list(entry.runtime_data.coordinator.data.get("reservations")):
        rid = r.get("id") or r.get("reservation_id") or r.get("reservationId") or r.get("_id")
        if rid is not None and str(rid) == str(res_id):
            return r
    return None


def reservation_summary(entry: LazuzConfigEntry, res_id: str) -> str:
    """Which reservation a confirmation is about, from the account's own data."""
    r = _find_reservation(entry, res_id)
    if r is None:
        return f"הזמנה מס' {res_id} (לא נמצאה ברשימת ההזמנות)"
    start = reservation_start(r)
    when = f", {dt_util.as_local(start):%d/%m %H:%M}" if start else ""
    price = r.get("price")
    cost = f", {price} ₪" if price not in (None, "") else ""
    return f"{reservation_title(r)}{when}{cost} (מס' {res_id})"


async def find_payment_request(entry: LazuzConfigEntry, request_id: str) -> dict[str, Any]:
    """The live payment request with this id, or an error.

    A payment is never put to the owner without its amount and payee, so an id the
    account does not currently list is refused.
    """
    try:
        rows = payment_requests(await entry.runtime_data.client.async_get_payment_requests())
    except LazuzError as err:
        raise HomeAssistantError(f"Could not read the account's payment requests: {err}") from err
    for row in rows:
        if row["request_id"] is not None and str(row["request_id"]) == str(request_id):
            return row
    raise HomeAssistantError(f"The account has no pending payment request '{request_id}'")


def payment_summary(row: dict[str, Any]) -> str:
    """Amount, payee and game of one payment request, for its confirmation."""
    amount = f"{row['amount']:g} ₪" if row["amount"] is not None else "סכום לא ידוע"
    details = [str(row[k]) for k in ("player", "club_name", "title") if row.get(k)]
    return " · ".join([amount, *details, f"מס' {row['request_id']}"])


def _reservation_deadline(entry: LazuzConfigEntry, res_id: str) -> datetime | None:
    """The cancel-by deadline (tz-aware) for one reservation of this account."""
    r = _find_reservation(entry, res_id)
    if r is None:
        return None
    return reservation_cancel_until(r)


def _reservation_id(r: dict[str, Any]) -> str | None:
    rid = r.get("id") or r.get("reservation_id") or r.get("reservationId") or r.get("_id")
    return str(rid) if rid is not None else None


def _reservation_row(
    r: dict[str, Any], label: str | None, entry_id: str, now: datetime,
    include_past: bool, *, is_partner: bool, booked_by: str | None,
) -> dict[str, Any] | None:
    """Build one merged reservation row, or None if it is past and filtered out."""
    start = reservation_start(r)
    if not include_past and (start is None or start < now):
        return None
    cancel_until = reservation_cancel_until(r)
    # The app lets you cancel while now is before cancel_until; unknown
    # deadline -> cancellable is None (don't claim either way).
    cancellable = None if cancel_until is None else now < cancel_until
    return {
        "account": label,
        "account_entry_id": entry_id,
        "title": reservation_title(r),
        "start": start.isoformat() if start else None,
        "cancel_until": cancel_until.isoformat() if cancel_until else None,
        "cancellable": cancellable,
        # Whether someone else booked this and invited the account owner, plus
        # that person's name (names only, never phone). False / None for the
        # account's own bookings.
        "is_partner": is_partner,
        "booked_by": booked_by,
        "raw": without_contact_details(r),
    }


def _collect_reservations(
    entries: list[LazuzConfigEntry], now: datetime, include_past: bool = False
) -> list[dict[str, Any]]:
    """Merge reservations from several accounts, each row tagged by its owner.

    Both household members see both accounts' bookings (Omer's choice), so the
    owner must be unambiguous: every row carries ``account`` (the owner's label).
    Includes partner bookings (ones someone else booked and added the account to),
    tagged ``is_partner`` with the booker's ``booked_by`` name; a booking the
    account made itself (same id already in its own list) is never double-counted.
    Each account's own token already fetched both lists — this only merges.
    """
    rows: list[dict[str, Any]] = []
    for e in entries:
        label = account_label(e) or e.title
        data = e.runtime_data.coordinator.data
        owned_ids: set[str] = set()
        for r in active_reservations(data.get("reservations")):
            rid = _reservation_id(r)
            if rid is not None:
                owned_ids.add(rid)
            row = _reservation_row(
                r, label, e.entry_id, now, include_past, is_partner=False, booked_by=None
            )
            if row is not None:
                rows.append(row)
        for r in active_reservations(data.get("partner_reservations")):
            rid = _reservation_id(r)
            if rid is not None and rid in owned_ids:
                continue  # the account booked this itself; keep the owned copy only
            row = _reservation_row(
                r, label, e.entry_id, now, include_past,
                is_partner=True, booked_by=r.get("booked_by_name"),
            )
            if row is not None:
                rows.append(row)
    rows.sort(key=lambda x: x["start"] or "")
    return rows


async def collect_wallets(entries: list[LazuzConfigEntry]) -> dict[str, Any]:
    """Fetch each account's wallet balances live and merge, tagged by owner.

    One GET /users/wallet per account, on demand (never polled), each against
    that account's OWN token — the same cross-account isolation as every other
    account read: one person's token never reads another's wallet. Both members
    see both accounts' balances (Omer's choice), so every row carries ``account``
    (the owner's label). A per-account failure is reported in ``errors`` and
    never aborts the others.
    """
    rows: list[dict[str, Any]] = []
    errors: list[str] = []
    for e in entries:
        label = account_label(e) or e.title
        try:
            data = await e.runtime_data.client.async_get_wallets()
        except LazuzError as err:
            errors.append(f"{label}: {err}")
            continue
        for wallet in parse_wallets(data):
            rows.append({"account": label, "account_entry_id": e.entry_id, **wallet})
    rows.sort(key=lambda x: (str(x.get("account") or ""), str(x.get("club_name") or "")))
    return {"count": len(rows), "wallets": rows, "errors": errors}
