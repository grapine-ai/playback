"""Load settings from a `.env` file (standard library only; no python-dotenv needed).

    KEY=value                 plain value
    export KEY=value          `export ` prefix is accepted (so the file can also be `source`d in bash)
    KEY="value with # hash"   quoted values keep everything inside the quotes; \\n and \\" work in double quotes
    KEY=value  # comment      an unquoted value ends at " #"
    # full-line comments and blank lines are ignored

Rules:
  * Variables that are already set in the real environment WIN (so CI secrets and one-off overrides work); pass
    override=True to let the file win instead.
  * Keys with an EMPTY value are skipped, so an unfilled template line (`LLM_API_KEY=`) means "not set".
  * No variable expansion (`${OTHER}` stays literal).

Which file: the `path` argument, else $PLAYBACK_ENV_FILE, else `.env` in the current directory.
"""
from __future__ import annotations

import os
import re

_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")
_loaded: dict[str, str] = {}   # what the last load set, for diagnostics


def parse_env(text: str) -> dict[str, str]:
    """Parse supported dotenv assignments into a mapping.

    Args:
        text: Contents of a dotenv file.

    Returns:
        Parsed keys and values, including empty values.
    """
    out: dict[str, str] = {}
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        m = _LINE.match(raw)
        if not m:
            continue
        key, value = m.group(1), m.group(2).strip()
        if value[:1] in ("'", '"'):
            q = value[0]
            end = value.find(q, 1)
            while q == '"' and end > 0 and value[end - 1] == "\\":
                end = value.find(q, end + 1)
            value = value[1:end] if end > 0 else value[1:]
            if q == '"':
                value = value.replace("\\n", "\n").replace('\\"', '"')
        else:
            value = re.split(r"(?:^|\s+)#", value, maxsplit=1)[0].strip()   # `KEY=   # comment` means empty
        out[key] = value
    return out


def find_env_file(path: str | None = None) -> str | None:
    """Find the dotenv file selected for this process.

    Args:
        path: Optional explicit path that takes precedence over defaults.

    Returns:
        The existing dotenv path, or None when no file is available.
    """
    candidate = path or os.environ.get("PLAYBACK_ENV_FILE") or os.path.join(os.getcwd(), ".env")
    return candidate if os.path.isfile(candidate) else None


def load_env(path: str | None = None, *, override: bool = False) -> str | None:
    """Load dotenv settings without replacing environment configuration by default.

    Args:
        path: Optional dotenv path; defaults follow the SDK environment rules.
        override: Let file values replace existing environment values when true.

    Returns:
        The loaded file path, or None if no file was found.
    Example:
        ```python
        from playback import load_env
        loaded_from = load_env(".env", override=False)
        print(loaded_from or "No dotenv file found")
        ```
    """
    found = find_env_file(path)
    if not found:
        return None
    with open(found, encoding="utf-8-sig") as f:
        values = parse_env(f.read())
    for key, value in values.items():
        if value == "":
            continue
        if override or not os.environ.get(key):
            os.environ[key] = value
            _loaded[key] = found
    return found


def loaded_keys() -> dict[str, str]:
    """List which environment keys came from dotenv without exposing values.

    Returns:
        A mapping from each loaded key to its source file.
    """
    return dict(_loaded)
