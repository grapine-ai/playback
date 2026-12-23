"""Check theme text, link, and code contrast in both colour schemes."""
from __future__ import annotations

import re
import sys
from pathlib import Path

CSS = Path(__file__).resolve().parents[1] / "docs-site" / "assets" / "css" / "extra.css"
PAIRS = (
    ("text", "--text", "--bg", 4.5),
    ("link", "--replay", "--bg", 4.5),
    ("code", "--text", "--surface", 4.5),
)
_NUMBER = r"(?:\d+(?:\.\d+)?|\.\d+)"


def _rgb(value: str, background: str | None = None) -> tuple[float, float, float]:
    """Parse a CSS hex/rgb(a) colour, compositing alpha over an opaque background."""
    value = value.strip()
    if value.startswith("#"):
        raw = value[1:]
        if len(raw) == 3:
            raw = "".join(char * 2 for char in raw)
        if not re.fullmatch(r"[0-9A-Fa-f]{6}", raw):
            raise ValueError(f"Unsupported CSS hex colour: {value}")
        return tuple(int(raw[index:index + 2], 16) / 255 for index in (0, 2, 4))
    match = re.fullmatch(
        rf"rgba?\(\s*({_NUMBER})\s*,\s*({_NUMBER})\s*,\s*({_NUMBER})"
        rf"(?:\s*,\s*({_NUMBER}))?\s*\)",
        value,
    )
    if not match:
        raise ValueError(f"Unsupported CSS colour: {value}")
    channels = tuple(float(match.group(index)) / 255 for index in range(1, 4))
    if any(channel > 1 for channel in channels):
        raise ValueError(f"CSS colour channel out of range: {value}")
    alpha = 1.0 if match.group(4) is None else float(match.group(4))
    if not 0 <= alpha <= 1:
        raise ValueError(f"CSS colour alpha out of range: {value}")
    if alpha == 1.0:
        return channels
    if background is None:
        raise ValueError(f"Translucent CSS colour requires an opaque background: {value}")
    base = _rgb(background)
    return tuple(alpha * channel + (1 - alpha) * base_channel for channel, base_channel in zip(channels, base))


def _luminance(color: tuple[float, float, float]) -> float:
    channels = [value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4 for value in color]
    return sum(value * weight for value, weight in zip(channels, (0.2126, 0.7152, 0.0722)))


def _ratio(foreground: str, background: str) -> float:
    base = _rgb(background)
    over = _rgb(foreground, background)
    values = sorted((_luminance(over), _luminance(base)), reverse=True)
    return (values[0] + 0.05) / (values[1] + 0.05)


def _resolve(values: dict[str, str], token: str) -> str:
    """Resolve a custom property chain such as var(--accent) -> var(--replay) -> #2DD4D8."""
    seen: set[str] = set()
    name = token
    while True:
        if name in seen:
            raise ValueError(f"Cyclic CSS custom property: {name}")
        seen.add(name)
        if name not in values:
            raise ValueError(f"Missing CSS custom property: {name}")
        value = values[name].strip()
        reference = re.fullmatch(r"var\(\s*(--[\w-]+)\s*\)", value)
        if reference is None:
            return value
        name = reference.group(1)


def _schemes(css: str) -> dict[str, dict[str, str]]:
    result = {}
    for name in ("dark", "light"):
        match = re.search(rf"(?ms)\[data-md-color-scheme=\"playback-{name}\"\]\s*\{{(.*?)\}}", css)
        if not match:
            raise ValueError(f"Missing playback-{name} scheme")
        result[name] = dict(re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", match.group(1)))
    shared_match = re.search(r"(?ms)\[data-md-color-scheme\^=\"playback-\"\]\s*\{(.*?)\}", css)
    if not shared_match:
        raise ValueError("Missing shared Material token mapping")
    shared = dict(re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", shared_match.group(1)))
    for values in result.values():
        values.update(shared)
    return result


def check() -> list[str]:
    schemes = _schemes(CSS.read_text(encoding="utf-8"))
    errors = []
    for name, values in schemes.items():
        for label, foreground, background, threshold in PAIRS:
            ratio = _ratio(_resolve(values, foreground), _resolve(values, background))
            print(f"{name} {label}: {ratio:.2f}:1 (requires {threshold:.1f}:1)")
            if ratio < threshold:
                errors.append(f"{name} {label} contrast {ratio:.2f}:1 is below {threshold:.1f}:1")
    return errors


def main() -> int:
    try:
        failures = check()
    except (OSError, ValueError) as error:
        print(f"check_contrast: {error}", file=sys.stderr)
        return 1
    if failures:
        print("\n".join(failures), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
