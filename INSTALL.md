# Installing the Lazuz Home Assistant integration

## 1. Copy the files
Copy the whole folder `custom_components/lazuz/` into your HA config directory, so you have:
    /config/custom_components/lazuz/__init__.py
    /config/custom_components/lazuz/manifest.json
    ... (all the files)
Use Samba, the File editor / Studio Code Server add-on, or SSH:
    # from this package root, e.g.:
    scp -r custom_components/lazuz root@<HA-IP>:/config/custom_components/

## 2. Restart Home Assistant
Settings → System → Restart (or I can restart it for you via the connector).

## 3. Add the integration (sign in)
Settings → Devices & Services → Add Integration → "Lazuz".
Pick the server (Production) and enter your phone number → you get an SMS code → enter it.
(Or I can drive this step for you via the connector once the files are in place.)

## 4. Optional: set your club ID
On the Lazuz integration → Configure → enter your preferred Club ID.
This enables the "Open door" button and the "Can open door" sensor.

## Notes
- Some payload shapes (reservation fields, the signup `user` object) are best-effort
  and may need a tweak once validated against live responses.
- The integration refreshes the access token lazily (only when a call returns 401),
  not on a timer, to minimise token rotation.
