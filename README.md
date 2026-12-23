# Lazuz — Home Assistant integration

An **unofficial** Home Assistant custom integration for the Lazuz sports-booking
service. Not affiliated with or endorsed by Lazuz.

## Features
- Sign in with your phone number (one-time SMS code).
- Sensors: next reservation, number of upcoming reservations.
- Binary sensors: service connectivity, and (with a club set) whether a door can be opened now.
- A calendar of your upcoming reservations.
- A button to open a club door (when a preferred club is configured).
- Services: `query_availability`, `cancel_reservation`, `open_door`, `get_charging_url`, `pay_reservation`.

Anything that books, cancels, pays or opens a door first sends a notification to the account owner's
phone, and happens only if they tap Confirm there within five minutes.

## Install

### HACS (custom repository)
1. HACS → menu → **Custom repositories**.
2. Add this repository, category **Integration**.
3. Install **Lazuz**, then restart Home Assistant.
4. Settings → Devices & Services → **Add Integration** → *Lazuz*.

### Manual
Copy `custom_components/lazuz/` into your HA `config/custom_components/` directory and restart.

## Configuration
Add the integration, choose the server (Production), enter your phone number, then the SMS code.
Optional: open the integration's **Configure** to set a preferred club ID, which enables the
door button and the "can open door" sensor.

The phone is chosen when the account is added, and can be changed later under **Configure**. Confirmations
go only there. An account that was added before this setting existed needs it set once under **Configure**;
until then those actions are refused.

## Notes
- The integration refreshes its access token only when a request returns `401` (no background
  timer), to stay close to the app's own behaviour and minimise token rotation.
- Some response shapes are best-effort and may be refined against live data.

## Disclaimer
For personal use. Use at your own risk. The authors are not responsible for any booking,
charge, or door action performed through this integration.
