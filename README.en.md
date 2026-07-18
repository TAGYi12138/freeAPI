# freeAPI

> **Disclaimer:** This is an experimental, unofficial tool that uses browser automation to drive third-party AI websites, including DeepSeek, GLM, MiniMax, Bailian, and Devin. This may violate their terms of service. For personal learning and research only; use it at your own risk. This project is not affiliated with any integrated service provider.

English | [简体中文](README.md)

freeAPI is a local, single-user gateway that exposes selected AI web interfaces
through an OpenAI-compatible API. It controls visible or headless Chromium
profiles locally; it is not an official API client for any integrated provider.

## Requirements

- Python 3.10+
- Playwright Chromium
- A personal, authorized account for providers that require login

## Install

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
playwright install chromium
```

## Basic usage

Start the local gateway (the default binds only to `127.0.0.1:8765`):

```bash
freeapi serve
freeapi serve --no-headless
freeapi serve --adapter glm
freeapi serve --adapter deepseek,glm,devin
freeapi serve --adapter devin --model devin-lite
```

The default `--adapter all` enables DeepSeek, GLM, Devin, MiniMax, and Bailian.
Requests are routed by model name; provider browsers start on demand. For a
provider that needs login, run `freeapi open --adapter <name>` first. Each
adapter has a separate profile under `~/.freeapi/profiles/<adapter>`.

Send one message or use the multi-turn local console:

```bash
freeapi send "Hello"
freeapi send "Hello" --think
freeapi chat
freeapi chat --no-think
freeapi token
```

`freeapi chat` maintains context in the browser page session. Type `/exit` or
press Ctrl+C to leave. `freeapi token` prints the local gateway token, stored
at `~/.freeapi/token`.

## Local console

After `serve` starts, open <http://127.0.0.1:8765/> in a browser. The built-in
console provides service status, a playground, model capabilities, request
history and timelines, logs, compatibility tests, API key management, model
routing, and Devin account-pool controls. It is intended for local use and
requires the administrator token for protected operations.

## OpenAI-compatible API

The gateway provides `/v1/models` and `/v1/chat/completions`. Set the client
base URL to `http://127.0.0.1:8765/v1` and use the value from `freeapi token`
as the bearer token:

```bash
curl http://127.0.0.1:8765/v1/chat/completions \
  -H "Authorization: Bearer $(freeapi token)" \
  -H "Content-Type: application/json" \
  -d '{"model":"bailian","messages":[{"role":"user","content":"Hello"}]}'
```

Streaming is supported with `"stream": true`. Each API request starts a fresh
web conversation; the protocol is otherwise compatible with common OpenAI
clients. The `model` value may be a known alias or a model ID supported by the
provider page. `bailian` is an alias for the default Bailian model
`qwen3.7-max`.

## Adapters and model overview

- **Bailian**: the default/fallback adapter; supports model IDs such as
  `qwen3.7-max` and `qwen3.7-Plus`, plus structured output and tool calling.
- **DeepSeek**: `deepseek-v4-flash` (default), `deepseek-v4-pro`; legacy
  `deepseek-chat` and `deepseek-reasoner` aliases remain available.
- **GLM**: `glm-5.2` (default); `glm` and `chatglm` are aliases.
- **MiniMax**: `MiniMax-M3` (default), `MiniMax-M2.7`, and
  `MiniMax-M2.7-highspeed`.
- **Devin (unofficial)**: `devin`/`devin-normal`, `devin-lite`,
  `devin-ultra`, `devin-swe-1.7`, `devin-swe-1.7-lightning`,
  `devin-gpt-5.6`, and `devin-fusion`.

Provider pages, models, and private protocols can change without notice.
Availability may depend on the account, plan, and provider-side feature flags.

## Security and compliance boundaries

- This is a local, single-user tool and defaults to listening only on localhost.
- Use browser automation only with accounts you own or are authorized to use.
  It does not bypass CAPTCHA, Passkeys, device verification, email checks, or
  organizational SSO; complete those steps yourself.
- Do not submit credentials to an untrusted freeAPI instance. Do not commit or
  share `~/.freeapi/`, which can contain browser login state, tokens, profiles,
  and credentials.
- A third-party OTP service may hold or access your TOTP secret and generate
  codes continuously; use one only if you trust it.
- Follow each target website's terms, page rules, and model terms. For stable
  production access, prefer an official provider API such as Bailian's.

## License

This project is released under the MIT License; see [LICENSE](LICENSE).
Copyright (c) 2026 TAGYi12138.

完整文档见中文 [README.md](README.md)。
