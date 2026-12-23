---
title: Use any OpenAI-compatible model
---

# Use any OpenAI-compatible model

This guide shows how to select a model provider with four `.env` settings, use a custom OpenAI-compatible endpoint and switch the optional LLM judge on.

## The four settings

The agent's model is configured by four settings in `.env` or the real environment:

- `LLM_PROVIDER`: the provider name
- `LLM_URL`: the API endpoint; optional for built-in providers, required for any other name
- `LLM_API_KEY`: the provider credential
- `LLM_MODEL`: the model ID

```text
LLM_PROVIDER=openai
LLM_URL=
LLM_API_KEY=sk-your-key
LLM_MODEL=gpt-6.2-astra
```

Empty values mean "not set". Real environment variables win over the file unless `load_env(override=True)` is used. The `playback-eval` CLI, the server and the connector load `.env` automatically; in your own code call `pb.load_env()` once at start-up. See [Configuration](../reference/configuration.md) for the `.env` rules.

## Built-in providers

`providers.BUILTIN` defines these providers:

| Provider | API | Default URL | Key | Default model |
|---|---|---|---|---|
| `anthropic` | Anthropic Messages (`anthropic` SDK) | SDK default `https://api.anthropic.com` | Required | `claude-opus-5-5` |
| `openai` | OpenAI-compatible (`openai` SDK) | `https://api.openai.com/v1` | Required | `gpt-6.2-astra` |
| `openrouter` | OpenAI-compatible (`openai` SDK) | `https://openrouter.ai/api/v1` | Required | Set `LLM_MODEL` |
| `groq` | OpenAI-compatible (`openai` SDK) | `https://api.groq.com/openai/v1` | Required | Set `LLM_MODEL` |
| `together` | OpenAI-compatible (`openai` SDK) | `https://api.together.xyz/v1` | Required | Set `LLM_MODEL` |
| `mistral` | OpenAI-compatible (`openai` SDK) | `https://api.mistral.ai/v1` | Required | Set `LLM_MODEL` |
| `deepseek` | OpenAI-compatible (`openai` SDK) | `https://api.deepseek.com/v1` | Required | Set `LLM_MODEL` |
| `xai` | OpenAI-compatible (`openai` SDK) | `https://api.x.ai/v1` | Required | Set `LLM_MODEL` |
| `gemini` | OpenAI-compatible (`openai` SDK) | `https://generativelanguage.googleapis.com/v1beta/openai/` | Required | Set `LLM_MODEL` |
| `ollama` | OpenAI-compatible (`openai` SDK) | `http://127.0.0.1:11434/v1` | Not required | Set `LLM_MODEL` |

`anthropic` uses the Anthropic Messages API through the `anthropic` package. Every other provider is an OpenAI-compatible Chat Completions endpoint through the `openai` package. `LLM_URL` overrides the default URL when set. An empty `LLM_PROVIDER` or `offline` means no model is configured; `providers.resolve()` raises `ProviderConfigError` when a model is needed.

## A custom endpoint

Any other non-empty `LLM_PROVIDER` value is treated as an OpenAI-compatible endpoint. `LLM_URL` is required, `LLM_MODEL` is required with no default, and `LLM_API_KEY` is needed only if the endpoint requires one; otherwise the placeholder key `not-needed` is sent.

```text
LLM_PROVIDER=gateway
LLM_URL=https://llm.example.internal/v1
LLM_API_KEY=your-gateway-key
LLM_MODEL=company-model
```

Missing settings raise `ProviderConfigError` and name the variable to set: `<PREFIX>_PROVIDER`, `<PREFIX>_URL`, `<PREFIX>_API_KEY` or `<PREFIX>_MODEL`. Explicit arguments to `providers.resolve()` take precedence over these environment values, which take precedence over provider defaults.

## The LLM judge

`llm_judge` is the scorer for grading an agent answer against a rubric. It is off by default:

- `JUDGE_ENABLED`, default false, accepts `1`, `true`, `yes` or `on` case-insensitively.
- When it is off, `llm_judge()` returns a disabled scorer (`enabled=False`, reason `"JUDGE_ENABLED is off"`) that is omitted from experiments.
- When it is on, the judge uses `JUDGE_PROVIDER`, `JUDGE_URL`, `JUDGE_API_KEY` and `JUDGE_MODEL`.
- Each empty `JUDGE_*` value falls back to the matching `LLM_*` value only when `JUDGE_PROVIDER` is empty or equals `LLM_PROVIDER`. A different `JUDGE_PROVIDER` does not inherit `LLM_*` values: a different built-in provider uses its own default URL and default model where one exists (set `JUDGE_MODEL` where it has no default) and needs its own `JUDGE_API_KEY`; only a custom judge provider requires its own `JUDGE_URL` and `JUDGE_MODEL`, and its own key if the endpoint requires one.
- If `JUDGE_ENABLED` is on and no judge model is configured, `providers.resolve_judge()` raises `ProviderConfigError` when the eval config is built, before any item runs.

`complete=` or `enabled=` passed to `llm_judge()` overrides the switch. Supplying `complete=` enables the scorer unless `enabled=False` is also given. The judge passes an item when its score is at least `threshold` (default `0.7`).

## What stays live

The resolved endpoint host is added to the live-host list with `add_live_hosts` unless it is already skipped. Model calls are therefore traced but never recorded or replayed. See [Recording and fixtures](../concepts/recording.md) and [Replay](../concepts/replay.md).

The optional provider packages are extras: install `playback[claude]` for `anthropic` or `playback[openai]` for `openai`. In code, `playback.providers` exposes `resolve()`, `complete(...)`, `anthropic_client(...)` and `openai_client(...)`.
