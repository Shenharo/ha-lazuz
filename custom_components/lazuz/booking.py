"""Confirmation-gated booking and cancellation for Lazuz.

Booking and cancelling move money and are hard to undo, so neither is ever
performed by a bare service call or by the assistant. Instead ``request_book`` /
``request_cancel`` fire an actionable push notification to the account owner's
phone; ONLY their tap on "Confirm", and only within a few minutes, executes the
action. This mirrors the app's own "you tap to book" flow and keeps the
assistant (and any automation) unable to spend money on its own.

Nothing here logs reservation ids, names, phones or tokens.
"""
from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass
from functools import partial
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later

from .const import (
    ACTION_CONFIRM,
    ACTION_DISMISS,
    DOMAIN,
    EVENT_MOBILE_APP_NOTIFICATION_ACTION,
    REQUEST_TTL,
)

_LOGGER = logging.getLogger(__name__)

_TTL_SECONDS = REQUEST_TTL.total_seconds()


@dataclass
class PendingAction:
    """One booking/cancellation awaiting the user's phone confirmation."""

    request_id: str
    action: str          # "book" | "cancel"
    entry_id: str        # which account acts (its token is the only one used)
    params: dict[str, Any]
    summary: str
    dry_run: bool
    expires: float       # unix seconds


def build_reservation_payload(params: dict[str, Any]) -> dict[str, Any]:
    """Assemble the body for POST /users/reservations/new.

    WARNING — NOT YET VERIFIED against the app's native builder in this build.
    The field *names* come from the app's CreateReservationPayload
    (new_order_screen/model/create_res_payload.dart), but the exact values and
    defaults the native code fills are not all reproduced here yet. Because
    booking is money-moving, the book path defaults to a dry run (no POST) until
    this payload is verified field-by-field against the decompiled builder with a
    single, deliberate real reservation. Cancellation does NOT use this — it is
    the simple, already-verified PATCH /users/reservations/cancel.
    """
    def g(*keys: str, default: Any = None) -> Any:
        for k in keys:
            if params.get(k) not in (None, ""):
                return params[k]
        return default

    return {
        "club_id": g("club_id"),
        "court_id": g("court_id"),
        "court_type": g("court_type"),
        "start_date": g("start_date", "date"),
        "start_time": g("start_time", "time"),
        "end_date": g("end_date", "date"),
        "end_time": g("end_time"),
        "duration": g("duration", default=60),
        "price": g("price"),
        "title": g("title", default=""),
        "type": g("type", default="reservation"),
    }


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
                "in the integration's options, or pass 'notify_target'."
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
            "message": req.summary,
            "data": {
                "tag": f"lazuz_{req.request_id}",
                "actions": [
                    {"action": f"{ACTION_CONFIRM}_{req.request_id}",
                     "title": "אשר", "authenticationRequired": True},
                    {"action": f"{ACTION_DISMISS}_{req.request_id}",
                     "title": "בטל", "destructive": True},
                ],
            },
        }
        await self.hass.services.async_call("notify", service, payload, blocking=True)

    @callback
    def _expire(self, request_id: str, _now: Any = None) -> None:
        self._pending.pop(request_id, None)
        self._timers.pop(request_id, None)

    def _take(self, request_id: str) -> PendingAction | None:
        req = self._pending.pop(request_id, None)
        cancel = self._timers.pop(request_id, None)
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

    async def async_confirm(self, request_id: str) -> Any:
        """Execute a pending request by id (manual/dashboard confirm; also tests)."""
        req = self._take(request_id)
        if req is None:
            raise HomeAssistantError("No pending Lazuz request with that id (it may have expired)")
        if req.expires < time.time():
            raise HomeAssistantError("That Lazuz request has expired")
        return await self.async_execute(req)

    async def async_execute(self, req: PendingAction) -> Any:
        """Run a confirmed request against ONLY its own account's token."""
        entry = self.hass.config_entries.async_get_entry(req.entry_id)
        if entry is None or not getattr(entry, "runtime_data", None):
            _LOGGER.warning(
                "Confirmed Lazuz %s skipped: its account is no longer loaded", req.action
            )
            return None
        client = entry.runtime_data.client
        if req.action == "cancel":
            result = await client.async_cancel_reservation(req.params["res_id"])
            _LOGGER.info("Lazuz cancellation executed after user confirmation")
            return result
        if req.action == "book":
            payload = build_reservation_payload(req.params)
            if req.dry_run:
                _LOGGER.info("Lazuz DRY-RUN booking confirmed — no reservation created")
                return {"dry_run": True, "would_send": payload}
            result = await client.async_create_reservation(payload)
            _LOGGER.info("Lazuz booking executed after user confirmation")
            return result
        _LOGGER.warning("Unknown Lazuz pending action; ignored")
        return None


def get_manager(hass: HomeAssistant) -> LazuzBookingManager:
    """Return the shared booking manager, creating it on first use."""
    store = hass.data.setdefault(DOMAIN, {})
    mgr = store.get("booking")
    if mgr is None:
        mgr = LazuzBookingManager(hass)
        store["booking"] = mgr
    return mgr
