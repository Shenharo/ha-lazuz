"""Constants for the Lazuz integration."""
from __future__ import annotations

from datetime import timedelta

DOMAIN = "lazuz"

# API base URLs for the Lazuz service
BASE_PROD = "https://server.lazuz.co.il"
BASE_STAGING = "https://server-dev.lazuz.co.il"
DEFAULT_BASE = BASE_PROD

# Config entry keys
CONF_BASE_URL = "base_url"
CONF_PHONE = "phone"
CONF_ACCESS_TOKEN = "access_token"
CONF_REFRESH_TOKEN = "refresh_token"
CONF_CLUB_ID = "club_id"  # optional preferred club for door/availability

# Config flow transient keys
CONF_CODE = "code"

UPDATE_INTERVAL = timedelta(minutes=5)

# How far ahead to pull reservations for the calendar/sensors (days)
RESERVATION_LOOKAHEAD_DAYS = 30
RESERVATION_LOOKBACK_DAYS = 1
