"""services.yaml must load, or Home Assistant drops every action description."""
from __future__ import annotations

from pathlib import Path

from homeassistant.helpers.service import _SERVICES_SCHEMA
from homeassistant.util.yaml import load_yaml

SERVICES_YAML = Path(__file__).parent.parent / "custom_components/lazuz/services.yaml"


def test_services_yaml_matches_home_assistant_schema() -> None:
    _SERVICES_SCHEMA(load_yaml(str(SERVICES_YAML)))
