"""Constants for the Lazuz integration.

Base URLs, endpoints, parameter names, request bodies, headers and the auth
scheme all mirror the Lazuz Android app's own HTTP client, so the server treats
Home Assistant the same as the app.

These values were recovered by static analysis of the app's native Dart code
(libapp.so, Dart 3.10.4) — the real request builders in
``services/auth.dart`` and ``services/request/request_service.dart`` — not
guessed. Notably:
  * verification-sms body is  {vCode, phone, user:{name, policyApprove, phone}}
  * the app sends custom headers (x-platform, x-app-version, x-session-id,
    x-firebase-appcheck, locale) on every request.
The one thing HA cannot reproduce is a genuine Firebase App Check token
(x-firebase-appcheck); see api.py for how that is handled.
"""
from __future__ import annotations

from datetime import timedelta

DOMAIN = "lazuz"

# The integration's own icon is shipped as custom_components/lazuz/brand/
# (icon.png 256x256, icon@2x.png 512x512). Home Assistant 2026.3+ loads an
# integration's icon from that local brand/ folder, so no home-assistant/brands
# PR and no code are needed for the icon to appear.

# --- API hosts (from the app's environment configuration) -------------------
BASE_PROD = "https://server.lazuz.co.il"
DEFAULT_BASE = BASE_PROD

# --- config entry keys ------------------------------------------------------
CONF_BASE_URL = "base_url"
CONF_PHONE = "phone"
CONF_ACCESS_TOKEN = "access_token"
CONF_REFRESH_TOKEN = "refresh_token"
CONF_DEVICE_ID = "device_id"          # stable per-install id (used for x-session-id)
CONF_CLUB_ID = "club_id"              # optional preferred club (enables door entities)
CONF_USER = "user"                    # the user object echoed back from sign-up
CONF_NAME = "name"                    # the member's registered display name (required)
CONF_LABEL = "label"                  # short display label per account (e.g. first name)
CONF_NOTIFY_SERVICE = "notify_service"  # notify.* service to ping for confirmations

# transient config-flow keys
CONF_CODE = "code"

# --- confirmation-gated actions (booking / cancelling) ----------------------
# A booking or cancellation request fires an actionable push notification and is
# executed ONLY by the user's tap on it, and only within this window. Booking
# and cancelling move money / are hard to undo, so neither is ever done by a
# bare service call or by the assistant — the phone tap is the single gate.
REQUEST_TTL = timedelta(minutes=5)
EVENT_MOBILE_APP_NOTIFICATION_ACTION = "mobile_app_notification_action"
ACTION_CONFIRM = "LAZUZ_CONFIRM"
ACTION_DISMISS = "LAZUZ_DISMISS"

# --- polling ----------------------------------------------------------------
# The app does NO periodic background polling — it fetches on demand when the
# user opens a screen. Home Assistant must poll to keep entities fresh, so we
# keep that to the gentlest cadence that still makes the "next reservation"
# sensor useful: once every 30 minutes, far lighter than a person refreshing
# the app. Static catalogs (court types) are fetched once, not every cycle.
UPDATE_INTERVAL = timedelta(minutes=30)
RESERVATION_LOOKAHEAD_DAYS = 30
RESERVATION_LOOKBACK_DAYS = 1

# --- values the app sends (recovered from libapp.so) ------------------------
# x-platform header and the signup body's "android" flag.
PLATFORM_ANDROID = "android"
# x-app-version header value / signup body "version". Matches the analyzed build.
APP_VERSION = "5.2.81"
# The app's verification `user` object carries policyApprove: the member has
# accepted the terms (true for any existing, logged-in account).
POLICY_APPROVE = True
# Default locale header the app sends.
DEFAULT_LOCALE = "he"
