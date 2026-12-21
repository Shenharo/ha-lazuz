# AGENTS.md

Guidance for anyone — human or AI — contributing to this repository. Every change
must meet these expectations **before** it is committed or pushed.

## What this is

A Home Assistant custom integration (`custom_components/lazuz`) for the Lazuz (לזוז)
sports-court booking service. It is an **unofficial** client, built by
reverse-engineering the official Android app. Treat the Lazuz server as a shared,
third-party resource we do not own.

## Non-negotiables

### 1. App fidelity — never overload Lazuz's servers
- Mirror the real app's HTTP behaviour 1:1: same endpoints, request bodies, headers,
  auth scheme and token-refresh flow.
- No background polling beyond the minimum needed to keep entities fresh (the
  coordinator interval is deliberately gentle). Never loop over endpoints; batch the
  way the app does (e.g. `club-list` then a single `clubs-by-ids`).
- On-demand actions (search, availability) fetch only when the user asks, like the app.

### 2. No PII or secrets — ever — in the repo or in logs
- Never commit a phone number, name, email, token, SMS code, a coordinate near a real
  home, or any other PII — not in code, comments, tests, fixtures, commit messages,
  diagnostics or logs.
- **Scan the full diff and the whole tree for PII/secrets before every push.**
- Logs never contain tokens, credentials, one-time codes, raw response bodies or PII.
  Log key names, not values (`_safe_keys`). Diagnostics redacts every secret and PII field.

### 3. Security of actions
- Money-moving or irreversible actions (book, cancel, pay, open-door) are never
  performed without explicit user confirmation.
- Account-specific actions (book / cancel / status / pay / door) run **only** against
  the explicitly selected account's token, and never fall back to another account.
  `find_court` and availability are account-agnostic (public data).
- Never probe, test or exploit weaknesses in the Lazuz server/API. This is a defensive
  client only; report observations to the maintainer instead.

### 4. HA Platinum quality tier
Target the Home Assistant Integration Quality Scale **Platinum** tier; every change
keeps or improves the score:
- Fully async; no blocking I/O in the event loop; use the injected aiohttp session.
- **Full type hints on every function and method**; ship `py.typed`; pass strict type
  checking (mypy strict).
- Config flow + reauth; diagnostics with redaction; explicit `PARALLEL_UPDATES`.
- Entities use `has_entity_name`, stable unique IDs, device info and translations.

### 5. Code quality
- **No code duplication** — factor shared logic into helpers.
- Full type hinting on all functions.
- **Uniform error handling**: every failure talking to the Lazuz API or to Home
  Assistant raises/returns a clear, specific message and never crashes silently. Use the
  typed exceptions (`LazuzError`, `LazuzAuthError`, `LazuzApiError`) and HA's
  `ConfigEntryAuthFailed` / `UpdateFailed`.
- Idiomatic, PEP 8-compliant Python; no code smells.

### 6. Tests
- **Full pytest coverage for every feature, each tested in isolation** — happy path and
  failure paths: auth, token refresh, `find_court` (tennis + padel),
  `club-list` / `clubs-by-ids`, the booking/cancel request + phone-confirmation flow,
  cross-account protection, multi-account, config-flow + reauth.
- A feature is not done until it has tests.

#### Testing policy (mandatory)
- **Every test mocks the entire Lazuz API.** No test — unit or integration — ever calls
  the real Lazuz server. Use `aioresponses` / HA's `aioclient_mock` with fixtures built
  from real captured responses (`club-list`, `availble-slots`, `clubs-by-ids`,
  `signup-sms` / `verification-sms` / login, `users/token`, `reservations`).
- Cover **both** success and failure paths: HTTP 500, failed verification, expired/invalid
  token (401 + refresh), transport errors, malformed/empty bodies.
- **Integration tests run via `pytest-homeassistant-custom-component`** against an
  in-memory Home Assistant instance (config-flow + reauth, entity setup, coordinator,
  services) — wired to the mocked API only, never the network.
- **CI never touches the network / the Lazuz server.** Any end-to-end check against a live
  Home Assistant and the real Lazuz server is **manual only**, run outside CI, and kept
  minimal so it never loads Lazuz's servers.
- Fixtures contain **no PII** — scrub phone numbers, names, tokens and home-adjacent
  coordinates from any captured response used as a fixture.

## Before every push
1. Run the test suite.
2. Scan the whole tree and the diff for PII/secrets.
3. Confirm no new code duplication, and that type hints are complete.
