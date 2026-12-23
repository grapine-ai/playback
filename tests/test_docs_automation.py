"""Acceptance tests for documentation automation, checks, sync and publishing (spec 25)."""
from __future__ import annotations

import argparse
import ast
import contextlib
import hashlib
import http.server
import importlib
import inspect
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
import zipfile
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
DOCS_CONFIG = ROOT / "docs-site" / "docs_config.json"

SETTING_KEYS = ("DOCS_LLM_URL", "DOCS_LLM_MODEL", "DOCS_LLM_API_KEY")

ALLOWED_ACTIONS = {
    "actions/checkout@11d5960a326750d5838078e36cf38b85af677262",
    "actions/setup-python@a26af69be951a213d495a4c3e4e4022e16d87065",
    "actions/create-github-app-token@d72941d797fd3113feb6b93fd0dec494b13a2547",
    "peter-evans/create-pull-request@22a9089034f40e5a961c8808d113e2c98fb63676",
    "lycheeverse/lychee-action@e7477775783ea5526144ba13e8db5eec57747ce8",
}

GATEWAY_HOSTS = (
    "api.openai.com",
    "openai.com",
    "api.anthropic.com",
    "anthropic.com",
    "claude.ai",
    "generativelanguage.googleapis.com",
    "googleapis.com",
    "openrouter.ai",
    "api.groq.com",
    "api.together.xyz",
    "api.mistral.ai",
    "api.deepseek.com",
    "api.x.ai",
    "api.cohere.com",
    "api.cohere.ai",
    "api.fireworks.ai",
    "api.perplexity.ai",
)

KEY_SHAPED_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bpb_[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bgh[pors]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)

SETTING_ASSIGN_RE = re.compile(
    r"""(?<![A-Za-z0-9_`])(?:["'](?P<quoted>DOCS_LLM_(?:URL|MODEL|API_KEY))["']|(?P<bare>DOCS_LLM_(?:URL|MODEL|API_KEY)))(?![A-Za-z0-9_`])\s*[:=](?!=)"""
)

SKIP_SCAN_DIRS = {
    ".git",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".venv",
    "venv",
    "__pycache__",
    "build",
    "dist",
    "site",
}
BINARY_SUFFIXES = {
    ".pyc",
    ".pyo",
    ".whl",
    ".gz",
    ".zip",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".ico",
    ".woff",
    ".woff2",
    ".ttf",
    ".eot",
    ".pdf",
    ".so",
    ".dll",
    ".exe",
}


def _script(name: str) -> Path:
    path = SCRIPTS / name
    if not path.is_file():
        raise AssertionError(f"scripts/{name} is not implemented yet (spec 25)")
    return path


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if "__pycache__" in path.parts or path.suffix == ".pyc":
            continue
        files[path.relative_to(root).as_posix()] = path.read_bytes()
    return files


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env: dict[str, str] = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if upper.startswith(("PLAYBACK_", "LLM_", "JUDGE_", "DOCS_LLM_", "DOCS_BOT_", "GITHUB_")):
            continue
        if upper in {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "PYTHONPATH"}:
            continue
        env[key] = value
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["no_proxy"] = "127.0.0.1,localhost"
    env["PLAYBACK_ENV_FILE"] = str(
        Path(tempfile.gettempdir()) / f"playback-missing-{uuid.uuid4().hex}.env"
    )
    if extra:
        env.update(extra)
    return env


def _run_script(
    script_name: str,
    *args: object,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: int = 120,
) -> subprocess.CompletedProcess:
    script = _script(script_name)
    return subprocess.run(
        [sys.executable, str(script), *[str(arg) for arg in args]],
        cwd=str(cwd or ROOT),
        env=env if env is not None else _clean_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _git_executable() -> str:
    found = shutil.which("git")
    if found:
        return found
    for candidate in (
        r"C:\Program Files\Git\bin\git.exe",
        r"C:\Program Files\Git\cmd\git.exe",
    ):
        if Path(candidate).is_file():
            return candidate
    raise AssertionError("git executable not found")


def _git(args: list[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess:
    env = _clean_env()
    env["GIT_TERMINAL_PROMPT"] = "0"
    result = subprocess.run(
        [_git_executable(), *args],
        cwd=str(cwd),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    if check and result.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed ({result.returncode}):\n{result.stdout}\n{result.stderr}"
        )
    return result


def _init_git_repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _git(["init"], root)
    _git(["config", "user.name", "Test User"], root)
    _git(["config", "user.email", "test@example.invalid"], root)
    _git(["config", "commit.gpgsign", "false"], root)
    _git(["config", "core.autocrlf", "false"], root)


def _git_commit(root: Path, message: str) -> str:
    _git(["add", "-A"], root)
    _git(
        [
            "-c",
            "user.name=Test User",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-m",
            message,
        ],
        root,
    )
    return _git(["rev-parse", "HEAD"], root).stdout.strip()


def _reset_repo(root: Path) -> None:
    _git(["reset", "--hard", "HEAD"], root)
    _git(["clean", "-fd"], root)


def _load_real_config() -> dict:
    return json.loads(DOCS_CONFIG.read_text(encoding="utf-8"))


def _resolved_package_src(package: dict, base: Path = ROOT) -> Path:
    src = Path(str(package["src"]))
    return src if src.is_absolute() else (base / src).resolve()


def _package_roots(config: dict, base: Path = ROOT) -> list[Path]:
    roots = []
    for package in config["packages"]:
        roots.append(_resolved_package_src(package, base).parent)
    return list(dict.fromkeys(roots))


def _connector_root() -> Path:
    for package in _load_real_config()["packages"]:
        if package.get("name") == "playback_connector":
            return _resolved_package_src(package).parent
    raise AssertionError("docs_config.json must list the playback_connector package")


@contextlib.contextmanager
def _with_package_paths(config: dict):
    original_path = list(sys.path)
    original_dont_write = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        for root in reversed(_package_roots(config)):
            text = str(root)
            if text not in sys.path:
                sys.path.insert(0, text)
        yield
    finally:
        sys.path[:] = original_path
        sys.dont_write_bytecode = original_dont_write


def _write_abs_config(docs_site: Path) -> None:
    config = _load_real_config()
    for package in config["packages"]:
        package["src"] = str(_resolved_package_src(package))
    _write_text(docs_site / "docs_config.json", json.dumps(config, indent=2) + "\n")


def _walk_cli_flags(entries: list[tuple[str, argparse.ArgumentParser]]) -> dict[str, frozenset[str]]:
    result: dict[str, frozenset[str]] = {}

    def walk(path: str, parser: argparse.ArgumentParser, inherited: frozenset[str]) -> None:
        own = frozenset(option for action in parser._actions for option in action.option_strings)
        flags = inherited | own
        result[path] = flags
        for action in parser._actions:
            if not isinstance(action, argparse._SubParsersAction):
                continue
            registered = {
                choice.dest: choice.help for choice in getattr(action, "_choices_actions", [])
            }
            for name, sub_parser in action.choices.items():
                if registered.get(name) is argparse.SUPPRESS:
                    continue
                walk(f"{path} {name}", sub_parser, flags)

    for command, parser in entries:
        walk(command, parser, frozenset())
    return result


def _expected_surface(
    config: dict,
) -> tuple[dict[str, dict[str, tuple[str, str | None]]], dict[str, frozenset[str]]]:
    with _with_package_paths(config):
        exports: dict[str, dict[str, tuple[str, str | None]]] = {}
        for package in config["packages"]:
            name = package["name"]
            module = importlib.import_module(name)
            names = list(module.__all__)
            entries: dict[str, tuple[str, str | None]] = {}
            for export in names:
                obj = getattr(module, export)
                if inspect.isclass(obj) or callable(obj):
                    kind = "class" if inspect.isclass(obj) else "function"
                    try:
                        signature: str | None = str(inspect.signature(obj))
                    except (TypeError, ValueError):
                        signature = None
                else:
                    kind = "other"
                    signature = ""
                entries[export] = (kind, signature)
            exports[name] = entries

        cli_entries: list[tuple[str, argparse.ArgumentParser]] = []
        for entry in config["cli"]:
            module_name, sep, attr_name = str(entry["factory"]).partition(":")
            if not sep or not module_name or not attr_name:
                raise AssertionError(f"invalid factory in docs_config.json: {entry['factory']!r}")
            module = importlib.import_module(module_name)
            factory = getattr(module, attr_name, None)
            if not callable(factory):
                raise AssertionError(f"factory {entry['factory']!r} is not callable yet")
            parser = factory()
            if not isinstance(parser, argparse.ArgumentParser):
                raise AssertionError(f"factory {entry['factory']!r} did not return ArgumentParser")
            cli_entries.append((str(entry["command"]), parser))
        flags = _walk_cli_flags(cli_entries)
    return exports, flags


def _is_sequence_content(content: str) -> bool:
    return content == "-" or content.startswith("- ")


def _strip_yaml_comment(line: str) -> str:
    in_single = in_double = False
    escaped = False
    for index, char in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_double:
            if char == "\\":
                escaped = True
            elif char == '"':
                in_double = False
            continue
        if in_single:
            if char == "'":
                in_single = False
            continue
        if char == '"':
            in_double = True
        elif char == "'":
            in_single = True
        elif char == "#" and (index == 0 or line[index - 1].isspace()):
            return line[:index]
    return line


def _find_mapping_colon(text: str) -> int:
    in_single = in_double = False
    escaped = False
    depth = 0
    for index, char in enumerate(text):
        if escaped:
            escaped = False
            continue
        if in_double:
            if char == "\\":
                escaped = True
            elif char == '"':
                in_double = False
            continue
        if in_single:
            if char == "'":
                in_single = False
            continue
        if char == '"':
            in_double = True
        elif char == "'":
            in_single = True
        elif char in "[{(":
            depth += 1
        elif char in "]})":
            depth -= 1
        elif char == ":" and depth == 0:
            return index
    return -1


def _parse_yaml_scalar(text: str) -> Any:
    value = text.strip()
    if not value:
        return ""
    if value.startswith('"') and value.endswith('"') and len(value) >= 2:
        try:
            return json.loads(value)
        except ValueError:
            return value[1:-1]
    if value.startswith("'") and value.endswith("'") and len(value) >= 2:
        return value[1:-1].replace("''", "'")
    lowered = value.lower()
    if lowered in {"null", "~"}:
        return None
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    if re.fullmatch(r"-?\d+", value):
        return int(value)
    return value


def _split_flow_items(body: str) -> list[str]:
    items: list[str] = []
    start = 0
    in_single = in_double = False
    escaped = False
    depth = 0
    for index, char in enumerate(body):
        if escaped:
            escaped = False
            continue
        if in_double:
            if char == "\\":
                escaped = True
            elif char == '"':
                in_double = False
            continue
        if in_single:
            if char == "'":
                in_single = False
            continue
        if char == '"':
            in_double = True
        elif char == "'":
            in_single = True
        elif char in "[{(":
            depth += 1
        elif char in "]})":
            depth -= 1
        elif char == "," and depth == 0:
            items.append(body[start:index].strip())
            start = index + 1
    tail = body[start:].strip()
    if tail:
        items.append(tail)
    return items


def _parse_flow_value(text: str, lineno: int) -> Any:
    value = text.strip()
    if value.startswith("["):
        if not value.endswith("]"):
            raise ValueError(f"unclosed flow sequence at line {lineno}")
        inner = value[1:-1].strip()
        if not inner:
            return []
        return [_parse_flow_value(item, lineno) for item in _split_flow_items(inner)]
    if value.startswith("{"):
        if not value.endswith("}"):
            raise ValueError(f"unclosed flow mapping at line {lineno}")
        inner = value[1:-1].strip()
        if not inner:
            return {}
        mapping: dict[str, Any] = {}
        for item in _split_flow_items(inner):
            colon = _find_mapping_colon(item)
            if colon < 0:
                raise ValueError(f"invalid flow mapping entry at line {lineno}: {item!r}")
            key = str(_parse_yaml_scalar(item[:colon]))
            if key in mapping:
                raise ValueError(f"duplicate key {key!r} at line {lineno}")
            mapping[key] = _parse_flow_value(item[colon + 1 :], lineno)
        return mapping
    return _parse_yaml_scalar(value)


def _tokenize_yaml(text: str) -> list[tuple[int, str, int]]:
    if "\t" in text:
        raise ValueError("tab character in YAML")
    tokens: list[tuple[int, str, int]] = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        stripped_line = _strip_yaml_comment(raw).rstrip()
        if not stripped_line.strip():
            continue
        content = stripped_line.lstrip(" ")
        if content in {"---", "..."}:
            continue
        indent = len(stripped_line) - len(content)
        tokens.append((indent, content, lineno))
    return tokens


def _split_mapping_entry(content: str, lineno: int) -> tuple[str, str]:
    colon = _find_mapping_colon(content)
    if colon < 0:
        raise ValueError(f"expected mapping entry at line {lineno}: {content!r}")
    key = str(_parse_yaml_scalar(content[:colon]))
    return key, content[colon + 1 :].strip()


def _parse_block_value(
    tokens: list[tuple[int, str, int]], index: int, parent_indent: int, rest: str, lineno: int
) -> tuple[Any, int]:
    if rest == "":
        if index < len(tokens) and tokens[index][0] > parent_indent:
            return _parse_yaml_block(tokens, index, tokens[index][0])
        return None, index
    if rest[0] in "|>":
        lines: list[tuple[int, str]] = []
        while index < len(tokens) and tokens[index][0] > parent_indent:
            lines.append((tokens[index][0], tokens[index][1]))
            index += 1
        if not lines:
            return "", index
        base = min(indent for indent, _content in lines)
        rendered = [(" " * (indent - base)) + content for indent, content in lines]
        if rest[0] == ">":
            value = " ".join(line.strip() for line in rendered if line.strip())
        else:
            value = "\n".join(rendered)
        if not rest.endswith("-"):
            value += "\n"
        return value, index
    value = _parse_flow_value(rest, lineno) if rest[0] in "[{" else _parse_yaml_scalar(rest)
    if index < len(tokens) and tokens[index][0] > parent_indent:
        raise ValueError(f"unexpected indentation at line {tokens[index][2]}")
    return value, index


def _parse_yaml_mapping(
    tokens: list[tuple[int, str, int]],
    index: int,
    indent: int,
    first_entry: tuple[str, int] | None = None,
) -> tuple[dict[str, Any], int]:
    mapping: dict[str, Any] = {}
    if first_entry is not None:
        content, lineno = first_entry
        key, rest = _split_mapping_entry(content, lineno)
        mapping[key] = None
        value, index = _parse_block_value(tokens, index, indent, rest, lineno)
        mapping[key] = value
    while index < len(tokens):
        tok_indent, content, lineno = tokens[index]
        if tok_indent < indent:
            break
        if tok_indent > indent:
            raise ValueError(f"unexpected indentation at line {lineno}")
        if _is_sequence_content(content):
            break
        key, rest = _split_mapping_entry(content, lineno)
        if key in mapping:
            raise ValueError(f"duplicate key {key!r} at line {lineno}")
        index += 1
        value, index = _parse_block_value(tokens, index, indent, rest, lineno)
        mapping[key] = value
    return mapping, index


def _parse_yaml_sequence(
    tokens: list[tuple[int, str, int]], index: int, indent: int
) -> tuple[list[Any], int]:
    items: list[Any] = []
    while index < len(tokens):
        tok_indent, content, lineno = tokens[index]
        if tok_indent < indent:
            break
        if tok_indent > indent:
            raise ValueError(f"unexpected indentation at line {lineno}")
        if not _is_sequence_content(content):
            break
        index += 1
        after = content[1:]
        stripped_after = after.lstrip(" ")
        if not stripped_after:
            if index < len(tokens) and tokens[index][0] > indent:
                value, index = _parse_yaml_block(tokens, index, tokens[index][0])
            else:
                value = None
            items.append(value)
            continue
        colon = _find_mapping_colon(stripped_after)
        if colon >= 0:
            key_indent = indent + 1 + (len(after) - len(stripped_after))
            mapping, index = _parse_yaml_mapping(
                tokens, index, key_indent, first_entry=(stripped_after, lineno)
            )
            items.append(mapping)
            continue
        items.append(_parse_flow_value(stripped_after, lineno) if stripped_after[0] in "[{" else _parse_yaml_scalar(stripped_after))
    return items, index


def _parse_yaml_block(
    tokens: list[tuple[int, str, int]], index: int, indent: int
) -> tuple[Any, int]:
    if index >= len(tokens):
        return None, index
    tok_indent, content, lineno = tokens[index]
    if tok_indent != indent:
        raise ValueError(f"bad indentation at line {lineno}")
    if _is_sequence_content(content):
        return _parse_yaml_sequence(tokens, index, indent)
    return _parse_yaml_mapping(tokens, index, indent)


def _parse_yaml_fallback(text: str) -> Any:
    tokens = _tokenize_yaml(text)
    if not tokens:
        return {}
    value, index = _parse_yaml_block(tokens, 0, tokens[0][0])
    if index != len(tokens):
        raise ValueError(f"unexpected content at line {tokens[index][2]}")
    return value


try:
    import yaml as _yaml
except ImportError:  # pragma: no cover - exercised on interpreters without PyYAML
    _yaml = None

if _yaml is not None:

    class _UniqueKeyLoader(_yaml.SafeLoader):
        pass

    def _construct_unique_mapping(loader, node, deep=False):
        mapping = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=deep)
            if key in mapping:
                raise _yaml.constructor.ConstructorError(
                    None, None, f"duplicate key {key!r}", key_node.start_mark
                )
            mapping[key] = loader.construct_object(value_node, deep=deep)
        return mapping

    _UniqueKeyLoader.add_constructor(
        _yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping
    )


def _parse_yaml_text(text: str) -> Any:
    if "\t" in text:
        raise ValueError("tab character in YAML")
    if _yaml is not None:
        return _yaml.load(text, Loader=_UniqueKeyLoader)
    return _parse_yaml_fallback(text)


def _load_yaml_file(path: Path) -> Any:
    if not path.is_file():
        raise AssertionError(f"required YAML file is missing: {path}")
    return _parse_yaml_text(path.read_text(encoding="utf-8"))


def _on_triggers(document: dict) -> dict[str, Any]:
    value = document.get("on", document.get(True))
    if isinstance(value, list):
        return {str(item): None for item in value}
    if isinstance(value, str):
        return {value: None}
    if isinstance(value, dict):
        return {str(key): item for key, item in value.items()}
    return {}


def _iter_key_values(value: Any, wanted: str):
    if isinstance(value, dict):
        for key, child in value.items():
            if key == wanted:
                yield child
            yield from _iter_key_values(child, wanted)
    elif isinstance(value, list):
        for child in value:
            yield from _iter_key_values(child, wanted)


def _as_list(value: Any) -> list:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _run_check_pages(root: Path, *extra_args: str) -> subprocess.CompletedProcess:
    return _run_script("check_pages.py", "--root", root, *extra_args)


def _write_pages_fixture(
    root: Path,
    *,
    site: bool = True,
    mkdocs_text: str | None = None,
    config: dict | None = None,
) -> None:
    mkdocs = mkdocs_text or (
        "site_name: Test Docs\n"
        "docs_dir: docs-site\n"
        "nav:\n"
        "  - Home: index.md\n"
        "  - Guide: guide.md\n"
        "  - Walkthrough: getting-started/walkthrough.md\n"
    )
    _write_text(root / "mkdocs.yml", mkdocs)
    docs_config = config if config is not None else {
        "forbidden_terms": ["forbiddenword"],
        "forbidden_allow": ["guide.md"],
    }
    _write_text(root / "docs-site" / "docs_config.json", json.dumps(docs_config) + "\n")
    _write_text(root / "docs-site" / "index.md", "# Home\n\nWelcome.\n")
    _write_text(
        root / "docs-site" / "guide.md",
        "# Guide\n\nMentions forbiddenword in an allow-listed page.\n",
    )
    _write_text(
        root / "docs-site" / "getting-started" / "walkthrough.md",
        "# Walkthrough\n\n<!-- stub -->\n",
    )
    if site:
        _write_text(
            root / "site" / "index.html",
            "<!doctype html><html lang=\"en\"><head>"
            "<link rel=\"stylesheet\" href=\"assets/css/extra.css\"></head>"
            "<body><script src=\"assets/js/app.js\"></script>"
            "<img src=\"assets/img/logo.png\" alt=\"Logo\"></body></html>\n",
        )
        _write_text(
            root / "site" / "assets" / "css" / "extra.css",
            "body { color: #111; background: url(\"../img/bg.png\"); }\n",
        )


def _write_llms_fixture(root: Path) -> None:
    _write_text(
        root / "mkdocs.yml",
        "site_name: Test Docs\n"
        "site_description: A test documentation site.\n"
        "site_url: https://docs.example.test/\n"
        "docs_dir: docs-site\n",
    )
    _write_text(
        root / "docs-site" / "guides" / "start.md",
        "# Start Guide\n\nFirst paragraph summary\ncontinues here with more detail.\n\nSecond paragraph.\n",
    )
    _write_text(
        root / "docs-site" / "index.md",
        "---\ntitle: Home\n---\n\n# Home\n\nWelcome to the home page.\n\nMore.\n",
    )
    _write_text(
        root / "docs-site" / "reference" / "api.md",
        "# API\n\nAPI summary sentence.\n\nBody text for full.\n",
    )


def _iter_text_files(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            name
            for name in dirnames
            if name not in SKIP_SCAN_DIRS
            and not name.endswith(".egg-info")
            and not name.startswith(".git")
        )
        for filename in sorted(filenames):
            path = Path(dirpath) / filename
            if path.suffix.lower() in BINARY_SUFFIXES:
                continue
            try:
                raw = path.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw:
                continue
            try:
                yield path, raw.decode("utf-8")
            except UnicodeDecodeError:
                continue


def _rhs_is_allowed(rhs: str) -> bool:
    value = rhs.strip()
    if not value:
        return True
    if value.startswith("${{"):
        end = value.find("}}")
        if end < 0:
            return False
        expression = value[: end + 2]
        return bool(
            re.fullmatch(
                r"\$\{\{\s*(?:vars|secrets)\.[A-Za-z0-9_]+\s*\}\}", expression
            )
        )
    if value[0] in "\"'":
        quote = value[0]
        index = 1
        buffer: list[str] = []
        while index < len(value):
            char = value[index]
            if char == "\\" and index + 1 < len(value):
                buffer.append(value[index : index + 2])
                index += 2
                continue
            if char == quote:
                content = "".join(buffer)
                if not content:
                    return True
                return bool(
                    content.startswith("${{")
                    and content.endswith("}}")
                    and ("vars." in content or "secrets." in content)
                )
            buffer.append(char)
            index += 1
        return False
    token_chars: list[str] = []
    depth = 0
    for char in value:
        if char in "([{":
            depth += 1
        elif char in ")]}":
            if depth == 0:
                break
            depth -= 1
        elif depth == 0 and char == ",":
            break
        token_chars.append(char)
    token = "".join(token_chars).strip()
    if not token:
        return True
    if token.startswith("$") and re.fullmatch(r"\$[A-Za-z_][A-Za-z0-9_]*", token):
        return True
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", token):
        return True
    if re.match(r"^[A-Za-z_][A-Za-z0-9_.]*", token) and ("(" in token or "[" in token):
        return "://" not in token
    return False


def _literal_setting_problems(root: Path) -> list[str]:
    problems: list[str] = []
    for path, text in _iter_text_files(root):
        relative = path.relative_to(root).as_posix()
        for match in SETTING_ASSIGN_RE.finditer(text):
            line_start = text.rfind("\n", 0, match.start()) + 1
            line_end = text.find("\n", match.end())
            if line_end < 0:
                line_end = len(text)
            line_rhs = text[match.end() : line_end].lstrip()
            if _rhs_is_allowed(line_rhs):
                continue
            key = match.group("quoted") or match.group("bare")
            lineno = text.count("\n", 0, line_start) + 1
            problems.append(
                f"{relative}:{lineno}: literal value assigned to {key}: {line_rhs[:80]}"
            )
    return problems


class Automation(unittest.TestCase):
    def test_diff_guard(self) -> None:
        _script("check_docs_diff.py")
        app_text = (
            '"""Module docstring."""\n'
            "import json\n\n\n"
            'CONSTANT = "original"\n\n\n'
            "def greet(name: str) -> str:\n"
            '    """Say hello."""\n'
            "    # keep in sync with docs-site/guide.md\n"
            '    return f"Hello, {name}!"\n'
        )
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory) / "repo"
            _init_git_repo(repo)
            _write_text(repo / "app.py", app_text)
            _write_text(repo / "docs-site" / "guide.md", "# Guide\n\nOriginal docs.\n")
            _write_text(repo / "CHANGELOG.md", "# Changelog\n\nInitial.\n")
            _write_text(repo / "mkdocs.yml", "site_name: Test\n")
            _write_text(repo / "notes.txt", "notes\n")
            _git_commit(repo, "baseline")

            def run_diff(*args: object) -> subprocess.CompletedProcess:
                return _run_script(
                    "check_docs_diff.py", "--base", "HEAD", "--root", repo, *args
                )

            def assert_clean(mutate) -> None:
                _reset_repo(repo)
                mutate()
                before = _snapshot_tree(repo)
                result = run_diff()
                self.assertEqual(
                    result.returncode,
                    0,
                    f"doc-only change must pass:\n{result.stdout}\n{result.stderr}",
                )
                self.assertEqual(_snapshot_tree(repo), before, "guard must not write files")

            def assert_rejected(mutate, expected_path: str) -> None:
                _reset_repo(repo)
                mutate()
                result = run_diff()
                combined = result.stdout + result.stderr
                self.assertEqual(result.returncode, 1, f"expected violation:\n{combined}")
                self.assertIn(expected_path, combined)

            assert_clean(lambda: _write_text(repo / "app.py", app_text.replace("Say hello.", "Say hello warmly.")))
            assert_clean(lambda: _write_text(repo / "app.py", app_text.replace("# keep in sync with docs-site/guide.md", "# comment only change")))
            assert_clean(lambda: _write_text(repo / "docs-site" / "guide.md", "# Guide\n\nOriginal docs.\n\nMore docs.\n"))
            assert_clean(lambda: _write_text(repo / "mkdocs.yml", "site_name: Test\nsite_description: Edited\n"))
            assert_clean(lambda: _write_text(repo / "CHANGELOG.md", "# Changelog\n\nInitial.\n\nNext.\n"))
            assert_clean(lambda: _write_text(repo / "docs-site" / "new-page.md", "# New\n"))

            assert_rejected(lambda: _write_text(repo / "app.py", app_text.replace('return f"Hello, {name}!"', 'return f"Hi, {name}!"')), "app.py")
            assert_rejected(lambda: _write_text(repo / "app.py", app_text.replace("def greet(", "def salute(")), "app.py")
            assert_rejected(lambda: _write_text(repo / "app.py", app_text.replace("import json\n", "import json\nimport sys\n")), "app.py")
            assert_rejected(lambda: _write_text(repo / "app.py", app_text.replace('"original"', '"changed"')), "app.py")
            assert_rejected(lambda: (repo / "app.py").unlink(), "app.py")
            assert_rejected(lambda: _write_text(repo / "untracked.py", "X = 1\n"), "untracked.py")
            assert_rejected(lambda: _write_text(repo / "notes.txt", "changed notes\n"), "notes.txt")
            assert_rejected(lambda: _write_text(repo / "app.py", "def broken(:\n"), "app.py")

            _reset_repo(repo)
            non_repo = Path(directory) / "not-a-repo"
            non_repo.mkdir()
            setup = _run_script(
                "check_docs_diff.py", "--base", "HEAD", "--root", non_repo
            )
            self.assertEqual(setup.returncode, 2, setup.stdout + setup.stderr)
            bad_ref = _run_script(
                "check_docs_diff.py", "--base", "no-such-ref", "--root", repo
            )
            self.assertEqual(bad_ref.returncode, 2, bad_ref.stdout + bad_ref.stderr)

    def test_snapshot_deterministic(self) -> None:
        _script("docs_sync.py")
        config = _load_real_config()
        expected_exports, expected_flags = _expected_surface(config)
        with tempfile.TemporaryDirectory() as directory:
            temp_root = Path(directory)
            _write_abs_config(temp_root / "docs-site")
            first = _run_script("docs_sync.py", "snapshot", "--root", temp_root)
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            surface_path = temp_root / "docs-site" / ".surface.json"
            self.assertTrue(surface_path.is_file(), "snapshot must write docs-site/.surface.json")
            first_bytes = surface_path.read_bytes()
            second = _run_script("docs_sync.py", "snapshot", "--root", temp_root)
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            second_bytes = surface_path.read_bytes()
            self.assertEqual(first_bytes, second_bytes, "snapshot must be byte-deterministic")
            self.assertTrue(first_bytes.endswith(b"\n"))
            self.assertNotIn(b"\r", first_bytes)

            surface_data = json.loads(first_bytes.decode("utf-8"))
            self.assertEqual(surface_data.get("schema"), 1)
            package_names = [package["name"] for package in surface_data["packages"]]
            self.assertEqual(package_names, sorted(package_names))
            self.assertEqual(set(package_names), set(expected_exports))
            packages = {package["name"]: package for package in surface_data["packages"]}
            for package_name, expected in expected_exports.items():
                exports = packages[package_name]["exports"]
                export_names = [entry["name"] for entry in exports]
                self.assertEqual(export_names, sorted(export_names))
                self.assertEqual(set(export_names), set(expected))
                by_name = {entry["name"]: entry for entry in exports}
                for export_name, (kind, signature) in expected.items():
                    with self.subTest(package=package_name, export=export_name):
                        entry = by_name[export_name]
                        self.assertEqual(entry.get("kind"), kind)
                        if signature is None:
                            self.assertIsInstance(entry.get("signature"), str)
                        else:
                            self.assertEqual(entry.get("signature"), signature)
                            if kind in {"class", "function"}:
                                self.assertTrue(entry["signature"], "callables need a signature")

            cli_entries = surface_data["cli"]
            commands = [entry["command"] for entry in cli_entries]
            self.assertEqual(commands, sorted(commands))
            self.assertEqual(set(commands), set(expected_flags))
            by_command = {entry["command"]: entry for entry in cli_entries}
            for command, expected_set in expected_flags.items():
                with self.subTest(command=command):
                    flags = by_command[command]["flags"]
                    self.assertEqual(flags, sorted(set(flags)))
                    self.assertTrue(
                        expected_set <= set(flags),
                        f"{command}: missing flags {sorted(expected_set - set(flags))}",
                    )

            diff = _run_script("docs_sync.py", "diff", "--root", temp_root)
            self.assertEqual(diff.returncode, 0, diff.stdout + diff.stderr)
            self.assertEqual(surface_path.read_bytes(), first_bytes)

            real_surface = ROOT / "docs-site" / ".surface.json"
            self.assertTrue(
                real_surface.is_file(),
                "docs-site/.surface.json must be committed after running docs_sync.py snapshot",
            )
            real_before = real_surface.read_bytes()
            real_diff = _run_script("docs_sync.py", "diff", "--root", ROOT)
            self.assertEqual(real_diff.returncode, 0, real_diff.stdout + real_diff.stderr)
            self.assertEqual(real_surface.read_bytes(), real_before, "diff must not write files")

    def test_agent_with_fake_gateway(self) -> None:
        _script("docs_agent.py")
        state = {"responses": [], "requests": [], "lock": threading.Lock()}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                with state["lock"]:
                    state["requests"].append(
                        {
                            "path": self.path,
                            "headers": {key.lower(): value for key, value in self.headers.items()},
                            "body": body,
                        }
                    )
                    responses = state["responses"]
                    if responses:
                        status, payload = responses.pop(0)
                    else:
                        status, payload = 500, b'{"error":"unexpected request"}'
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:
                return

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            gateway_base = "http" + "://" + "127.0.0.1:" + str(port) + "/v1"
            fake_model = "fake-model-" + uuid.uuid4().hex[:8]
            fake_key = "sentinel-" + uuid.uuid4().hex
            fake_url = gateway_base

            def chat_response(content: str) -> tuple[int, bytes]:
                payload = {
                    "id": "chatcmpl-test",
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": content},
                            "finish_reason": "stop",
                        }
                    ],
                }
                return 200, json.dumps(payload).encode("utf-8")

            def set_responses(*responses: tuple[int, bytes]) -> None:
                with state["lock"]:
                    state["responses"][:] = list(responses)

            def request_count() -> int:
                with state["lock"]:
                    return len(state["requests"])

            def full_env(url_value: str, model_value: str, key_value: str) -> dict[str, str]:
                env = _clean_env()
                env.update(dict(zip(SETTING_KEYS, (url_value, model_value, key_value))))
                return env

            def run_agent(root: Path, out: Path, surface: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
                return _run_script(
                    "docs_agent.py",
                    "--surface-diff",
                    surface,
                    "--out",
                    out,
                    "--root",
                    root,
                    env=env,
                )

            with tempfile.TemporaryDirectory() as directory:
                work_dir = Path(directory)
                root = work_dir / "root"
                page_text = (
                    "# Page\n\n"
                    "Keep this paragraph.\n\n"
                    "Repeat marker.\n\n"
                    "Repeat marker.\n"
                )
                page_path = root / "docs-site" / "page.md"
                _write_text(page_path, page_text)
                _write_text(root / "random.txt", "random text\n")
                outside_path = work_dir / "outside.md"
                _write_text(outside_path, "Outside text.\n")
                surface_path = work_dir / "surface.diff"
                _write_text(
                    surface_path,
                    "--- a/docs-site/page.md\n+++ b/docs-site/page.md\n"
                    "@@ -1 +1 @@\n-Keep this paragraph.\n+Keep this edited paragraph.\n",
                )
                before_tree = _snapshot_tree(root)

                edits_payload = {
                    "edits": [
                        {
                            "path": "docs-site/page.md",
                            "old": "Keep this paragraph.",
                            "new": "Keep this edited paragraph.",
                        },
                        {
                            "path": "docs-site/page.md",
                            "old": "Missing paragraph.",
                            "new": "Never applied.",
                        },
                        {
                            "path": "docs-site/page.md",
                            "old": "Repeat marker.",
                            "new": "Replaced repeat.",
                        },
                        {
                            "path": "../outside.md",
                            "old": "Outside text.",
                            "new": "Outside changed.",
                        },
                        {
                            "path": "random.txt",
                            "old": "random text",
                            "new": "random changed",
                        },
                    ]
                }
                set_responses(
                    chat_response(json.dumps({"targets": ["docs-site/page.md"]})),
                    chat_response(json.dumps(edits_payload)),
                )
                out_path = work_dir / "edits.json"
                result = run_agent(
                    root, out_path, surface_path, full_env(fake_url, fake_model, fake_key)
                )
                combined = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, combined)
                self.assertTrue(out_path.is_file(), "agent must write --out")
                self.assertEqual(
                    json.loads(out_path.read_text(encoding="utf-8")),
                    [
                        {
                            "path": "docs-site/page.md",
                            "old": "Keep this paragraph.",
                            "new": "Keep this edited paragraph.",
                        }
                    ],
                )
                self.assertEqual(_snapshot_tree(root), before_tree, "agent must not write repository files")
                self.assertEqual(outside_path.read_text(encoding="utf-8"), "Outside text.\n")

                dropped_lines = [line for line in result.stdout.splitlines() if line.startswith("dropped:")]
                self.assertGreaterEqual(len(dropped_lines), 4, combined)
                self.assertTrue(any("random.txt" in line for line in dropped_lines), combined)
                self.assertTrue(any("../outside.md" in line for line in dropped_lines), combined)
                self.assertGreaterEqual(
                    sum("docs-site/page.md" in line for line in dropped_lines), 2, combined
                )
                for line in dropped_lines:
                    self.assertGreater(len(line.split(":", 2)[-1].strip()), 0, line)
                self.assertNotIn(fake_key, result.stdout)
                self.assertNotIn(fake_key, result.stderr)
                self.assertNotIn(fake_key, out_path.read_text(encoding="utf-8"))

                with state["lock"]:
                    requests = list(state["requests"])
                self.assertEqual(len(requests), 2, f"expected triage and edit calls: {requests}")
                for request in requests:
                    self.assertEqual(request["path"], "/v1/chat/completions")
                    self.assertEqual(
                        request["headers"].get("authorization", ""), f"Bearer {fake_key}"
                    )
                    body = json.loads(request["body"].decode("utf-8"))
                    self.assertEqual(body.get("model"), fake_model)
                    self.assertEqual(body.get("temperature"), 0)
                    self.assertIsInstance(body.get("messages"), list)
                    self.assertTrue(body["messages"])

                before_requests = request_count()
                missing_out = work_dir / "missing.json"
                missing_env = _clean_env()
                missing_result = run_agent(root, missing_out, surface_path, missing_env)
                missing_combined = missing_result.stdout + missing_result.stderr
                self.assertEqual(missing_result.returncode, 0, missing_combined)
                self.assertEqual(json.loads(missing_out.read_text(encoding="utf-8")), [])
                self.assertIn("skipped", missing_combined.lower())
                self.assertNotIn(fake_key, missing_combined)
                self.assertEqual(request_count(), before_requests, "unset settings must not call the server")

                partial_env = _clean_env()
                partial_env[SETTING_KEYS[0]] = fake_url
                partial_out = work_dir / "partial.json"
                partial_result = run_agent(root, partial_out, surface_path, partial_env)
                partial_combined = partial_result.stdout + partial_result.stderr
                self.assertEqual(partial_result.returncode, 0, partial_combined)
                self.assertEqual(json.loads(partial_out.read_text(encoding="utf-8")), [])
                self.assertIn("skipped", partial_combined.lower())
                self.assertEqual(request_count(), before_requests, "partial settings must not call the server")

                for label, response in (
                    ("http-500", (500, b'{"error":"gateway down"}')),
                    ("invalid-json", chat_response("this is not json")),
                ):
                    with self.subTest(failure=label):
                        set_responses(response)
                        failure_out = work_dir / f"{label}.json"
                        failure_result = run_agent(
                            root, failure_out, surface_path, full_env(fake_url, fake_model, fake_key)
                        )
                        failure_combined = failure_result.stdout + failure_result.stderr
                        self.assertEqual(failure_result.returncode, 1, failure_combined)
                        self.assertIn("docs agent error:", failure_combined)
                        self.assertEqual(
                            json.loads(failure_out.read_text(encoding="utf-8")),
                            [],
                            "failure must still write an empty edits list",
                        )
                        self.assertNotIn(fake_key, failure_combined)
                        self.assertNotIn(fake_key, failure_out.read_text(encoding="utf-8"))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_no_gateway_in_files(self) -> None:
        agent_path = _script("docs_agent.py")
        agent_source = agent_path.read_text(encoding="utf-8")
        try:
            agent_tree = ast.parse(agent_source, filename=str(agent_path))
        except SyntaxError as exc:
            self.fail(f"scripts/docs_agent.py does not parse: {exc}")
        env_reads: set[str] = set()
        for node in ast.walk(agent_tree):
            if isinstance(node, ast.Call):
                func = node.func
                is_getenv = isinstance(func, ast.Attribute) and func.attr == "getenv"
                is_environ_get = (
                    isinstance(func, ast.Attribute)
                    and func.attr in {"get", "setdefault"}
                    and isinstance(func.value, ast.Attribute)
                    and func.value.attr == "environ"
                )
                if (is_getenv or is_environ_get) and node.args:
                    first = node.args[0]
                    if isinstance(first, ast.Constant) and isinstance(first.value, str):
                        env_reads.add(first.value)
            if isinstance(node, ast.Subscript):
                value = node.value
                if (
                    isinstance(value, ast.Attribute)
                    and value.attr == "environ"
                    and isinstance(node.slice, ast.Constant)
                    and isinstance(node.slice.value, str)
                ):
                    env_reads.add(node.slice.value)
        env_constant_re = re.compile(
            r"^(?:(?:DOCS_|PLAYBACK_|LLM_|JUDGE_|OPENAI_|ANTHROPIC_|GOOGLE_|GEMINI_)[A-Z0-9_]*"
            r"|[A-Z][A-Z0-9_]*_(?:URL|KEY|MODEL|TOKEN|SECRET|PROXY|HOST|PORT))$"
        )
        env_constants = {
            node.value
            for node in ast.walk(agent_tree)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and env_constant_re.fullmatch(node.value)
        }
        self.assertTrue(
            (env_reads | env_constants) <= set(SETTING_KEYS),
            f"docs_agent.py uses environment settings beyond the three approved names: "
            f"{sorted((env_reads | env_constants) - set(SETTING_KEYS))}",
        )
        self.assertNotRegex(agent_source, r"(?i)https?://")
        lowered_agent = agent_source.casefold()
        for host in GATEWAY_HOSTS:
            self.assertNotIn(host, lowered_agent, f"gateway hostname {host!r} appears in docs_agent.py")
        for pattern in KEY_SHAPED_PATTERNS:
            match = pattern.search(agent_source)
            self.assertIsNone(match, f"key-shaped literal in docs_agent.py: {match.group(0) if match else ''}")

        problems = _literal_setting_problems(ROOT)
        self.assertFalse(problems, "\n".join(problems))

        expected_sources = dict(zip(SETTING_KEYS, ("vars", "vars", "secrets")))
        sync_workflow = ROOT / ".github" / "workflows" / "docs-sync.yml"
        self.assertTrue(sync_workflow.is_file(), f"missing workflow: {sync_workflow}")
        workflow_files = sorted(sync_workflow.parent.glob("*.yml"))
        connector_workflows = _connector_root() / ".github" / "workflows"
        if connector_workflows.is_dir():
            workflow_files.extend(sorted(connector_workflows.glob("*.yml")))
        found_keys: set[str] = set()
        for workflow in workflow_files:
            text = workflow.read_text(encoding="utf-8")
            for match in SETTING_ASSIGN_RE.finditer(text):
                line_end = text.find("\n", match.end())
                if line_end < 0:
                    line_end = len(text)
                rhs = text[match.end() : line_end].strip()
                key = match.group("quoted") or match.group("bare")
                expression = re.fullmatch(
                    r"\$\{\{\s*(vars|secrets)\.([A-Za-z0-9_]+)\s*\}\}\s*(?:#.*)?", rhs
                )
                self.assertIsNotNone(
                    expression,
                    f"{workflow.name}: env {key} must be a GitHub expression, got {rhs!r}",
                )
                source, expression_name = expression.group(1), expression.group(2)
                self.assertEqual(expression_name, key)
                self.assertEqual(source, expected_sources[key])
                if workflow.resolve() == sync_workflow.resolve():
                    found_keys.add(key)
        self.assertEqual(found_keys, set(SETTING_KEYS), "docs-sync.yml must pass all three settings")

    def test_wheel_has_no_docs_code(self) -> None:
        pyproject_text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        pyproject_data = _load_pyproject_data(pyproject_text)
        project = pyproject_data["project"]
        self.assertEqual(project.get("dependencies", []), [])
        optional = project.get("optional-dependencies", {})
        self.assertEqual(set(optional), {"claude", "openai"})
        flattened = " ".join(
            str(item) for values in optional.values() for item in (values or [])
        ).casefold()
        for token in ("mkdocs", "mike", "mkdocstrings", "pymdown", "pa11y", "codespell"):
            self.assertNotIn(token, flattened)
        self.assertEqual(set(project.get("scripts", {})), {"playback-eval", "playback-server"})
        setuptools = pyproject_data.get("tool", {}).get("setuptools", {})
        packages_find = setuptools.get("packages", {}).get("find", {})
        self.assertEqual(packages_find.get("include"), ["playback*"])
        package_data = setuptools.get("package-data", {})
        self.assertEqual(set(package_data), {"playback.server"})
        self.assertEqual(
            package_data.get("playback.server"), ["ui.html", "fonts/*.woff2", "fonts/OFL.txt"]
        )

        manifest = ROOT / "MANIFEST.in"
        if manifest.is_file():
            active = [
                line.strip()
                for line in manifest.read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.strip().startswith("#")
            ]
            for line in active:
                self.assertNotRegex(line, r"(?<![A-Za-z0-9_-])scripts(?:/|\b)")
                self.assertNotIn("docs-site", line)

        dist = ROOT / "dist"
        wheels = sorted(dist.glob("playback-*.whl")) if dist.is_dir() else []
        for wheel in wheels:
            with self.subTest(wheel=wheel.name), zipfile.ZipFile(wheel) as archive:
                names = archive.namelist()
                self.assertFalse(
                    [name for name in names if name.startswith(("scripts/", "docs-site/"))],
                    f"{wheel.name} must not package scripts/ or docs-site/",
                )
                metadata_names = [name for name in names if name.endswith("/METADATA") or name == "METADATA"]
                self.assertTrue(metadata_names, f"{wheel.name} has no METADATA")
                metadata = archive.read(metadata_names[0]).decode("utf-8", "replace")
                requires = [
                    line for line in metadata.splitlines() if line.lower().startswith("requires-dist:")
                ]
                joined = "\n".join(requires).casefold()
                for token in ("mkdocs", "mike", "mkdocstrings", "pymdown", "pa11y", "codespell"):
                    self.assertNotIn(token, joined, f"{wheel.name}: unexpected dependency on {token}")

    def test_check_pages(self) -> None:
        _script("check_pages.py")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_pages_fixture(root)
            before = _snapshot_tree(root)
            clean = _run_check_pages(root)
            self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
            self.assertIn("check_pages: OK", clean.stdout)
            self.assertEqual(_snapshot_tree(root), before, "check_pages must not write files")

        mutations = [
            (
                "non-allowlisted stub",
                lambda root: _write_text(
                    root / "docs-site" / "index.md", "# Home\n\nWelcome.\n\n<!-- stub -->\n"
                ),
                ("stub marker remains", "index.md"),
            ),
            (
                "forbidden term casefold",
                lambda root: _write_text(
                    root / "docs-site" / "index.md", "# Home\n\nWelcome. ForbiddenWord here.\n"
                ),
                ("forbidden term", "index.md"),
            ),
            (
                "external html asset",
                lambda root: _write_text(
                    root / "site" / "index.html",
                    (root / "site" / "index.html").read_text(encoding="utf-8")
                    + '<script src="https://cdn.example.com/x.js"></script>\n',
                ),
                ("external host in built site", "https://cdn.example.com/x.js"),
            ),
            (
                "external css asset",
                lambda root: _write_text(
                    root / "site" / "assets" / "css" / "extra.css",
                    "body { background: url(https://cdn.example.com/bg.png); }\n",
                ),
                ("external host in built site", "https://cdn.example.com/bg.png"),
            ),
            (
                "page absent from nav",
                lambda root: _write_text(root / "docs-site" / "orphan.md", "# Orphan\n"),
                ("page not in navigation", "orphan.md"),
            ),
            (
                "nav path missing",
                lambda root: _write_text(
                    root / "mkdocs.yml",
                    (root / "mkdocs.yml").read_text(encoding="utf-8")
                    + "  - Missing: missing.md\n",
                ),
                ("navigation page missing", "missing.md"),
            ),
        ]
        for label, mutate, expected in mutations:
            with self.subTest(mutation=label), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                _write_pages_fixture(root)
                mutate(root)
                before = _snapshot_tree(root)
                result = _run_check_pages(root)
                combined = result.stdout + result.stderr
                self.assertEqual(result.returncode, 1, combined)
                for text in expected:
                    self.assertIn(text, combined)
                self.assertEqual(_snapshot_tree(root), before, "check_pages must not write files")

        with self.subTest(case="TODO(docs) warning only"), tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_pages_fixture(root)
            _write_text(root / "docs-site" / "index.md", "# Home\n\nWelcome.\n\nTODO(docs): later.\n")
            before = _snapshot_tree(root)
            result = _run_check_pages(root)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("TODO(docs)", result.stderr)
            self.assertIn("warning", result.stderr.lower())
            self.assertIn("index.md", result.stderr)
            self.assertEqual(_snapshot_tree(root), before)

        with self.subTest(case="missing site optional"), tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_pages_fixture(root, site=False)
            before = _snapshot_tree(root)
            result = _run_check_pages(root)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(_snapshot_tree(root), before)

        with self.subTest(case="missing site required"), tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_pages_fixture(root, site=False)
            before = _snapshot_tree(root)
            result = _run_check_pages(root, "--require-site")
            combined = result.stdout + result.stderr
            self.assertEqual(result.returncode, 1, combined)
            self.assertIn("built site not found", combined)
            self.assertIn("site", combined)
            self.assertEqual(_snapshot_tree(root), before)

        with self.subTest(case="repo-relative forbidden allowlist"), tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_pages_fixture(
                root,
                config={"forbidden_terms": ["forbiddenword"], "forbidden_allow": ["docs-site/guide.md"]},
            )
            result = _run_check_pages(root)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        with self.subTest(case="setup error malformed config"), tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_pages_fixture(root)
            _write_text(root / "docs-site" / "docs_config.json", "{not json\n")
            result = _run_check_pages(root)
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)

    def test_llms_txt_check(self) -> None:
        _script("gen_llms_txt.py")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_llms_fixture(root)
            generated = _run_script("gen_llms_txt.py", "--root", root)
            self.assertEqual(generated.returncode, 0, generated.stdout + generated.stderr)
            llms_path = root / "docs-site" / "llms.txt"
            full_path = root / "docs-site" / "llms-full.txt"
            self.assertTrue(llms_path.is_file(), "gen_llms_txt.py must write llms.txt")
            self.assertTrue(full_path.is_file(), "gen_llms_txt.py must write llms-full.txt")
            llms_bytes = llms_path.read_bytes()
            self.assertNotIn(b"\r", llms_bytes)
            self.assertNotIn(b"\r", full_path.read_bytes())
            llms_text = llms_bytes.decode("utf-8")
            self.assertTrue(
                llms_text.startswith("# Test Docs\n\n> A test documentation site.\n\n## Pages\n\n"),
                llms_text,
            )
            page_lines = [line for line in llms_text.splitlines() if line.startswith("- [")]
            self.assertEqual(
                page_lines,
                [
                    "- [Start Guide](https://docs.example.test/guides/start/): First paragraph summary continues here with more detail.",
                    "- [Home](https://docs.example.test/): Welcome to the home page.",
                    "- [API](https://docs.example.test/reference/api/): API summary sentence.",
                ],
            )
            self.assertNotIn("title: Home", llms_text)
            full_text = full_path.read_text(encoding="utf-8")
            self.assertTrue(full_text.startswith("# Test Docs\n\n> A test documentation site.\n\n"))
            self.assertNotIn("title: Home", full_text)
            positions = [
                full_text.index("# Start Guide"),
                full_text.index("# Home"),
                full_text.index("# API"),
            ]
            self.assertEqual(positions, sorted(positions))
            self.assertEqual([line for line in full_text.splitlines() if line == "---"], ["---", "---"])
            self.assertIn("Second paragraph.", full_text)
            self.assertIn("Body text for full.", full_text)

            before_check = _snapshot_tree(root)
            check = _run_script("gen_llms_txt.py", "--check", "--root", root)
            self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
            self.assertEqual(_snapshot_tree(root), before_check, "--check must not write files")

            _write_text(
                root / "docs-site" / "reference" / "api.md",
                "# API\n\nChanged API summary.\n\nBody text for full.\n",
            )
            stale_before = _snapshot_tree(root)
            stale = _run_script("gen_llms_txt.py", "--check", "--root", root)
            stale_output = stale.stdout + stale.stderr
            self.assertEqual(stale.returncode, 1, stale_output)
            self.assertIn("stale", stale_output)
            self.assertIn("docs-site/llms.txt", stale_output)
            self.assertIn("docs-site/llms-full.txt", stale_output)
            self.assertEqual(_snapshot_tree(root), stale_before, "--check must not rewrite stale files")

            regenerated = _run_script("gen_llms_txt.py", "--root", root)
            self.assertEqual(regenerated.returncode, 0, regenerated.stdout + regenerated.stderr)
            self.assertIn("Changed API summary.", llms_path.read_text(encoding="utf-8"))
            check_again = _run_script("gen_llms_txt.py", "--check", "--root", root)
            self.assertEqual(check_again.returncode, 0, check_again.stdout + check_again.stderr)

            llms_path.unlink()
            full_path.unlink()
            missing = _run_script("gen_llms_txt.py", "--check", "--root", root)
            missing_output = missing.stdout + missing.stderr
            self.assertEqual(missing.returncode, 1, missing_output)
            self.assertIn("docs-site/llms.txt", missing_output)
            self.assertIn("docs-site/llms-full.txt", missing_output)
            self.assertFalse(llms_path.exists())
            self.assertFalse(full_path.exists())

        self.assertTrue((ROOT / "docs-site" / "llms.txt").is_file(), "docs-site/llms.txt must be generated")
        self.assertTrue((ROOT / "docs-site" / "llms-full.txt").is_file(), "docs-site/llms-full.txt must be generated")
        real_before = (
            (ROOT / "docs-site" / "llms.txt").read_bytes(),
            (ROOT / "docs-site" / "llms-full.txt").read_bytes(),
        )
        real_check = _run_script("gen_llms_txt.py", "--check", "--root", ROOT)
        self.assertEqual(real_check.returncode, 0, real_check.stdout + real_check.stderr)
        self.assertEqual(
            (
                (ROOT / "docs-site" / "llms.txt").read_bytes(),
                (ROOT / "docs-site" / "llms-full.txt").read_bytes(),
            ),
            real_before,
            "--check must not write files",
        )

    def test_workflows_lint(self) -> None:
        workflow_paths = [
            ROOT / ".github" / "workflows" / "docs-check.yml",
            ROOT / ".github" / "workflows" / "docs-deploy.yml",
            ROOT / ".github" / "workflows" / "docs-sync.yml",
        ]
        dependabot_path = ROOT / ".github" / "dependabot.yml"
        connector_workflow = _connector_root() / ".github" / "workflows" / "docs-notify.yml"
        expected_triggers = {
            "docs-check.yml": {"pull_request", "workflow_call", "workflow_dispatch"},
            "docs-deploy.yml": {"push", "workflow_dispatch"},
            "docs-sync.yml": {"push", "repository_dispatch", "workflow_dispatch"},
            "docs-notify.yml": {"push", "pull_request", "workflow_dispatch"},
        }
        expected_permissions = {
            "docs-check.yml": {"contents": "read"},
            "docs-deploy.yml": {"contents": "write"},
            "docs-sync.yml": {"contents": "write", "pull-requests": "write"},
            "docs-notify.yml": {"contents": "read"},
        }
        remote_uses = set()
        for path in [*workflow_paths, connector_workflow]:
            self.assertTrue(path.is_file(), f"required workflow file is missing: {path}")
        for path in [*workflow_paths, connector_workflow]:
            with self.subTest(workflow=path.name):
                text = path.read_text(encoding="utf-8")
                self.assertNotIn("pull_request_target", text.lower())
                document = _parse_yaml_text(text)
                self.assertIsInstance(document, dict)
                self.assertTrue(document.get("name"), "workflow needs a name")
                triggers = _on_triggers(document)
                self.assertTrue(document.get("on", document.get(True)) is not None, "workflow needs on:")
                self.assertTrue(
                    expected_triggers[path.name] <= set(triggers),
                    f"{path.name}: missing triggers {sorted(expected_triggers[path.name] - set(triggers))}",
                )
                jobs = document.get("jobs")
                self.assertIsInstance(jobs, dict)
                self.assertTrue(jobs, f"{path.name}: jobs must not be empty")
                permissions = document.get("permissions")
                self.assertIsInstance(permissions, dict, f"{path.name}: permissions must be explicit mapping")
                self.assertNotIn("write-all", text.lower())
                for scope, level in permissions.items():
                    self.assertIn(level, {"read", "write", "none"})
                self.assertEqual(permissions, expected_permissions[path.name])
                for uses in _iter_key_values(document, "uses"):
                    self.assertIsInstance(uses, str)
                    if uses.startswith("./"):
                        self.assertRegex(uses, r"^\./\.github/workflows/[\w.-]+\.ya?ml$")
                    else:
                        self.assertRegex(uses, r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-f]{40}$")
                        remote_uses.add(uses)

        self.assertTrue(remote_uses, "workflows must use actions")
        self.assertTrue(
            remote_uses <= ALLOWED_ACTIONS,
            f"unexpected action references: {sorted(remote_uses - ALLOWED_ACTIONS)}",
        )

        with self.subTest(file="dependabot.yml"):
            dependabot = _load_yaml_file(dependabot_path)
            self.assertIsInstance(dependabot, dict)
            self.assertEqual(dependabot.get("version"), 2)
            updates = dependabot.get("updates")
            self.assertIsInstance(updates, list)
            self.assertEqual(len(updates), 1)
            update = updates[0]
            self.assertEqual(update.get("package-ecosystem"), "github-actions")
            self.assertEqual(update.get("directory"), "/")
            schedule = update.get("schedule")
            self.assertIsInstance(schedule, dict)
            self.assertEqual(schedule.get("interval"), "weekly")

        malformed = {
            "duplicate key": "name: one\nname: two\n",
            "tab indentation": "jobs:\n\tcheck: {}\n",
            "unclosed flow": "jobs: [unclosed\n",
        }
        for label, text in malformed.items():
            with self.subTest(malformed=label):
                with self.assertRaises(Exception):
                    _parse_yaml_text(text)

    def test_ensure_cname_extra(self) -> None:
        _script("ensure_cname.py")
        with tempfile.TemporaryDirectory() as directory:
            work_dir = Path(directory)
            repo = work_dir / "repo"
            _init_git_repo(repo)
            _write_text(repo / "index.html", "<html></html>\n")
            _git_commit(repo, "initial")
            _git(["branch", "gh-pages"], repo)
            first = _run_script(
                "ensure_cname.py",
                "--repo",
                repo,
                "--domain",
                "docs.getplayback.dev",
                "--branch",
                "gh-pages",
                "--no-push",
            )
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            cname = _git(["show", "gh-pages:CNAME"], repo).stdout.replace("\r\n", "\n")
            self.assertEqual(cname, "docs.getplayback.dev\n")
            first_sha = _git(["rev-parse", "gh-pages"], repo).stdout.strip()
            author = _git(["log", "-1", "--format=%an%n%ae%n%s", "gh-pages"], repo).stdout
            self.assertIn("grapine-docs-bot", author)
            self.assertIn("oss@grapine.ai", author)

            second = _run_script(
                "ensure_cname.py",
                "--domain",
                "docs.getplayback.dev",
                "--branch",
                "gh-pages",
                "--repo",
                repo,
                "--no-push",
            )
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            self.assertEqual(_git(["rev-parse", "gh-pages"], repo).stdout.strip(), first_sha)
            self.assertEqual(_git(["show", "gh-pages:CNAME"], repo).stdout, cname)

            no_branch = work_dir / "no-branch"
            _init_git_repo(no_branch)
            _write_text(no_branch / "index.html", "<html></html>\n")
            _git_commit(no_branch, "initial")
            missing = _run_script(
                "ensure_cname.py",
                "--domain",
                "docs.getplayback.dev",
                "--branch",
                "gh-pages",
                "--repo",
                no_branch,
                "--no-push",
            )
            self.assertEqual(missing.returncode, 1, missing.stdout + missing.stderr)
            self.assertIn("gh-pages", missing.stdout + missing.stderr)
            verify = _git(["rev-parse", "--verify", "gh-pages"], no_branch, check=False)
            self.assertNotEqual(verify.returncode, 0)

            invalid = _run_script(
                "ensure_cname.py",
                "--repo",
                repo,
                "--domain",
                "bad domain/name",
                "--branch",
                "gh-pages",
                "--no-push",
            )
            self.assertEqual(invalid.returncode, 2, invalid.stdout + invalid.stderr)

    def test_check_kit_copies_extra(self) -> None:
        _script("check_kit_copies.py")
        with tempfile.TemporaryDirectory() as directory:
            work_dir = Path(directory)
            sdk = work_dir / "sdk"
            connector = work_dir / "connector"
            scripts_content = {
                "scripts/check_docstrings.py": b'"""fixture docstrings script."""\n',
                "scripts/check_docs_diff.py": b'"""fixture diff script."""\n',
            }
            for relative, content in scripts_content.items():
                (sdk / relative).parent.mkdir(parents=True, exist_ok=True)
                (sdk / relative).write_bytes(content)
                (connector / relative).parent.mkdir(parents=True, exist_ok=True)
                (connector / relative).write_bytes(content)
            _write_text(sdk / "playback" / "__init__.py", "")
            _write_text(connector / "playback_connector" / "__init__.py", "")
            _write_text(
                sdk / "docs-site" / "docs_config.json",
                json.dumps(
                    {
                        "packages": [
                            {"name": "playback", "src": "playback"},
                            {"name": "playback_connector", "src": "../connector/playback_connector"},
                        ]
                    }
                )
                + "\n",
            )
            manifest = {
                "schema": 1,
                "scripts": [
                    {
                        "path": relative,
                        "sha256": hashlib.sha256(content).hexdigest(),
                    }
                    for relative, content in sorted(scripts_content.items())
                ],
            }
            kit_path = sdk / "docs-kit.json"
            _write_text(kit_path, json.dumps(manifest, indent=2) + "\n")

            clean = _run_script("check_kit_copies.py", "--root", sdk)
            clean_output = clean.stdout + clean.stderr
            self.assertEqual(clean.returncode, 0, clean_output)
            self.assertIn("NEEDS_EXAMPLES", clean_output)

            (connector / "scripts" / "check_docs_diff.py").write_bytes(b"mismatch\n")
            mismatch = _run_script("check_kit_copies.py", "--root", sdk)
            mismatch_output = mismatch.stdout + mismatch.stderr
            self.assertEqual(mismatch.returncode, 1, mismatch_output)
            self.assertIn("copy mismatch", mismatch_output)
            self.assertIn("scripts/check_docs_diff.py", mismatch_output)

            (connector / "scripts" / "check_docs_diff.py").write_bytes(
                scripts_content["scripts/check_docs_diff.py"]
            )
            (sdk / "scripts" / "check_docstrings.py").write_bytes(b"altered self copy\n")
            self_mismatch = _run_script("check_kit_copies.py", "--root", sdk)
            self_output = self_mismatch.stdout + self_mismatch.stderr
            self.assertEqual(self_mismatch.returncode, 1, self_output)
            self.assertIn("self mismatch", self_output)
            self.assertIn("scripts/check_docstrings.py", self_output)

            missing_manifest = _run_script(
                "check_kit_copies.py", "--root", sdk, "--kit", work_dir / "missing-kit.json"
            )
            self.assertEqual(
                missing_manifest.returncode, 2, missing_manifest.stdout + missing_manifest.stderr
            )

    def test_docs_check_local_extra(self) -> None:
        script = _script("docs_check_local.sh")
        raw = script.read_bytes()
        self.assertNotIn(b"\r", raw, "docs_check_local.sh must use LF line endings")
        text = raw.decode("utf-8")
        self.assertTrue(text.startswith("#!/usr/bin/env bash"))
        self.assertIn("set -euo pipefail", text)
        self.assertIn("requirements-docs.txt", text)
        expected_fragments = (
            "check_docstrings.py",
            "gen_cli_docs.py --check",
            "check_env_docs.py",
            "gen_llms_txt.py --check",
            "run_transcripts.py",
            "check_contrast.py",
            "check_kit_copies.py",
            "mkdocs build --strict",
            "check_pages.py --require-site",
            "a11y_check.py",
            "docs_check_local: OK",
        )
        for fragment in expected_fragments:
            self.assertIn(fragment, text)
        bash = None
        for candidate in (r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files\Git\bin\sh.exe"):
            if Path(candidate).is_file():
                bash = candidate
                break
        if not bash:
            bash = shutil.which("bash")
        if bash:
            syntax = subprocess.run(
                [bash, "-n", script.as_posix()],
                env=_clean_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            self.assertEqual(syntax.returncode, 0, syntax.stdout + syntax.stderr)

    def test_deploy_requires_check(self) -> None:
        deploy = _load_yaml_file(ROOT / ".github" / "workflows" / "docs-deploy.yml")
        check = _load_yaml_file(ROOT / ".github" / "workflows" / "docs-check.yml")
        self.assertIsInstance(deploy, dict)
        self.assertIsInstance(check, dict)
        triggers = _on_triggers(deploy)
        self.assertIn("push", triggers)
        self.assertIn("workflow_dispatch", triggers)
        push = triggers.get("push") or {}
        self.assertIsInstance(push, dict)
        self.assertIn("main", _as_list(push.get("branches")))
        self.assertIn("v*", _as_list(push.get("tags")))
        permissions = deploy.get("permissions")
        self.assertIsInstance(permissions, dict)
        self.assertEqual(permissions.get("contents"), "write")
        self.assertNotIn("write-all", json.dumps(permissions))

        jobs = deploy.get("jobs")
        self.assertIsInstance(jobs, dict)
        self.assertIn("check", jobs)
        self.assertIn("deploy", jobs)
        self.assertEqual(jobs["check"].get("uses"), "./.github/workflows/docs-check.yml")
        deploy_job = jobs["deploy"]
        self.assertIn("check", _as_list(deploy_job.get("needs")))
        runs = [
            str(step.get("run", ""))
            for step in deploy_job.get("steps", [])
            if isinstance(step, dict)
        ]
        joined = "\n".join(runs)
        self.assertIn("mike deploy", joined)
        self.assertIn("set-default", joined)
        self.assertIn("ensure_cname.py", joined)

        check_triggers = _on_triggers(check)
        self.assertIn("workflow_call", check_triggers)

    def test_docs_sync_rejects_transcript_agent_edits(self) -> None:
        from scripts import docs_sync

        page_text = (
            "# Page\n\n"
            "Intro paragraph.\n\n"
            "```transcript name=first\n"
            "$ echo hi\n"
            "hi\n"
            "```\n\n"
            "Footer.\n"
        )
        other_text = (
            "# Other\n\n"
            "```transcript name=second\n"
            "$ echo ok\n"
            "ok\n"
            "```\n"
        )
        edits = [
            {"path": "docs-site/page.md", "old": "Footer.", "new": "Footer updated."},
            {"path": "docs-site/page.md", "old": "$ echo hi", "new": "$ echo hacked"},
            {
                "path": "docs-site/page.md",
                "old": "Footer updated.",
                "new": "Footer updated.\n\n```transcript name=evil\n$ echo pwned\n```",
            },
            {"path": "docs-site/other.md", "old": "$ echo ok", "new": "$ echo pwned"},
        ]

        def fake_python(root_arg, script, *args, **kwargs):
            if script == "docs_agent.py":
                out_index = args.index("--out") + 1
                Path(args[out_index]).write_text(json.dumps(edits), encoding="utf-8")
                return subprocess.CompletedProcess([script], 0, "", "")
            if script == "check_docs_diff.py":
                return subprocess.CompletedProcess([script], 0, "", "")
            raise AssertionError(f"unexpected script call: {script}")

        with tempfile.TemporaryDirectory() as directory:
            work_dir = Path(directory)
            root = work_dir / "root"
            _write_text(root / "docs-site" / "page.md", page_text)
            _write_text(root / "docs-site" / "other.md", other_text)
            with mock.patch.object(docs_sync, "_python", side_effect=fake_python):
                state = docs_sync._run_agent(root, "-old\n+new\n", None)
            page_after = (root / "docs-site" / "page.md").read_text(encoding="utf-8")
            self.assertIn("Footer updated.", page_after)
            self.assertIn("$ echo hi", page_after)
            self.assertNotIn("$ echo hacked", page_after)
            self.assertNotIn("transcript name=evil", page_after)
            self.assertEqual(
                (root / "docs-site" / "other.md").read_bytes(), other_text.encode("utf-8")
            )
            self.assertEqual(state["status"], "applied 1; rejected 3")
            self.assertTrue(state["guard_failed"])
            self.assertEqual(len(state["rejected"]), 3)
            for item in state["rejected"]:
                self.assertIn("transcript edit rejected", item["reason"])
                self.assertIn(item["path"], item["reason"])
            report = docs_sync._render_report([], True, "surface", state, [], [])
            self.assertIn("transcript edit rejected", report)
            self.assertIn("docs-site/page.md", report)
            self.assertIn("Rejected edits", report)

    def test_docs_sync_scrubs_agent_settings(self) -> None:
        from scripts import docs_sync

        captured: list[dict[str, str] | None] = []

        def fake_run(command, **kwargs):
            captured.append(kwargs.get("env"))
            return subprocess.CompletedProcess(command, 0, "", "")

        env = {key: "sentinel-" + key for key in SETTING_KEYS}
        with mock.patch.dict(os.environ, env, clear=False):
            scrubbed = docs_sync._scrubbed_env()
            for key in SETTING_KEYS:
                self.assertNotIn(key, scrubbed)
            with mock.patch.object(docs_sync.subprocess, "run", side_effect=fake_run):
                docs_sync._run(Path("."), ["echo", "ok"])
                docs_sync._python(Path("."), "dummy.py")
        self.assertEqual(len(captured), 2)
        for captured_env in captured:
            self.assertIsNotNone(captured_env)
            assert captured_env is not None
            for key in SETTING_KEYS:
                self.assertNotIn(key, captured_env)

    def test_agent_rejects_bad_url_and_cross_origin_redirect(self) -> None:
        _script("docs_agent.py")
        state = {"redirect_target": "", "other_requests": []}

        class RedirectHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                self.send_response(302)
                self.send_header("Location", state["redirect_target"])
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                return

        class OtherHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                state["other_requests"].append(self.path)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, format: str, *args: object) -> None:
                return

        first = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
        other = http.server.ThreadingHTTPServer(("127.0.0.1", 0), OtherHandler)
        threads = [
            threading.Thread(target=server.serve_forever, daemon=True)
            for server in (first, other)
        ]
        for thread in threads:
            thread.start()
        try:
            other_port = other.server_address[1]
            state["redirect_target"] = "http" + "://" + "127.0.0.1:" + str(other_port) + "/steal"
            first_url = "http" + "://" + "127.0.0.1:" + str(first.server_address[1]) + "/v1"
            with tempfile.TemporaryDirectory() as directory:
                work_dir = Path(directory)
                root = work_dir / "root"
                _write_text(root / "docs-site" / "page.md", "# Page\n\nText.\n")
                surface_path = work_dir / "surface.diff"
                _write_text(surface_path, "-old\n+new\n")
                fake_key = "sentinel-" + uuid.uuid4().hex
                redirect_env = _clean_env()
                redirect_env.update(dict(zip(SETTING_KEYS, (first_url, "fake-model", fake_key))))
                redirect_out = work_dir / "redirect.json"
                result = _run_script(
                    "docs_agent.py",
                    "--surface-diff",
                    surface_path,
                    "--out",
                    redirect_out,
                    "--root",
                    root,
                    env=redirect_env,
                )
                combined = result.stdout + result.stderr
                self.assertEqual(result.returncode, 1, combined)
                self.assertIn("docs agent error:", combined)
                self.assertEqual(json.loads(redirect_out.read_text(encoding="utf-8")), [])
                self.assertNotIn(fake_key, combined)
                self.assertEqual(state["other_requests"], [])

                bad_env = _clean_env()
                bad_env.update(dict(zip(SETTING_KEYS, ("not a url", "fake-model", fake_key))))
                bad_out = work_dir / "bad-url.json"
                bad = _run_script(
                    "docs_agent.py",
                    "--surface-diff",
                    surface_path,
                    "--out",
                    bad_out,
                    "--root",
                    root,
                    env=bad_env,
                )
                bad_combined = bad.stdout + bad.stderr
                self.assertEqual(bad.returncode, 1, bad_combined)
                self.assertIn("docs agent error:", bad_combined)
                self.assertEqual(json.loads(bad_out.read_text(encoding="utf-8")), [])
                self.assertNotIn(fake_key, bad_combined)
        finally:
            for server in (first, other):
                server.shutdown()
                server.server_close()
            for thread in threads:
                thread.join(timeout=5)

    def test_option_injection_rejected(self) -> None:
        _script("check_docs_diff.py")
        _script("ensure_cname.py")
        diff = _run_script(
            "check_docs_diff.py",
            "--base=-bad-ref",
            "--root",
            ROOT,
        )
        self.assertEqual(diff.returncode, 2, diff.stdout + diff.stderr)
        with tempfile.TemporaryDirectory() as directory:
            work_dir = Path(directory)
            repo = work_dir / "repo"
            _init_git_repo(repo)
            _write_text(repo / "index.html", "<html></html>\n")
            _git_commit(repo, "initial")
            branch = _run_script(
                "ensure_cname.py",
                "--repo",
                repo,
                "--domain",
                "docs.getplayback.dev",
                "--branch=-evil",
                "--no-push",
            )
            self.assertEqual(branch.returncode, 2, branch.stdout + branch.stderr)
            remote = _run_script(
                "ensure_cname.py",
                "--repo",
                repo,
                "--domain",
                "docs.getplayback.dev",
                "--remote=-origin",
                "--no-push",
            )
            self.assertEqual(remote.returncode, 2, remote.stdout + remote.stderr)


def _split_toml_top_level(text: str) -> list[str]:
    items: list[str] = []
    start = 0
    in_single = in_double = False
    escaped = False
    depth = 0
    for index, char in enumerate(text):
        if escaped:
            escaped = False
            continue
        if in_double:
            if char == "\\":
                escaped = True
            elif char == '"':
                in_double = False
            continue
        if in_single:
            if char == "'":
                in_single = False
            continue
        if char == '"':
            in_double = True
        elif char == "'":
            in_single = True
        elif char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
        elif char == "," and depth == 0:
            items.append(text[start:index].strip())
            start = index + 1
    tail = text[start:].strip()
    if tail:
        items.append(tail)
    return items


def _strip_toml_comment(line: str) -> str:
    in_single = in_double = False
    escaped = False
    for index, char in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_double:
            if char == "\\":
                escaped = True
            elif char == '"':
                in_double = False
            continue
        if in_single:
            if char == "'":
                in_single = False
            continue
        if char == '"':
            in_double = True
        elif char == "'":
            in_single = True
        elif char == "#":
            return line[:index]
    return line


def _parse_toml_value(text: str) -> Any:
    value = text.strip()
    if value.startswith("[") and value.endswith("]"):
        inner = value[1:-1].strip()
        if not inner:
            return []
        return [_parse_toml_value(item) for item in _split_toml_top_level(inner)]
    if value.startswith("{") and value.endswith("}"):
        inner = value[1:-1].strip()
        result: dict[str, Any] = {}
        if not inner:
            return result
        for item in _split_toml_top_level(inner):
            if "=" not in item:
                continue
            key, _, item_value = item.partition("=")
            result[key.strip().strip("\"'")] = _parse_toml_value(item_value)
        return result
    if value.startswith('"') and value.endswith('"'):
        try:
            return json.loads(value)
        except ValueError:
            return value[1:-1]
    if value.startswith("'") and value.endswith("'"):
        return value[1:-1]
    if value in {"true", "false"}:
        return value == "true"
    if re.fullmatch(r"-?\d+", value):
        return int(value)
    return value


def _parse_toml_fallback(text: str) -> dict:
    parsed: dict[str, Any] = {}
    current = parsed
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        line = _strip_toml_comment(lines[index]).strip()
        index += 1
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            current = parsed
            for part in line[1:-1].strip().split("."):
                current = current.setdefault(part.strip().strip("\"'"), {})
            continue
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        while value.startswith("[") and value.count("[") > value.count("]"):
            if index >= len(lines):
                break
            value += " " + _strip_toml_comment(lines[index]).strip()
            index += 1
        current[key.strip().strip("\"'")] = _parse_toml_value(value)
    return parsed


def _load_pyproject_data(text: str) -> dict:
    try:
        import tomllib
    except ModuleNotFoundError:  # pragma: no cover - Python 3.10
        return _parse_toml_fallback(text)
    return tomllib.loads(text)


if __name__ == "__main__":
    unittest.main()
