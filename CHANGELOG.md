# Changelog

## 0.3.0

- Added a Devin assisted-login state machine with visible-browser human handoff.
- Added optional Windows DPAPI protection for saved GitHub credentials and TOTP setup keys.
- Added one-time credential mode, local RFC 6238 TOTP generation, login cancellation and saved-credential deletion.
- Added the account login wizard and live login status to the local operations console.
- Added SQLite schema version 6 for DPAPI ciphertext metadata; plaintext credentials are never stored or returned.

## 0.2.0

- Added the Devin private-web adapter with model selection, image input, usage lookup and temporary-session cleanup.
- Added persistent multi-account scheduling, balance thresholds, cooldowns and online account lifecycle controls.
- Added the local operations console, request timelines, statistics, compatibility tests and redacted log history.
- Added scoped API keys with model allowlists, concurrency, per-minute and daily limits, editing and rotation.
- Added persistent model aliases, request export, alerts, database backup/restore and readiness checks.
- Added versioned SQLite migrations and Windows installation, startup, upgrade and verification scripts.

## 0.1.0

- Initial local browser-backed OpenAI-compatible gateway.
