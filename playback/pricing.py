"""Estimate model costs from configurable token rates.

Defaults are the providers' published standard rates as read in November 2026 (Anthropic first-party API; OpenAI
"Standard" tier, short-context prices from developers.openai.com/api/docs/pricing). Batch/flex/fast tiers and OpenAI's
higher >272K-token long-context rates are not modelled. Prices change: pass your own table (see `load_prices`) or set
PLAYBACK_PRICING=/path/to/prices.json ({"model-prefix": [in, out]}). The longest matching prefix wins, so dated or
suffixed model names (e.g. "gpt-4o-2024-08-06") price as their family. Unknown models cost 0 and the trace is flagged
`unknownPricing`.
"""
from __future__ import annotations

import json
import os

DEFAULT_PRICES: dict[str, list[float]] = {
    "claude-fable-5-2": [8.0, 40.0],
    "claude-opus-5-5": [4.0, 20.0],
    "claude-opus-5": [5.0, 25.0],
    "claude-sonnet-5-5": [2.0, 10.0],
    "claude-sonnet-5": [2.0, 10.0],
    "claude-haiku-5-5": [0.10, 0.50],
    # OpenAI (Standard tier, <=272K input tokens)
    "gpt-6.2-astra": [8.0, 40.0],
    "gpt-6.2-sol": [2.0, 10.0],
    "gpt-6.1-sol": [2.0, 10.0],
    "gpt-6.1-terra": [1.0, 5.0],
    "gpt-6-astra": [10.0, 50.0],
    "gpt-6-sol": [2.0, 10.0],
    "gpt-6-luna": [0.10, 0.50],
    "gpt-5.6-sol": [4.0, 20.0],   # the pricing page mentions a promotion until 2026-11-30; verify before relying on it
    "gpt-5.6-terra": [2.0, 12.0],
    "gpt-5.6-luna": [0.20, 1.20],
    "gpt-5.5-pro": [30.0, 180.0],
    "gpt-5.5": [5.0, 30.0],
    "gpt-5.4-pro": [30.0, 180.0],
    "gpt-5.4-mini": [0.75, 4.50],
    "gpt-5.4-nano": [0.20, 1.25],
    "gpt-5.4": [2.50, 15.0],
    "gpt-5.2-pro": [21.0, 168.0],
    "gpt-5.2": [1.75, 14.0],
    "gpt-5.1": [1.25, 10.0],
    "gpt-5-pro": [15.0, 120.0],
    "gpt-5-mini": [0.25, 2.0],
    "gpt-5-nano": [0.05, 0.40],
    "gpt-5": [1.25, 10.0],
    "gpt-4.1-mini": [0.40, 1.60],
    "gpt-4.1": [2.0, 8.0],
    "gpt-4o-mini": [0.15, 0.60],
    "gpt-4o": [2.50, 10.0],
    "o3-pro": [20.0, 80.0],
    "o3": [2.0, 8.0],
    # An offline stand-in model used by the examples. It costs nothing; it is listed so its traces are not
    # flagged as "unknown pricing".
    "offline-rules": [0.0, 0.0],
}

def load_prices(path: str | None = None, overrides: dict[str, list[float]] | None = None) -> dict[str, list[float]]:
    """Build a fresh table so callers can safely customize model rates.

    Args:
        path: Optional JSON file containing model-prefix rates.
        overrides: Rates that take precedence over file and built-in values.

    Returns:
        A new mapping of model prefixes to input and output prices.
    """
    table = {k: list(v) for k, v in DEFAULT_PRICES.items()}
    path = path or os.environ.get("PLAYBACK_PRICING")
    if path:
        try:
            with open(path, encoding="utf-8") as f:
                table.update({str(k): [float(x) for x in v] for k, v in json.load(f).items()})
        except (OSError, ValueError, TypeError, AttributeError):
            pass
    if overrides:
        table.update({str(k): [float(x) for x in v] for k, v in overrides.items()})
    return table


_default: dict[str, list[float]] | None = None


def _default_table() -> dict[str, list[float]]:
    global _default
    if _default is None:
        _default = load_prices()
    return _default


def price_for(model: str | None, table: dict[str, list[float]] | None = None) -> list[float] | None:
    """Find the most specific configured rate for a model name.

    Args:
        model: Provider model identifier to price.
        table: Optional rates table; defaults are loaded when omitted.

    Returns:
        Input and output USD rates per million tokens, or None if unknown.
    """
    if not model:
        return None
    table = _default_table() if table is None else table
    best = None
    for prefix in table:
        if model.startswith(prefix) and (best is None or len(prefix) > len(best)):
            best = prefix
    return table[best] if best else None


def cost_usd(model: str | None, input_tokens: float = 0, output_tokens: float = 0,
             table: dict[str, list[float]] | None = None) -> tuple[float, bool]:
    """Estimate request cost while preserving whether the rate was known.

    Args:
        model: Provider model identifier to price.
        input_tokens: Number of input tokens used.
        output_tokens: Number of output tokens produced.
        table: Optional rates table used for lookup.

    Returns:
        Estimated USD cost and a flag indicating a known model rate.
    """
    p = price_for(model, table)
    if not p:
        return 0.0, False
    return (input_tokens * p[0] + output_tokens * p[1]) / 1e6, True
