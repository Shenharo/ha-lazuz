"""Constants for the Lazuz integration.

Base URLs, endpoints, parameter names and the auth scheme all mirror the Lazuz
app's own HTTP client exactly (its RestService), so the server treats Home
Assistant the same as the app.

RECONSTRUCTED VALUES — read this:
Parts of the sign-up/verification `user` object are built in the app's native
(Flutter) code, which is not present in the analyzed package, so the exact field
set could not be read statically. The values in RECON_USER / RECON_DEVICE below
are well-formed, plausible reconstructions chosen to match what such an app
sends; each is documented with its reasoning. The morning's live SMS test is the
arbiter of the exact set, and the client logs the server's response so the
remaining field(s) can be pinned down quickly.
"""
from __future__ import annotations

from datetime import timedelta

DOMAIN = "lazuz"

# --- API hosts (from the app's environment configuration) -------------------
BASE_PROD = "https://server.lazuz.co.il"
BASE_STAGING = "https://server-dev.lazuz.co.il"
DEFAULT_BASE = BASE_PROD

# --- config entry keys ------------------------------------------------------
CONF_BASE_URL = "base_url"
CONF_PHONE = "phone"
CONF_ACCESS_TOKEN = "access_token"
CONF_REFRESH_TOKEN = "refresh_token"
CONF_DEVICE_ID = "device_id"          # stable per-install id (mirrors the app's device id)
CONF_CLUB_ID = "club_id"              # optional preferred club (enables door entities)
CONF_USER = "user"                    # the user object echoed back from sign-up

# transient config-flow keys
CONF_CODE = "code"
CONF_NAME = "name"

# --- polling ----------------------------------------------------------------
UPDATE_INTERVAL = timedelta(minutes=5)
RESERVATION_LOOKAHEAD_DAYS = 30
RESERVATION_LOOKBACK_DAYS = 1

# --- platform marker the app uses -------------------------------------------
# The app sets currentPlatform='android' and sends android=1 on sign-up.
PLATFORM_ANDROID = "android"

# --- reconstructed device/user fields (see module docstring) ----------------
# Each entry documents WHY the value is shaped this way. These are only used to
# build the sign-up / verification `user` object; they are overridden by any
# field the server returns from sign-up (we echo that back verbatim).
#
# android=1: the app adds this literally in signUpUser() (seen in RestService).
# platform:  the app tracks currentPlatform='android'.
# A notification/push token is NOT included here on purpose: the app registers
#   it through a SEPARATE endpoint (POST /client-app/notification-tokens/
#   {registrationToken}), not inside the sign-up user object.
RECON_STATIC_USER: dict = {
    "android": 1,            # literal, from the app's signUpUser()
    "platform": "android",   # from currentPlatform
}
# A reasonable client/app version string. The app compares environment.version
# server-side only for message filtering (min_target), not as an auth gate; a
# plausible value avoids being treated as an ancient client. Flagged as a guess.
RECON_APP_VERSION = "1.0.0"
