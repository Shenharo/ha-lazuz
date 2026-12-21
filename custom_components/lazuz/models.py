"""Runtime data types for the Lazuz integration."""
from __future__ import annotations

from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntry

from .api import LazuzClient
from .coordinator import LazuzCoordinator


@dataclass
class LazuzRuntimeData:
    client: LazuzClient
    coordinator: LazuzCoordinator


type LazuzConfigEntry = ConfigEntry[LazuzRuntimeData]
