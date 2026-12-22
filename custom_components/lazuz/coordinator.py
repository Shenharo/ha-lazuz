"""Data update coordinator for Lazuz."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import LazuzApiError, LazuzAuthError, LazuzClient
from ._parse import as_list, parse_users, reservation_booker_id
from .const import (
    CONF_CLUB_ID,
    RESERVATION_LOOKAHEAD_DAYS,
    RESERVATION_LOOKBACK_DAYS,
    UPDATE_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)


class LazuzCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Polls read-only Lazuz data (reservations, favorites, catalog, door state)."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: LazuzClient) -> None:
        super().__init__(hass, _LOGGER, name="lazuz", update_interval=UPDATE_INTERVAL)
        self.entry = entry
        self.client = client
        # Static catalog — the court-type list almost never changes, so fetch it
        # once and reuse it rather than hitting the server every poll.
        self._court_types: Any = None

    @property
    def club_id(self) -> Any:
        return self.entry.options.get(CONF_CLUB_ID) or self.entry.data.get(CONF_CLUB_ID)

    async def _build_court_catalog(self) -> list[dict[str, Any]]:
        """Fetch the court-type catalog across ALL sport categories, once.

        /client-app/court-type is per-category and defaults to category 1
        (tennis), so a single call misses padel and other sports. We list the
        categories and pull each one's court types, tagging every entry with its
        category so a sport name like 'padel'/'פאדל' resolves to both its
        court_type id and its category. Fetched once at setup and cached.
        """
        def _rows(payload: Any) -> list[dict[str, Any]]:
            if isinstance(payload, list):
                return [x for x in payload if isinstance(x, dict)]
            if isinstance(payload, dict):
                for key in ("data", "items", "result", "results"):
                    if isinstance(payload.get(key), list):
                        return [x for x in payload[key] if isinstance(x, dict)]
            return []

        categories: list[Any] = []
        try:
            for c in _rows(await self.client.async_categories()):
                cid = c.get("id", c.get("category", c.get("_id")))
                if cid is not None:
                    categories.append(cid)
        except LazuzApiError as err:
            _LOGGER.debug("category list fetch failed: %s", err)
        if not categories:
            categories = [1, 2]  # fallback: tennis, padel

        catalog: list[dict[str, Any]] = []
        for cat in categories:
            try:
                rows = _rows(await self.client.async_court_types(category=cat))
            except LazuzApiError as err:
                _LOGGER.debug("court-type fetch for category %s failed: %s", cat, err)
                continue
            for entry in rows:
                tagged = dict(entry)
                tagged.setdefault("category", cat)
                catalog.append(tagged)
        return catalog

    async def _fetch_partner_reservations(
        self, start: str, end: str
    ) -> list[dict[str, Any]]:
        """Bookings where this account is an invited partner, with the booker's
        NAME resolved (the record carries only a user id).

        Mirrors the app: one GET /client-app/partner/reservations/, then — only
        when there are any — one GET /client-app/users/ to turn the booker ids
        into names, exactly as the app's reservations screen does. Names only;
        phone numbers are never read. Each row is tagged is_partner=True and
        booked_by_name. Any failure is logged and yields an empty list so the
        account's own reservations are unaffected.
        """
        try:
            partner = await self.client.async_get_partner_reservations(start, end)
        except LazuzApiError as err:
            _LOGGER.debug("partner reservations fetch failed: %s", err)
            return []
        # TEMP probe (DEBUG, PII-safe: logs shape and field NAMES only, never
        # values) to diagnose why invited-partner bookings do not come through.
        # Remove once the partner response shape is confirmed against live data.
        _LOGGER.debug("partner fetch window from=%s to=%s", start, end)
        if isinstance(partner, dict):
            _LOGGER.debug(
                "partner raw dict: %s",
                {k: (f"list[{len(v)}]" if isinstance(v, list) else type(v).__name__)
                 for k, v in partner.items()},
            )
            for v in partner.values():
                if isinstance(v, list) and v and isinstance(v[0], dict):
                    _LOGGER.debug("partner first-item field names: %s", sorted(v[0].keys()))
                    break
        elif isinstance(partner, list):
            _LOGGER.debug(
                "partner raw list len=%d first field names=%s", len(partner),
                sorted(partner[0].keys()) if partner and isinstance(partner[0], dict) else None,
            )
        else:
            _LOGGER.debug("partner raw type=%s", type(partner).__name__)
        rows = as_list(partner)
        booker_ids = sorted({
            str(reservation_booker_id(r))
            for r in rows
            if reservation_booker_id(r) is not None
        })
        names: dict[str, str] = {}
        if booker_ids:
            try:
                names = parse_users(
                    await self.client.async_get_users_by_ids(",".join(booker_ids))
                )
            except LazuzApiError as err:
                _LOGGER.debug("partner booker-name lookup failed: %s", err)
        for r in rows:
            bid = reservation_booker_id(r)
            r["booked_by_name"] = names.get(str(bid)) if bid is not None else None
            r["is_partner"] = True
        return rows

    async def _async_update_data(self) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        start = (now - timedelta(days=RESERVATION_LOOKBACK_DAYS)).date().isoformat()
        end = (now + timedelta(days=RESERVATION_LOOKAHEAD_DAYS)).date().isoformat()
        data: dict[str, Any] = {
            "reservations": [], "partner_reservations": [], "favorites": [],
            "court_types": [], "can_open_door": None, "active_door": None,
        }
        # Proactive token renewal before expiry (mirrors the app's JWT timer).
        try:
            await self.client.async_ensure_valid_token()
        except LazuzAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except LazuzApiError as err:
            _LOGGER.debug("proactive refresh skipped: %s", err)

        try:
            data["reservations"] = await self.client.async_get_reservations(start, end)
            data["favorites"] = await self.client.async_get_favorites()
        except LazuzAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except LazuzApiError as err:
            raise UpdateFailed(f"fetch failed: {err}") from err

        # Partner bookings: ones someone else booked and added this user to. The
        # app's reservations screen loads these from a separate endpoint alongside
        # the user's own, so we do the same — one GET per cycle, no extra polling.
        # A failure here is non-fatal: the user's own reservations still show.
        data["partner_reservations"] = await self._fetch_partner_reservations(start, end)

        if self._court_types is None:
            self._court_types = await self._build_court_catalog()
        data["court_types"] = self._court_types or []

        if self.club_id:
            try:
                data["can_open_door"] = await self.client.async_can_open_door(self.club_id)
                data["active_door"] = await self.client.async_get_active_door(now.date().isoformat())
            except LazuzApiError as err:
                _LOGGER.debug("door state fetch failed: %s", err)
        return data
