# Icon / logo

icon.png / logo.png are derived from the Lazuz app's own icon asset, for a
personal integration (the mark belongs to Lazuz; not an original work and not
for redistribution as such).

## How the icon shows in Home Assistant (no brands PR)

Home Assistant's integration/device tile icons normally come from the
home-assistant/brands CDN, which needs a public PR. To avoid that, the logo is
surfaced locally:

- `custom_components/lazuz/logo.png` is bundled inside the component so HACS
  deploys it (the copies in the repo root are NOT deployed by HACS).
- `__init__.py` registers a static path once per HA process with the current
  API: `hass.http.async_register_static_paths([StaticPathConfig("/lazuz/logo.png", <abs path>, False)])`.
- `entity.py` sets `_attr_entity_picture = "/lazuz/logo.png"` on the base
  entity, so every Lazuz entity (and the device view) shows the Lazuz logo.

This does not change the Integrations-page brand tile itself (only a brands PR
can do that), but it puts the Lazuz mark on the entities and device.
