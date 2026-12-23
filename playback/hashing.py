"""Deterministic hashing helpers shared by the SDK, the server and the eval runner."""
from __future__ import annotations

import hashlib
import json
from typing import Any


def sha256(text: str) -> str:
    """Hash text so identical SDK records receive stable identifiers.

    Args:
        text: UTF-8 text to hash.

    Returns:
        The lowercase SHA-256 digest in hexadecimal form.
    """
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical(value: Any) -> str:
    """Serialize values consistently before computing their hashes.

    Args:
        value: JSON-compatible value to serialize.

    Returns:
        Compact JSON with recursively sorted keys.
    """
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def hash_json(value: Any) -> str:
    """Hash a canonical JSON representation for stable content matching.

    Args:
        value: Value to encode and hash.

    Returns:
        SHA-256 digest of the canonical JSON text.
    """
    return sha256(canonical(value))
