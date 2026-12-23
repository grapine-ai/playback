---
title: Configuration
---

# Configuration

This page lists every environment variable Playback reads, its default and effect, and the rules for `.env` files.

## Variables

| Variable | Default | Used by | Effect |
|---|---|---|---|
| `PLAYBACK_ENV_FILE` | `.env` in the current directory | SDK dotenv loader, CLI, server, connector | Path to the dotenv file; an explicit `load_env(path)` argument takes precedence; if the named path is missing, no `.env` fallback is used. |
| `PLAYBACK_INGEST_URL` | `http://localhost:4318` | `init`, `ServerClient`, CLI `--server` fallback, connector `--server` fallback | Server base URL; `init` strips a trailing `/v1/traces` suffix; the CLI and client use the URL as the base. |
| `PLAYBACK_API_KEY` | `pb_dev` for the SDK, CLI and `ServerClient`; unset for server auth; required for the connector | Request key sent as `x-playback-key` | When set on `start_server` or passed as `--key`, API and ingest requests must present it; `GET /` (dashboard HTML), `/index.html`, `/favicon.ico`, `/fonts/inter-tight.woff2`, `/fonts/jetbrains-mono.woff2` and `OPTIONS` bypass auth; the connector requires a non-empty key. |
| `PLAYBACK_SERVICE_NAME` | `OTEL_SERVICE_NAME`, else `agent` | `init` export resource `service.name` | Exported service name. |
| `OTEL_SERVICE_NAME` | `agent` when `PLAYBACK_SERVICE_NAME` is unset | `init` | Fallback service name. |
| `PLAYBACK_LIVE_HOSTS` | empty | fixtures loader, read at package import | Comma-separated hosts or host:port entries kept live and never recorded or replayed; lowercased and blank entries ignored; host entries match subdomains and host:port entries match exactly. |
| `PLAYBACK_LOG_LEVEL` | unset | `tracing._log` | Any non-empty value prints trace export error diagnostics to stderr. |
| `PLAYBACK_HOME` | `~/.playback` | `playback.agents` | Folder holding `agents.json`, the agents registered with `@pb.agent`. |
| `PLAYBACK_CHECK` | unset | `playback.agents` | Set to `1` by `playback-eval check` while it runs your agent, so the check does not rewrite the agent's registration. Do not set it yourself. |
| `PLAYBACK_PRICING` | built-in `DEFAULT_PRICES` | `pricing.load_prices` | Path to a JSON object mapping model prefix to `[input_usd_per_million, output_usd_per_million]`; the longest matching prefix wins; an invalid or unreadable file is silently ignored; unknown models cost 0 and flag the trace `unknownPricing` when token counts are non-zero. |
| `PLAYBACK_DATA_DIR` | `data` directory beside the installed package (repository-root `data/` in a source checkout) | `start_server` when no `--data-dir` and not `--memory` | Directory for `db.json`; `--memory` keeps state in memory only. |
| `HOST` | `127.0.0.1` | `playback-server` | Listen address; `0.0.0.0` accepts other machines (then set a key). |
| `PORT` | `4318` | `playback-server` | Listen port; `0` chooses a free port; a port in use causes exit 1. |
| `LLM_PROVIDER` | empty, treated as `offline` | `providers.selected_provider`, `providers.resolve` | Provider name, case-insensitive; built-ins `anthropic`, `openai`, `openrouter`, `groq`, `together`, `mistral`, `deepseek`, `xai`, `gemini`, `ollama`; any other non-empty name is an OpenAI-compatible endpoint requiring `LLM_URL`; empty or `offline` raises `ProviderConfigError` when a model is resolved. |
| `LLM_URL` | provider's default URL (Anthropic SDK default for `anthropic`, the built-in table for others; required for custom names) | `providers.resolve` | Endpoint URL; its host is added to live hosts automatically unless skipped. |
| `LLM_API_KEY` | none; required for built-in providers except `ollama`; optional for custom endpoints (a placeholder key is used if missing) | `providers.resolve` | Provider credential. |
| `LLM_MODEL` | `claude-opus-5-5` for `anthropic`, `gpt-6.2-astra` for `openai`; required for other providers and custom endpoints | `providers.resolve` | Model identifier. |
| `JUDGE_ENABLED` | false | `providers.judge_enabled`, `llm_judge` | Accepts `1`, `true`, `yes` or `on` case-insensitively; enables default `llm_judge` scorers; `complete=` or `enabled=` on `llm_judge` overrides it. |
| `JUDGE_PROVIDER` | empty: same as `LLM_PROVIDER` | `providers.resolve_judge` | Provider name for the judge; a different provider does not inherit empty `JUDGE_*` values from `LLM_*`. |
| `JUDGE_URL` | inherited `LLM_URL` when `JUDGE_PROVIDER` is empty or equals `LLM_PROVIDER`, else the judge provider's default or required | `providers.resolve_judge` | Judge endpoint. |
| `JUDGE_API_KEY` | inherited `LLM_API_KEY` only when the judge provider is inherited, else required for built-in judge providers | `providers.resolve_judge` | Judge credential. |
| `JUDGE_MODEL` | inherited `LLM_MODEL` when inherited, else the judge provider's default or required | `providers.resolve_judge` | Judge model identifier. |

## .env file rules

The loader in `playback/env.py` supports these rules:

- Lines have the form `KEY=value`; an `export ` prefix is accepted.
- Single- or double-quoted values keep everything inside the quotes. In double quotes, `\n` becomes a newline and `\"` becomes a double quote.
- An unquoted value ends at a `#` that follows the start of the value or whitespace; a `#` inside a value without preceding whitespace stays part of the value.
- Blank lines and full-line `#` comments are ignored. Invalid lines are skipped.
- Keys match `[A-Za-z_][A-Za-z0-9_]*`.
- An empty value means "not set": `parse_env` keeps it, and `load_env` skips it.
- There is no variable expansion; `${OTHER}` stays literal.
- Files are read as UTF-8 with BOM tolerance (`utf-8-sig`).

`playback.env.loaded_keys()` returns a mapping from each key loaded from a file to that file path.

## Loading order and precedence

`load_env(path=None, *, override=False)` chooses the dotenv file in this order:

1. The explicit `path` argument.
2. `PLAYBACK_ENV_FILE`.
3. `.env` in the current working directory.

Only an existing file is used. If `PLAYBACK_ENV_FILE` names a missing path, no `.env` fallback is used. The function returns the loaded path or `None`.

Real non-empty environment variables win by default: a value from the file is applied only when `os.environ.get(key)` is falsy, so an empty real value is treated as unset and replaced from the file. Pass `override=True` to let the file replace existing values.

The CLI calls `load_env()` before parsing options, the server calls it after parsing options, and the connector calls it before parsing. In your own SDK code call `pb.load_env()` once at start-up.

See [Use any OpenAI-compatible model](../guides/model-providers.md) and [Monitors and suggestions](../concepts/monitors.md).
