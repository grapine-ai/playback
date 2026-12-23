"""Resolve model provider settings and create optional provider SDK clients.

    LLM_PROVIDER   anthropic | openai | openrouter | groq | together | mistral | deepseek | xai | gemini | ollama
                   | offline | any other name (= an OpenAI-compatible endpoint at LLM_URL)
    LLM_URL        the API URL (optional for the built-in providers below, required for any other name)
    LLM_API_KEY    the key (not needed for ollama or keyless endpoints)
    LLM_MODEL      the model id (optional where a default is listed)

The LLM judge has the same four settings with the JUDGE_ prefix, plus an on/off switch:

    JUDGE_ENABLED  true | false (default false): whether llm_judge scorers run at all
    JUDGE_PROVIDER, JUDGE_URL, JUDGE_API_KEY, JUDGE_MODEL
                   empty = use the LLM_* value (when JUDGE_PROVIDER is empty or the same as LLM_PROVIDER)

"anthropic" uses the Anthropic Messages API (official `anthropic` SDK). Every other provider is an OpenAI-compatible
Chat Completions endpoint (official `openai` SDK): OpenAI, Azure OpenAI's v1 endpoint, OpenRouter, Groq, Together,
Mistral, DeepSeek, xAI, Gemini's OpenAI-compatible endpoint, vLLM, Ollama, LiteLLM and most company gateways.

The endpoint of whatever is resolved is registered as a LIVE host, so model calls are never recorded or replayed, even
for self-hosted or gateway URLs.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import urlsplit

from .fixtures import add_live_hosts, is_skipped


class ProviderConfigError(RuntimeError):
    """The model settings are incomplete. The message names the variable to set.


    """


@dataclass(frozen=True)
class ProviderSpec:
    """Describe a provider protocol, default endpoint, key requirement, and default model."""
    api: str                         # "anthropic" or "openai" (OpenAI-compatible Chat Completions)
    url: str | None                  # default URL; None = the SDK's own default
    key_required: bool = True
    model: str | None = None         # default model; None = the MODEL setting is required


# Built-in providers: the default URL (override with LLM_URL) and a default model where the provider names a
# recommended starting point (Nov 2026). Any other LLM_PROVIDER value is an OpenAI-compatible endpoint at LLM_URL.
BUILTIN: dict[str, ProviderSpec] = {
    "anthropic":  ProviderSpec("anthropic", None, True, "claude-opus-5-5"),
    "openai":     ProviderSpec("openai", "https://api.openai.com/v1", True, "gpt-6.2-astra"),
    "openrouter": ProviderSpec("openai", "https://openrouter.ai/api/v1"),
    "groq":       ProviderSpec("openai", "https://api.groq.com/openai/v1"),
    "together":   ProviderSpec("openai", "https://api.together.xyz/v1"),
    "mistral":    ProviderSpec("openai", "https://api.mistral.ai/v1"),
    "deepseek":   ProviderSpec("openai", "https://api.deepseek.com/v1"),
    "xai":        ProviderSpec("openai", "https://api.x.ai/v1"),
    "gemini":     ProviderSpec("openai", "https://generativelanguage.googleapis.com/v1beta/openai/"),
    "ollama":     ProviderSpec("openai", "http://127.0.0.1:11434/v1", key_required=False),
}
OFFLINE = "offline"


@dataclass(frozen=True)
class ProviderConfig:
    """Hold the resolved provider settings used for one model request."""
    name: str
    api: str              # "anthropic" | "openai"
    base_url: str | None
    api_key: str | None
    model: str

    def describe(self) -> str:
        """Return a safe display label without exposing the API key.

        Returns:
            Provider name, model ID, and endpoint label.

        """
        return f"{self.name} / {self.model}  ({self.base_url or 'default endpoint'})"


def _get(var: str) -> str | None:
    v = os.environ.get(var)
    return v.strip() if v and v.strip() else None


def selected_provider(prefix: str = "LLM") -> str:
    """The value of <prefix>_PROVIDER (lower-case), or "offline" when it is not set.

    Args:
        prefix: Environment-variable prefix, normally ``LLM`` or ``JUDGE``.
    Returns:
        Lowercase provider name, defaulting to ``offline`` when unset.

    Args:
    """
    return (_get(f"{prefix}_PROVIDER") or OFFLINE).lower()


def resolve(provider: str | None = None, *, url: str | None = None, api_key: str | None = None,
            model: str | None = None, prefix: str = "LLM") -> ProviderConfig:
    """Resolve explicit options and prefixed environment settings into provider configuration.
    Explicit values take precedence over environment values, which take precedence over provider defaults.

    Args:
        provider: Provider key, or None to read ``<prefix>_PROVIDER``.
        url: API endpoint override, or None to use the environment/default endpoint.
        api_key: Credential override, or None to read ``<prefix>_API_KEY``.
        model: Model ID override, or None to read the environment/default model.
        prefix: Environment-variable prefix, normally ``LLM`` or ``JUDGE``.
    Returns:
        Complete provider configuration. The endpoint is marked as live for fixture capture.
    Raises:
        ProviderConfigError: Raised when the operation cannot proceed.

    Args:
    Raises:
        ProviderConfigError: Raised when the operation cannot proceed.

    """
    name = (provider or selected_provider(prefix)).strip().lower()
    if name == OFFLINE:
        raise ProviderConfigError(f'{prefix}_PROVIDER is "offline" (or not set): set {prefix}_PROVIDER in .env '
                                  f"(e.g. anthropic, openai, openrouter, ollama) to use a model")
    spec = BUILTIN.get(name, ProviderSpec("openai", None))
    base_url = url or _get(f"{prefix}_URL") or spec.url
    if spec.api == "openai" and not base_url:
        raise ProviderConfigError(f'{prefix}_PROVIDER={name} is not a built-in provider: set {prefix}_URL to its '
                                  f"OpenAI-compatible API URL (plus {prefix}_API_KEY and {prefix}_MODEL) in .env")
    key = api_key or _get(f"{prefix}_API_KEY")
    if not key:
        if spec.key_required and name in BUILTIN:
            raise ProviderConfigError(f"{prefix}_API_KEY is not set: add your {name} key to .env")
        key = "not-needed"   # local servers usually take no key, but the SDKs insist on one
    chosen = model or _get(f"{prefix}_MODEL") or spec.model
    if not chosen:
        raise ProviderConfigError(f"{prefix}_MODEL is not set: add the {name} model id to .env")
    if base_url:
        u = urlsplit(base_url)
        if u.hostname and not is_skipped(u.hostname, u.netloc):
            add_live_hosts(u.netloc)       # self-hosted / gateway endpoints stay live in replay
    return ProviderConfig(name=name, api=spec.api, base_url=base_url, api_key=key, model=chosen)


# ------------------------------------------------------------------------------------------------ judge

def judge_enabled() -> bool:
    """Return whether ``JUDGE_ENABLED`` opts in to model-based judge scorers.

    Returns:
        True for ``1``, ``true``, ``yes``, or ``on`` (case-insensitive).

    """
    return (os.environ.get("JUDGE_ENABLED") or "").strip().lower() in ("1", "true", "yes", "on")


def resolve_judge() -> ProviderConfig:
    """Resolve judge settings, inheriting agent settings when provider names match.
    A judge key is not inherited from a different provider, avoiding credentials sent to the wrong service.

    Returns:
        Resolved judge provider and model settings.
    Raises:
        ProviderConfigError: Raised when the operation cannot proceed.

    Raises:
        ProviderConfigError: Raised when the operation cannot proceed.

    """
    judge_provider = (_get("JUDGE_PROVIDER") or "").lower()
    agent_provider = (_get("LLM_PROVIDER") or "").lower()
    inherit = not judge_provider or judge_provider == agent_provider
    provider = judge_provider or agent_provider
    if not provider or provider == OFFLINE:
        raise ProviderConfigError("JUDGE_ENABLED is on but no judge model is configured: set JUDGE_PROVIDER (with "
                                  "JUDGE_API_KEY / JUDGE_MODEL as needed), or LLM_PROVIDER, in .env")

    def pick(field: str) -> str | None:
        return _get(f"JUDGE_{field}") or (_get(f"LLM_{field}") if inherit else None)
    return resolve(provider, url=pick("URL"), api_key=pick("API_KEY"), model=pick("MODEL"), prefix="JUDGE")


# ------------------------------------------------------------------------------------------------ clients

def anthropic_client(cfg: ProviderConfig):
    """Create an Anthropic SDK client using the resolved key and optional custom endpoint.

    Args:
        cfg: Resolved Anthropic provider settings, including endpoint and credential.
    Returns:
        An initialized ``anthropic.Anthropic`` client.

    """
    import anthropic  # optional dependency
    kwargs = {"api_key": cfg.api_key}
    if cfg.base_url:
        kwargs["base_url"] = cfg.base_url
    return anthropic.Anthropic(**kwargs)


def openai_client(cfg: ProviderConfig):
    """Create an OpenAI-compatible SDK client for the resolved endpoint and key.

    Args:
        cfg: Resolved OpenAI-compatible provider settings, including endpoint and credential.
    Returns:
        An initialized ``openai.OpenAI`` client.

    """
    import openai  # optional dependency
    return openai.OpenAI(api_key=cfg.api_key, base_url=cfg.base_url)


def complete(cfg: ProviderConfig, system: str | None, user: str, *, json_schema: dict | None = None,
             schema_name: str = "result", client=None) -> tuple[str, int, int, str]:
    """Send one prompt through the configured Anthropic or OpenAI-compatible SDK.
    A supplied schema requests strict structured output; provider refusal raises RuntimeError.

    Args:
        cfg: Provider endpoint, model, protocol, and credential resolved by ``resolve``.
        system: Optional instruction added as the system message.
        user: Prompt text submitted to the model.
        json_schema: Optional JSON schema requested as strict structured output.
        schema_name: Identifier sent with ``json_schema`` in the response format.
        client: Optional prebuilt provider client; a client is created when omitted.
    Returns:
        Tuple of response text, input token count, output token count, and actual model ID.
    Raises:
        RuntimeError: Provider SDK reports a model refusal.
        RuntimeError: Raised when the operation cannot proceed.

    """
    if cfg.api == "anthropic":
        c = client or anthropic_client(cfg)
        kwargs: dict = {"output_config": {"effort": "low"}}
        if json_schema:
            kwargs["output_config"]["format"] = {"type": "json_schema", "schema": json_schema}
        if system:
            kwargs["system"] = system
        resp = c.messages.create(model=cfg.model, max_tokens=2048, messages=[{"role": "user", "content": user}], **kwargs)
        if resp.stop_reason == "refusal":
            raise RuntimeError("the model declined this request")
        text = next((b.text for b in resp.content if b.type == "text"), "")
        return text, resp.usage.input_tokens, resp.usage.output_tokens, resp.model
    c = client or openai_client(cfg)
    messages = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": user}]
    kwargs = {}
    if json_schema:
        kwargs["response_format"] = {"type": "json_schema", "json_schema": {"name": schema_name, "strict": True, "schema": json_schema}}
    resp = c.chat.completions.create(model=cfg.model, messages=messages, **kwargs)
    msg = resp.choices[0].message
    if getattr(msg, "refusal", None):
        raise RuntimeError(f"the model declined this request: {msg.refusal}")
    u = resp.usage
    return (msg.content or "", getattr(u, "prompt_tokens", 0) or 0, getattr(u, "completion_tokens", 0) or 0,
            resp.model or cfg.model)
