"""MkDocs hook: expand ``{year}`` in the copyright line to the current year at build time."""

from __future__ import annotations

from datetime import date


def on_config(config, **kwargs):
    """Replace ``{year}`` in ``config.copyright`` with the current calendar year.

    Args:
        config: The MkDocs configuration being built.

    Returns:
        The same configuration, with the copyright year expanded.
    """
    config["copyright"] = (config.get("copyright") or "").replace("{year}", str(date.today().year))
    return config
