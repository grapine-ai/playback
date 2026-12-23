"""Optional docs-drafting client for an owner-configured chat gateway."""
from __future__ import annotations

import argparse
import http.client
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path, PurePosixPath

ENV_URL = "DOCS_LLM_URL"
ENV_MODEL = "DOCS_LLM_MODEL"
ENV_API_KEY = "DOCS_LLM_API_KEY"
CHAT_SUFFIX = "/chat/completions"
REQUEST_TIMEOUT = 60


class AgentError(Exception):
    """Gateway, transport or response-shape failure."""


def _origin(url: str) -> tuple[str, str, int | None]:
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    port = parts.port
    if port is None:
        if scheme == "https":
            port = 443
        elif scheme == "http":
            port = 80
    return (scheme, (parts.hostname or "").lower(), port)


class _SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow redirects only when scheme, host and port all stay the same."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            same_origin = _origin(req.full_url) == _origin(newurl)
        except ValueError:
            same_origin = False
        if not same_origin:
            raise AgentError("gateway redirect blocked")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _read_settings() -> tuple[str, str, str] | None:
    values = (
        os.environ.get(ENV_URL, "").strip(),
        os.environ.get(ENV_MODEL, "").strip(),
        os.environ.get(ENV_API_KEY, "").strip(),
    )
    if not all(values):
        return None
    return values


def _endpoint(base: str) -> str:
    stripped = base.rstrip("/")
    if stripped.endswith(CHAT_SUFFIX):
        return stripped
    return stripped + CHAT_SUFFIX


def _clean_json_content(content: str) -> str:
    text = content.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


def _chat(settings: tuple[str, str, str], messages: list[dict[str, str]]) -> object:
    url_value, model, key = settings
    payload = json.dumps({"model": model, "messages": messages, "temperature": 0}).encode("utf-8")
    try:
        request = urllib.request.Request(
            _endpoint(url_value),
            data=payload,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
            method="POST",
        )
        opener = urllib.request.build_opener(_SameOriginRedirectHandler())
        with opener.open(request, timeout=REQUEST_TIMEOUT) as response:
            raw = response.read()
    except AgentError:
        raise
    except urllib.error.HTTPError as error:
        raise AgentError(f"gateway returned HTTP {error.code}") from None
    except (
        urllib.error.URLError,
        http.client.InvalidURL,
        ValueError,
        TimeoutError,
        OSError,
    ):
        raise AgentError("gateway request failed") from None
    try:
        body = json.loads(raw.decode("utf-8"))
        content = body["choices"][0]["message"]["content"]
    except (UnicodeDecodeError, json.JSONDecodeError, KeyError, IndexError, TypeError):
        raise AgentError("gateway returned an invalid response") from None
    if not isinstance(content, str):
        raise AgentError("gateway returned an invalid response")
    try:
        return json.loads(_clean_json_content(content))
    except json.JSONDecodeError:
        raise AgentError("gateway returned invalid JSON content") from None


def _allowed_path(root: Path, path_value: object) -> tuple[str | None, str | None, str]:
    if not isinstance(path_value, str) or not path_value.strip():
        return None, None, "missing path"
    raw = path_value
    if "\\" in raw or raw.startswith("/") or (len(raw) > 1 and raw[1] == ":"):
        return None, None, "path is not relative POSIX"
    pure = PurePosixPath(raw)
    if ".." in pure.parts:
        return None, None, "path escapes root"
    try:
        root_resolved = root.resolve()
        resolved = (root_resolved / pure).resolve()
        rel = resolved.relative_to(root_resolved).as_posix()
    except (ValueError, OSError):
        return None, None, "path escapes root"
    if rel == "mkdocs.yml" or rel == "CHANGELOG.md":
        return raw, rel, ""
    if rel.startswith("docs-site/") or rel.endswith(".py"):
        return raw, rel, ""
    return raw, None, "path is not an allowed docs or Python path"


def _docs_pages(root: Path) -> list[str]:
    docs_dir = root / "docs-site"
    if not docs_dir.is_dir():
        return []
    return sorted(
        path.relative_to(root).as_posix() for path in docs_dir.rglob("*.md") if path.is_file()
    )


def _triage(
    settings: tuple[str, str, str], surface_diff: str, pages: list[str], root: Path
) -> list[str]:
    user = (
        "Surface diff:\n\n" + surface_diff + "\n\nPages:\n\n"
        + "\n".join(f"- {page}" for page in pages)
        + "\n\nReturn JSON {\"targets\": [paths or docstring targets that need an edit]}."
    )
    messages = [
        {"role": "system", "content": "You triage documentation changes. Reply with JSON only."},
        {"role": "user", "content": user},
    ]
    reply = _chat(settings, messages)
    targets: object = reply.get("targets", []) if isinstance(reply, dict) else reply
    if not isinstance(targets, list):
        raise AgentError("triage response has an invalid shape")
    selected: list[str] = []
    for target in targets:
        value = target if isinstance(target, str) else target.get("path") if isinstance(target, dict) else None
        if not isinstance(value, str):
            continue
        _, rel, reason = _allowed_path(root, value)
        if rel is None or reason:
            continue
        path = root.resolve() / rel
        if path.is_file() and rel not in selected:
            selected.append(rel)
    return selected


def _build_edit_message(targets: list[str], root: Path) -> str:
    parts = []
    for rel in targets:
        text = (root / rel).read_text(encoding="utf-8", errors="replace")
        parts.append(f"File: {rel}\n\n{text}")
    return (
        "Update the documentation below. Return JSON {\"edits\": [{\"path\", \"old\", \"new\"}]} "
        "with exact-match replacements; old must occur exactly once.\n\n" + "\n\n".join(parts)
    )


def _extract_edits(reply: object) -> list[object]:
    edits = reply.get("edits") if isinstance(reply, dict) else reply
    if not isinstance(edits, list):
        raise AgentError("edit response has an invalid shape")
    return edits


def _validate_edits(
    raw_edits: list[object], root: Path, accumulated: dict[str, str]
) -> list[dict[str, str]]:
    accepted: list[dict[str, str]] = []
    for edit in raw_edits:
        if not isinstance(edit, dict):
            print("dropped: <invalid>: edit is not an object")
            continue
        raw_path = edit.get("path")
        label = raw_path if isinstance(raw_path, str) and raw_path else "<missing>"
        _, rel, reason = _allowed_path(root, raw_path)
        if rel is None or reason:
            print(f"dropped: {label}: {reason or 'not allowed'}")
            continue
        old = edit.get("old")
        new = edit.get("new")
        if not isinstance(old, str) or not isinstance(new, str):
            print(f"dropped: {label}: old and new must be strings")
            continue
        if not old:
            print(f"dropped: {label}: old is empty")
            continue
        if old == new:
            print(f"dropped: {label}: old and new are identical")
            continue
        resolved = root.resolve() / rel
        if not resolved.is_file():
            print(f"dropped: {label}: file not found")
            continue
        if rel not in accumulated:
            try:
                accumulated[rel] = resolved.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                print(f"dropped: {label}: file cannot be read")
                continue
        current = accumulated[rel]
        occurrences = current.count(old)
        if occurrences == 0:
            print(f"dropped: {label}: old not found")
            continue
        if occurrences > 1:
            print(f"dropped: {label}: old occurs {occurrences} times")
            continue
        accumulated[rel] = current.replace(old, new, 1)
        accepted.append({"path": rel, "old": old, "new": new})
    return accepted


def _finish(path: Path, edits: list[dict[str, str]], exit_code: int) -> int:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((json.dumps(edits, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    except OSError as error:
        print(f"docs agent error: cannot write output: {error.__class__.__name__}", file=sys.stderr)
        return 1 if exit_code == 0 else exit_code
    return exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Draft documentation edits via a chat gateway.")
    parser.add_argument("--surface-diff", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[1]))
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    diff_path = Path(args.surface_diff)
    out_path = Path(args.out)
    try:
        surface_diff = diff_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        print(f"docs_agent: cannot read surface diff: {error}", file=sys.stderr)
        return 2
    settings = _read_settings()
    if settings is None:
        missing = [key for key in (ENV_URL, ENV_MODEL, ENV_API_KEY) if not os.environ.get(key, "").strip()]
        print("docs agent skipped: set " + ", ".join(missing))
        return _finish(out_path, [], 0)
    try:
        pages = _docs_pages(root)
        targets = _triage(settings, surface_diff, pages, root)
        if not targets:
            return _finish(out_path, [], 0)
        messages = [
            {"role": "system", "content": "You edit documentation. Reply with JSON only."},
            {"role": "user", "content": _build_edit_message(targets, root)},
        ]
        raw_edits = _extract_edits(_chat(settings, messages))
        accepted = _validate_edits(raw_edits, root, {})
    except AgentError as error:
        print(f"docs agent error: {error}", file=sys.stderr)
        return _finish(out_path, [], 1)
    except OSError as error:
        print(f"docs agent error: {error.__class__.__name__}", file=sys.stderr)
        return _finish(out_path, [], 1)
    return _finish(out_path, accepted, 0)


if __name__ == "__main__":
    raise SystemExit(main())
