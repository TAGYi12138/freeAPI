# Changelog

## Unreleased

- Changed Devin account onboarding to use the current two-step Devin email/password form directly, while retaining GitHub OAuth as a compatibility fallback.
- Simplified the console login dialog to Devin email/password and updated account aliases to use the email local-part.
- Added sequential bulk Devin account onboarding for `email----password` lists, with local validation, immediate input clearing, masked results and cancellation.
- Idle provider browser contexts now close after usage checks, successful Devin logins and one-shot OpenAI conversations, preventing persistent `about:blank` windows from accumulating.
- Added per-account balance refresh controls that also update the account row, aggregate balance summary and usage history.

## 0.3.7

- MiniMax now deletes temporary conversations through the web UI because the signed DELETE API cannot be replicated; only the active conversation is removed.

## 0.3.6

- Fixed MiniMax image messages not being sent by submitting via the dedicated send button instead of Enter.

## 0.3.5

- MiniMax now disables “Agent 团队” before sending so API calls use the plain single-model path.

## 0.3.4

- Fixed MiniMax empty replies caused by request-body rewriting invalidating request signatures; requests are now left untouched and use the UI-selected model (default MiniMax-M3), with UI model switching pending.

## 0.3.3

- Added per-provider browser login buttons for non-Devin adapters in the bundled console.

## 0.3.2

- Added the MiniMax private-web adapter (agent.minimaxi.com) with MiniMax-M3 / MiniMax-M2.7 / MiniMax-M2.7-highspeed, switchable deep thinking on M3, image input, in-flight cancel via `session/{id}/abort` and temporary-session cleanup.
- Extended the packet-capture script with an `--adapter-discovery` mode that captures every endpoint needed to onboard a new web-chat model in one pass.

## 0.3.1

- Account IDs are now fixed to the supplied GitHub username (or email local-part); duplicates receive a server-generated `YYYYMMDD-HHMMSS` suffix instead of numeric aliases.
- The console now opens the assisted-login dialog before account creation; one onboarding request creates the account/Profile and starts login, rolling back startup validation failures.
- Added a restricted external OTP provider mode for `https://kloping.top/api/2fa0` with HTTPS/host/path validation, no redirects, bounded responses and strict six-digit JSON parsing.
- Added inline login validation and visible 409 diagnostics for TOTP setup keys, current codes and provider URLs.
- Extended DPAPI credential protection and log redaction to external OTP URLs and their `secret` query parameter.
- Updated assisted login from a sanitized production capture: use the current `/login` flow, distinguish optional passkey/recovery links from blocking challenges, restrict OAuth consent clicks, and wait past `/auth/callback` for the authenticated app page.
- Fixed a TOTP submission race where navigation to Devin's callback invalidated the old GitHub locator and incorrectly marked a successful login as failed; browser-error URLs now redact every query value.
- Added a metadata-only visible-browser login discovery script that excludes input values, bodies, headers, cookies, storage and query values.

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
