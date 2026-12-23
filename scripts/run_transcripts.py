"""Run executable transcript blocks embedded in the documentation.

A transcript is a fenced Markdown block whose info string starts with
``transcript name=<name>``. Commands start with ``$ `` and expected output is
compared line by line after every run. ``--update`` is the only supported way to
write expected output back into a page, so documented output always comes from a
real execution.

With no ``--root`` the runner reads the SDK ``docs-site`` plus a sibling
examples repository's ``docs-site`` when one is present next to the checkout.
The module is also loaded by MkDocs as a hook to remove ``visibility=internal``
transcript blocks from rendered pages.
"""
from __future__ import annotations

import argparse
import difflib
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_TIMEOUT = 120
SERVICE_WAIT_SECONDS = 30
SERVICE_HOST = "127.0.0.1"
DEFAULT_DOCS_DIR = "docs-site"
WILDCARD_LINE = "..."
# The negative lookahead keeps a regex quantifier's closing brace (for example
# `{{re:[0-9a-f]{8}}}`) inside the placeholder instead of ending it early.
RE_PLACEHOLDER = re.compile(r"\{\{re:(.*?)\}\}(?!\})")
EXIT_LINE = re.compile(r"^exit\s+(\d+)$")

REPO_ROOT = Path(__file__).resolve().parents[1]
SIBLING_EXAMPLES_REPOS = ("playback-examples", "agent-playback-examples")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
FENCE_OPEN_RE = re.compile(r"^(?P<indent>[ \t]{0,3})(?P<fence>`{3,}|~{3,})[ \t]*(?P<header>.*)$")
HEREDOC_RE = re.compile(
    r"(?<!<)<<(?P<dash>-?)[ \t]*(?:'(?P<single>[A-Za-z_][A-Za-z0-9_]*)'"
    r'|"(?P<double>[A-Za-z_][A-Za-z0-9_]*)"|(?P<bare>[A-Za-z_][A-Za-z0-9_]*))'
)
SERVICE_POLL_SECONDS = 0.1
PORT_PROBE_SECONDS = 0.3
PORT_RELEASE_SECONDS = 5.0
STOP_TIMEOUT_SECONDS = 5.0
LOG_TAIL_LINES = 20
INFO_FLAGS = frozenset({"name", "visibility", "timeout", "service", "wait_port"})


class BlockError(ValueError):
    """Raised when a transcript fence or body is malformed (exit code 2)."""


class SetupError(RuntimeError):
    """Raised when the runner cannot execute a valid block (exit code 1)."""


@dataclass(frozen=True)
class Command:
    """One shell command and its expected transcript output."""

    text: str
    raw_lines: tuple[str, ...]
    expected: tuple[str, ...]
    expected_exit: int
    explicit_exit: bool


@dataclass(frozen=True)
class TranscriptBlock:
    """A parsed transcript fenced block and its source location."""

    name: str
    visibility: str
    timeout: int
    service: str | None
    wait_port: int | None
    commands: tuple[Command, ...]
    path: Path
    opening_line: int
    closing_line: int
    content_start: int
    content_end: int
    indent: str


@dataclass(frozen=True)
class CommandRun:
    """The captured outcome of one executed transcript command."""

    output: str
    lines: tuple[str, ...]
    exit_code: int
    timed_out: bool


@dataclass(frozen=True)
class BlockRun:
    """The result of running every command in one transcript block."""

    block: TranscriptBlock
    runs: tuple[CommandRun, ...]
    failures: tuple[str, ...]
    service_log: str
    ok: bool
    timed_out: bool


# --------------------------------------------------------------------- parsing


def _line_ending(raw: str) -> tuple[str, str]:
    if raw.endswith("\r\n"):
        return raw[:-2], "\r\n"
    if raw.endswith("\n") or raw.endswith("\r"):
        return raw[:-1], raw[-1]
    return raw, ""


def _dedent_line(line: str, indent: str) -> str:
    if not indent:
        return line
    if line.startswith(indent):
        return line[len(indent):]
    removed = 0
    while removed < len(indent) and removed < len(line) and line[removed] in " \t":
        removed += 1
    return line[removed:]


def _is_closing_fence(line: str, char: str, length: int) -> bool:
    return bool(re.match(r"^[ \t]*" + re.escape(char) + "{" + str(length) + r",}[ \t]*$", line))


def _fence_language(header: str) -> str:
    stripped = header.strip()
    if not stripped:
        return ""
    try:
        tokens = shlex.split(stripped, posix=True)
    except ValueError:
        return stripped.split(None, 1)[0]
    return tokens[0] if tokens else ""


def _parse_info(header: str, where: str) -> dict[str, Any]:
    try:
        tokens = shlex.split(header, posix=True)
    except ValueError as exc:
        raise BlockError(f"{where}: malformed transcript info: {exc}") from exc
    if not tokens or tokens[0] != "transcript":
        raise BlockError(f"{where}: transcript fence must start with 'transcript'")
    flags: dict[str, str] = {}
    for token in tokens[1:]:
        if "=" not in token:
            raise BlockError(f"{where}: transcript flag {token!r} is missing a value")
        key, value = token.split("=", 1)
        if not key:
            raise BlockError(f"{where}: transcript flag has an empty name in {token!r}")
        if key in flags:
            raise BlockError(f"{where}: duplicate transcript flag {key!r}")
        flags[key] = value
    unknown = sorted(set(flags) - INFO_FLAGS)
    if unknown:
        raise BlockError(f"{where}: unknown transcript flag {unknown[0]!r}")
    return _validate_info(flags, where)


def _validate_info(flags: dict[str, str], where: str) -> dict[str, Any]:
    name = flags.get("name", "")
    if not NAME_RE.match(name):
        raise BlockError(f"{where}: transcript name is missing or invalid: {name!r}")
    visibility = flags.get("visibility", "public")
    if visibility not in {"public", "internal"}:
        raise BlockError(f"{where}: invalid visibility {visibility!r}")
    timeout = _parse_int_flag(flags.get("timeout", str(DEFAULT_TIMEOUT)), "timeout", where)
    if timeout <= 0:
        raise BlockError(f"{where}: timeout must be positive")
    service = flags.get("service")
    has_service = "service" in flags
    has_port = "wait_port" in flags
    if has_service != has_port:
        raise BlockError(f"{where}: service and wait_port must appear together")
    if has_service and not service:
        raise BlockError(f"{where}: service command must not be empty")
    wait_port = None
    if has_port:
        wait_port = _parse_int_flag(flags["wait_port"], "wait_port", where)
        if not 1 <= wait_port <= 65535:
            raise BlockError(f"{where}: wait_port must be between 1 and 65535")
    return {
        "name": name,
        "visibility": visibility,
        "timeout": timeout,
        "service": service,
        "wait_port": wait_port,
    }


def _parse_int_flag(value: str, flag: str, where: str) -> int:
    try:
        return int(value)
    except ValueError as exc:
        raise BlockError(f"{where}: {flag} must be an integer, got {value!r}") from exc


def _validate_expected_line(line: str, where: str) -> None:
    if line.rstrip(" \t") == WILDCARD_LINE:
        return
    for match in RE_PLACEHOLDER.finditer(line):
        pattern = match.group(1)
        if not pattern or "\n" in pattern or "\r" in pattern:
            raise BlockError(f"{where}: empty or multi-line regex placeholder in {line!r}")
        try:
            re.compile(pattern)
        except re.error as exc:
            raise BlockError(f"{where}: invalid regex {pattern!r}: {exc}") from exc


def _consume_heredoc(
    body: list[str],
    index: int,
    delimiter: str,
    strip_tabs: bool,
    raw_lines: list[str],
    text_lines: list[str],
    where: str,
) -> int:
    cursor = index + 1
    while cursor < len(body):
        candidate = body[cursor]
        compare = candidate.lstrip("\t") if strip_tabs else candidate
        raw_lines.append(candidate)
        text_lines.append(candidate)
        if compare == delimiter:
            return cursor
        cursor += 1
    raise BlockError(f"{where}: unterminated heredoc with delimiter {delimiter!r}")


def _consume_command(
    body: list[str], index: int, raw_lines: list[str], text_lines: list[str], where: str
) -> int:
    while text_lines[-1].rstrip(" \t").endswith("\\"):
        if index + 1 >= len(body):
            raise BlockError(f"{where}: command continuation has no following line")
        index += 1
        raw_lines.append(body[index])
        text_lines.append(body[index])
    joined = "\n".join(text_lines)
    for match in HEREDOC_RE.finditer(joined):
        delimiter = match.group("single") or match.group("double") or match.group("bare")
        index = _consume_heredoc(
            body, index, delimiter, match.group("dash") == "-", raw_lines, text_lines, where
        )
    return index + 1


def _finish_command(
    raw_lines: list[str],
    text_lines: list[str],
    expected: list[str],
    expected_exit: int,
    explicit_exit: bool,
) -> Command:
    return Command(
        text="\n".join(text_lines),
        raw_lines=tuple(raw_lines),
        expected=tuple(expected),
        expected_exit=expected_exit,
        explicit_exit=explicit_exit,
    )


def _parse_body(body: list[str], where: str) -> tuple[Command, ...]:
    commands: list[Command] = []
    state: dict[str, Any] = {
        "raw": None,
        "text": [],
        "expected": [],
        "exit": 0,
        "explicit": False,
        "after_exit": False,
    }
    index = 0
    while index < len(body):
        line = body[index]
        if line == "$" or line.startswith("$ "):
            if state["raw"] is not None:
                commands.append(_finish_state(state))
            if line == "$" or not line[2:].strip():
                raise BlockError(f"{where}:{index + 1}: transcript command is empty")
            raw_lines = [line]
            text_lines = [line[2:]]
            index = _consume_command(body, index, raw_lines, text_lines, where)
            _start_state(state, raw_lines, text_lines)
            continue
        exit_match = EXIT_LINE.match(line.rstrip(" \t"))
        if exit_match:
            _record_exit(state, exit_match.group(1), where, index + 1)
        else:
            _record_expected_line(state, line, where, index + 1)
        index += 1
    if state["raw"] is not None:
        commands.append(_finish_state(state))
    if not commands:
        raise BlockError(f"{where}: transcript has no commands")
    return tuple(commands)


def _start_state(state: dict[str, Any], raw_lines: list[str], text_lines: list[str]) -> None:
    state.update(
        {
            "raw": raw_lines,
            "text": text_lines,
            "expected": [],
            "exit": 0,
            "explicit": False,
            "after_exit": False,
        }
    )


def _finish_state(state: dict[str, Any]) -> Command:
    return _finish_command(
        state["raw"], state["text"], state["expected"], state["exit"], state["explicit"]
    )


def _record_exit(state: dict[str, Any], digits: str, where: str, line_no: int) -> None:
    if state["raw"] is None:
        raise BlockError(f"{where}:{line_no}: exit line before any command")
    if state["after_exit"]:
        raise BlockError(f"{where}:{line_no}: duplicate or misplaced exit line")
    code = int(digits)
    if code > 255:
        raise BlockError(f"{where}:{line_no}: exit code {code} is outside 0-255")
    state["exit"] = code
    state["explicit"] = True
    state["after_exit"] = True


def _record_expected_line(state: dict[str, Any], line: str, where: str, line_no: int) -> None:
    if state["raw"] is None:
        if line.strip():
            raise BlockError(f"{where}:{line_no}: output line before the first command")
        return
    if state["after_exit"]:
        raise BlockError(f"{where}:{line_no}: content after the exit line")
    _validate_expected_line(line, f"{where}:{line_no}")
    state["expected"].append(line)


def parse_text(text: str, path: Path | str = "<memory>") -> list[TranscriptBlock]:
    """Parse every transcript block in one Markdown document.

    Raises:
        BlockError: When a transcript fence or body is malformed.
    """
    lines = text.splitlines()
    blocks: list[TranscriptBlock] = []
    index = 0
    while index < len(lines):
        opening = FENCE_OPEN_RE.match(lines[index])
        if not opening:
            index += 1
            continue
        fence = opening.group("fence")
        char, length = fence[0], len(fence)
        header = opening.group("header")
        if char == "`" and "`" in header:
            index += 1
            continue
        closing = _find_closing(lines, index + 1, char, length)
        is_transcript = _fence_language(header) == "transcript"
        if not is_transcript:
            if closing is None:
                break
            index = closing + 1
            continue
        if closing is None:
            raise BlockError(f"{path}:{index + 1}: unterminated transcript fence")
        metadata = _parse_info(header, f"{path}:{index + 1}")
        raw_body = lines[index + 1:closing]
        indent = opening.group("indent")
        body = [_dedent_line(line, indent) for line in raw_body]
        block = TranscriptBlock(
            name=metadata["name"],
            visibility=metadata["visibility"],
            timeout=metadata["timeout"],
            service=metadata["service"],
            wait_port=metadata["wait_port"],
            commands=_parse_body(body, f"{path}:{index + 1}"),
            path=Path(path),
            opening_line=index + 1,
            closing_line=closing + 1,
            content_start=index + 1,
            content_end=closing,
            indent=indent,
        )
        blocks.append(block)
        index = closing + 1
    return blocks


def _find_closing(lines: list[str], start: int, char: str, length: int) -> int | None:
    for cursor in range(start, len(lines)):
        if _is_closing_fence(lines[cursor], char, length):
            return cursor
    return None


def _sibling_examples_repo(repo_root: Path) -> Path | None:
    for name in SIBLING_EXAMPLES_REPOS:
        candidate = repo_root.parent / name
        if candidate.is_dir():
            return candidate
    return None


def default_roots(repo_root: Path = REPO_ROOT) -> list[Path]:
    """Return the docs roots read when ``--root`` is not given."""
    roots = [repo_root / DEFAULT_DOCS_DIR]
    examples_root = _sibling_examples_repo(repo_root)
    if examples_root is not None:
        examples_docs = examples_root / DEFAULT_DOCS_DIR
        if examples_docs.is_dir():
            roots.append(examples_docs)
    return roots


def _scan_root(root: Path) -> list[tuple[str, Path, list[TranscriptBlock] | None, str | None]]:
    pages: list[tuple[str, Path, list[TranscriptBlock] | None, str | None]] = []
    for page in sorted(root.rglob("*.md"), key=lambda item: item.as_posix()):
        relative = page.relative_to(root).as_posix()
        try:
            page_blocks = parse_text(page.read_text(encoding="utf-8"), page)
        except BlockError as exc:
            pages.append((relative, page, None, str(exc)))
            continue
        except OSError as exc:
            pages.append((relative, page, None, f"{page}: cannot read page: {exc}"))
            continue
        pages.append((relative, page, page_blocks, None))
    return pages


def _collect_roots(roots: Sequence[Path]) -> tuple[list[TranscriptBlock], list[str]]:
    blocks: list[TranscriptBlock] = []
    errors: list[str] = []
    seen: dict[str, str] = {}
    primary_pages: dict[str, tuple[bool, bool]] = {}
    for root_index, root in enumerate(roots):
        for relative, page, page_blocks, error in _scan_root(root):
            if root_index == 0:
                primary_pages[relative] = (
                    error is None,
                    error is None and bool(page_blocks),
                )
            if error is not None:
                errors.append(error)
                continue
            if root_index > 0:
                primary_state = primary_pages.get(relative)
                if primary_state is not None and primary_state[0] and primary_state[1]:
                    continue
            for block in page_blocks or []:
                if block.name in seen:
                    errors.append(
                        f"{page}:{block.opening_line}: duplicate transcript name {block.name!r} "
                        f"(first defined at {seen[block.name]})"
                    )
                    continue
                seen[block.name] = f"{page}:{block.opening_line}"
                blocks.append(block)
    return blocks, errors


def _collect_blocks(root: Path) -> tuple[list[TranscriptBlock], list[str]]:
    return _collect_roots([root])


def parse_roots(roots: Sequence[Path | str]) -> list[TranscriptBlock]:
    """Parse all Markdown pages under one or more docs roots in order.

    Raises:
        SetupError: When a docs root is missing or not a directory.
        BlockError: When a transcript block is malformed or names are duplicated.
    """
    root_paths = [Path(root) for root in roots]
    if not root_paths:
        raise SetupError("at least one docs root is required")
    for root_path in root_paths:
        if not root_path.is_dir():
            raise SetupError(f"docs root not found or not a directory: {root_path}")
    blocks, errors = _collect_roots(root_paths)
    if errors:
        raise BlockError("\n".join(errors))
    return blocks


def parse_root(root: Path | str) -> list[TranscriptBlock]:
    """Parse all Markdown pages under a docs root in path and line order."""
    return parse_roots([root])


# --------------------------------------------------------------------- matching


def split_output(text: str) -> list[str]:
    """Normalize captured output into compared lines."""
    if not text:
        return []
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return [line.rstrip(" \t") for line in normalized.splitlines()]


def _compile_expected_line(line: str) -> re.Pattern[str]:
    parts: list[str] = []
    position = 0
    for match in RE_PLACEHOLDER.finditer(line):
        parts.append(re.escape(line[position:match.start()]))
        parts.append(f"(?:{match.group(1)})")
        position = match.end()
    parts.append(re.escape(line[position:]))
    return re.compile("".join(parts))


def match_output(expected: Sequence[str], actual: Sequence[str]) -> bool:
    """Return true when actual lines match the expected template sequence."""
    expected_lines = [line.rstrip(" \t") for line in expected]
    actual_lines = [line.rstrip(" \t") for line in actual]
    count_expected = len(expected_lines)
    count_actual = len(actual_lines)
    patterns = [
        None if line == WILDCARD_LINE else _compile_expected_line(line)
        for line in expected_lines
    ]
    matched = [[False] * (count_actual + 1) for _ in range(count_expected + 1)]
    matched[count_expected][count_actual] = True
    for row in range(count_expected - 1, -1, -1):
        pattern = patterns[row]
        if pattern is None:
            for column in range(count_actual, -1, -1):
                matched[row][column] = matched[row + 1][column] or (
                    column < count_actual and matched[row][column + 1]
                )
        else:
            for column in range(count_actual):
                matched[row][column] = bool(pattern.fullmatch(actual_lines[column])) and matched[row + 1][column + 1]
    return matched[0][0]


# ------------------------------------------------------------ MkDocs hook / strip


def strip_internal_blocks(markdown: str) -> str:
    """Remove only internal transcript fences from Markdown before rendering.

    Raises:
        BlockError: When a transcript fence has malformed info or is unclosed.
    """
    raw_lines = markdown.splitlines(keepends=True)
    parsed = [_line_ending(raw) for raw in raw_lines]
    contents = [content for content, _ in parsed]
    kept: list[str] = []
    index = 0
    while index < len(contents):
        opening = FENCE_OPEN_RE.match(contents[index])
        if not opening:
            kept.append(raw_lines[index])
            index += 1
            continue
        fence = opening.group("fence")
        char, length = fence[0], len(fence)
        header = opening.group("header")
        if char == "`" and "`" in header:
            kept.append(raw_lines[index])
            index += 1
            continue
        closing = _find_closing(contents, index + 1, char, length)
        if _fence_language(header) != "transcript":
            end = len(contents) if closing is None else closing + 1
            kept.extend(raw_lines[index:end])
            index = end
            continue
        metadata = _parse_info(header, f"<markdown>:{index + 1}")
        if closing is None:
            raise BlockError(f"<markdown>:{index + 1}: unterminated transcript fence")
        if metadata["visibility"] != "internal":
            kept.extend(raw_lines[index:closing + 1])
        index = closing + 1
    return "".join(kept)


def on_page_markdown(markdown: str, **kwargs: Any) -> str:
    """MkDocs hook entry point that strips internal transcript blocks."""
    return strip_internal_blocks(markdown)


# ----------------------------------------------------------- environment / tools


def _path_is_blocked(candidate: str) -> bool:
    folded = candidate.replace("\\", "/").casefold()
    if "windowsapps" in folded:
        return True
    system_root = os.environ.get("SystemRoot") or os.environ.get("SYSTEMROOT") or r"C:\Windows"
    system32 = os.path.join(system_root, "System32").replace("\\", "/").casefold()
    return system32 in folded


def _windows_git_candidates() -> list[str]:
    candidates: list[str] = []
    for variable, suffix in (
        ("ProgramFiles", ("Git",)),
        ("ProgramFiles(x86)", ("Git",)),
        ("LOCALAPPDATA", ("Programs", "Git")),
    ):
        base = os.environ.get(variable)
        if not base:
            continue
        git_dir = Path(base).joinpath(*suffix)
        candidates.extend(
            [
                str(git_dir / "bin" / "bash.exe"),
                str(git_dir / "usr" / "bin" / "bash.exe"),
            ]
        )
    return candidates


def _resolve_windows_shell() -> str:
    for candidate in _windows_git_candidates():
        if os.path.isfile(candidate):
            return candidate
    found = shutil.which("bash")
    if found and not _path_is_blocked(found):
        return found
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
        if not base:
            continue
        git_dir = Path(base) / "Git"
        for relative in ("bin" / "sh.exe", "usr" / "bin" / "sh.exe"):
            candidate = str(git_dir / relative)
            if os.path.isfile(candidate):
                return candidate
    found_sh = shutil.which("sh")
    if found_sh and not _path_is_blocked(found_sh):
        return found_sh
    raise SetupError("no POSIX shell found: install Git for Windows (bash or sh) or add bash/sh to PATH")


def resolve_shell() -> str:
    """Locate a POSIX-compatible shell, deliberately avoiding the WSL stub."""
    if os.name == "nt":
        return _resolve_windows_shell()
    for candidate in (shutil.which("bash"), "/bin/bash", "/usr/bin/bash"):
        if candidate and os.path.isfile(candidate):
            return candidate
    for candidate in (shutil.which("sh"), "/bin/sh", "/usr/bin/sh"):
        if candidate and os.path.isfile(candidate):
            return candidate
    raise SetupError("no POSIX shell found: install bash or sh")


def resolve_curl() -> str:
    """Locate curl from PATH or known platform install locations."""
    found = shutil.which("curl")
    if found:
        return found
    system_root = os.environ.get("SystemRoot") or os.environ.get("SYSTEMROOT") or r"C:\Windows"
    program_files = os.environ.get("ProgramFiles") or r"C:\Program Files"
    candidates = [
        os.path.join(system_root, "System32", "curl.exe"),
        os.path.join(program_files, "Git", "ucrt64", "bin", "curl.exe"),
        os.path.join(program_files, "Git", "mingw64", "bin", "curl.exe"),
        "/usr/bin/curl",
        "/usr/local/bin/curl",
        "/bin/curl",
    ]
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    raise SetupError("curl not found on PATH or in known install locations")


def _to_shell_path(path: str) -> str:
    if os.name != "nt":
        return path
    match = re.match(r"^([A-Za-z]):[\\/](.*)$", path)
    if not match:
        return path.replace("\\", "/")
    remainder = match.group(2).replace("\\", "/")
    return f"/{match.group(1).lower()}/{remainder}"


def _make_wrapper_executable(target: Path) -> None:
    if os.name == "nt":
        # Windows has no POSIX execute bit; Git Bash runs wrappers via their shebang.
        return
    try:
        os.chmod(target, 0o755)
    except OSError as exc:
        raise SetupError(f"cannot make transcript wrapper executable: {target}: {exc}") from exc


def create_wrappers(bin_dir: Path, python: str, curl: str) -> None:
    """Write shell wrappers so transcript commands always use the checkout under test."""
    python_cmd = shlex.quote(_to_shell_path(python))
    curl_cmd = shlex.quote(_to_shell_path(curl))
    scripts = {
        "python": f'#!/bin/sh\nexec {python_cmd} "$@"\n',
        "playback-eval": f'#!/bin/sh\nexec {python_cmd} -m playback.cli "$@"\n',
        "playback-server": f'#!/bin/sh\nexec {python_cmd} -m playback.server "$@"\n',
        "curl": f'#!/bin/sh\nexec {curl_cmd} "$@"\n',
    }
    for name, content in scripts.items():
        target = bin_dir / name
        target.write_bytes(content.encode("utf-8"))
        _make_wrapper_executable(target)


def _git_path_dirs(shell: str) -> list[str]:
    shell_path = Path(shell)
    git_root: Path | None = None
    if shell_path.parent.name.casefold() == "bin":
        if shell_path.parent.parent.name.casefold() == "usr":
            git_root = shell_path.parent.parent.parent
        else:
            git_root = shell_path.parent.parent
    if git_root is None:
        return []
    directories: list[str] = []
    usr_bin = git_root / "usr" / "bin"
    if usr_bin.is_dir():
        directories.append(str(usr_bin))
    for toolchain in ("ucrt64", "mingw64"):
        candidate = git_root / toolchain / "bin"
        if candidate.is_dir():
            directories.append(str(candidate))
            break
    return directories


def build_env(work_root: Path, bin_dir: Path, shell: str, repo_root: Path) -> dict[str, str]:
    """Build a minimal transcript environment without inheriting caller variables."""
    home_dir = work_root / "home"
    scratch_dir = work_root / "tmp"
    python_path = [str(repo_root)]
    examples_root = _sibling_examples_repo(repo_root)
    if examples_root is not None:
        python_path.append(str(examples_root))
    env: dict[str, str] = {
        "PYTHONPATH": os.pathsep.join(python_path),
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PLAYBACK_ENV_FILE": str(work_root / "no.env"),
    }
    if os.name == "nt":
        system_root = os.environ.get("SystemRoot") or os.environ.get("SYSTEMROOT") or r"C:\Windows"
        path_parts = [str(bin_dir), *_git_path_dirs(shell)]
        path_parts.extend([os.path.join(system_root, "System32"), system_root])
        env.update(
            {
                "PATH": ";".join(path_parts),
                "HOME": _to_shell_path(str(home_dir)),
                "USERPROFILE": str(home_dir),
                "SYSTEMROOT": system_root,
                "TEMP": str(scratch_dir),
                "TMP": str(scratch_dir),
            }
        )
    else:
        env.update(
            {
                "PATH": f"{bin_dir}:/usr/local/bin:/usr/bin:/bin",
                "HOME": str(home_dir),
                "TMPDIR": str(scratch_dir),
                "LANG": "C.UTF-8",
                "LC_ALL": "C.UTF-8",
            }
        )
    return env


# ---------------------------------------------------------- processes / services


def _system_exe(name: str) -> str:
    system_root = os.environ.get("SystemRoot") or os.environ.get("SYSTEMROOT") or r"C:\Windows"
    candidate = Path(system_root) / "System32" / name
    return str(candidate) if candidate.is_file() else name


def _port_open(port: int, timeout: float = PORT_PROBE_SECONDS) -> bool:
    try:
        with socket.create_connection((SERVICE_HOST, port), timeout=timeout):
            return True
    except OSError:
        return False


def _find_port_holder(port: int) -> int | None:
    try:
        if os.name == "nt":
            result = subprocess.run(
                [_system_exe("netstat.exe"), "-ano"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            for line in result.stdout.splitlines():
                parts = line.split()
                if len(parts) >= 5 and parts[3].upper() == "LISTENING" and parts[1].endswith(f":{port}"):
                    if parts[4].isdigit():
                        return int(parts[4])
            return None
        lsof = shutil.which("lsof")
        if lsof:
            result = subprocess.run(
                [lsof, "-t", f"-iTCP:{port}", "-sTCP:LISTEN"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            first = result.stdout.strip().splitlines()
            if first and first[0].isdigit():
                return int(first[0])
        ss = shutil.which("ss")
        if ss:
            result = subprocess.run(
                [ss, "-ltnp"], capture_output=True, text=True, timeout=5, check=False
            )
            for line in result.stdout.splitlines():
                if f":{port} " in line:
                    match = re.search(r"pid=(\d+)", line)
                    if match:
                        return int(match.group(1))
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def _log_tail(log_path: Path) -> str:
    if not log_path.is_file():
        return ""
    try:
        raw = log_path.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return ""
    lines = raw.splitlines()
    return "\n".join(lines[-LOG_TAIL_LINES:])


def _format_log_tail(tail: str) -> str:
    return "\n--- service log ---\n" + (tail if tail else "(empty)")


def _spawn_shell(
    shell: str, command: str, cwd: Path, env: dict[str, str], output_handle: Any
) -> tuple[subprocess.Popen[bytes], int | None]:
    options: dict[str, Any] = {}
    if os.name == "nt":
        options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        options["start_new_session"] = True
    process = subprocess.Popen(
        [shell, "-c", command],
        cwd=str(cwd),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=output_handle,
        stderr=subprocess.STDOUT,
        **options,
    )
    # start_new_session makes the shell its own group leader; capture the pgid now
    # so cleanup still targets the group after the leader has exited.
    group_id = process.pid if os.name != "nt" else None
    return process, group_id


def start_service(
    block: TranscriptBlock, cwd: Path, env: dict[str, str], shell: str, log_path: Path
) -> tuple[Any, subprocess.Popen[bytes], int | None]:
    """Start a transcript's service process with combined output in its log."""
    handle = open(log_path, "wb")
    try:
        process, group_id = _spawn_shell(shell, block.service or "", cwd, env, handle)
    except OSError as exc:
        handle.close()
        raise SetupError(f"service for block '{block.name}' could not start: {exc}") from exc
    return handle, process, group_id


def wait_for_port(
    port: int, process: subprocess.Popen[bytes], log_path: Path, timeout: float, block_name: str
) -> None:
    """Wait until the service accepts connections, failing early if it exits."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        code = process.poll()
        if code is not None:
            tail = _log_tail(log_path)
            raise SetupError(
                f"service for block '{block_name}' exited early with code {code} "
                f"before port {port} opened{_format_log_tail(tail)}"
            )
        if _port_open(port, timeout=0.1):
            return
        time.sleep(SERVICE_POLL_SECONDS)
    code = process.poll()
    if code is not None:
        tail = _log_tail(log_path)
        raise SetupError(
            f"service for block '{block_name}' exited early with code {code} "
            f"before port {port} opened{_format_log_tail(tail)}"
        )
    tail = _log_tail(log_path)
    raise SetupError(
        f"service for block '{block_name}' did not open port {port} within {timeout}s"
        f"{_format_log_tail(tail)}"
    )


def _signal_process_group(group_id: int, sig: int) -> None:
    try:
        os.killpg(group_id, sig)
    except OSError:
        pass


def _terminate_tree(process: subprocess.Popen[bytes], group_id: int | None = None) -> None:
    if os.name == "nt":
        command = [_system_exe("taskkill.exe"), "/PID", str(process.pid), "/T", "/F"]
        try:
            subprocess.run(
                command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False
            )
        except (OSError, subprocess.SubprocessError):
            pass
        if process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass
        try:
            process.wait(timeout=STOP_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            pass
        return
    pgid = group_id if group_id is not None else process.pid
    _signal_process_group(pgid, signal.SIGTERM)
    try:
        process.wait(timeout=STOP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        pass
    # Always SIGKILL the captured group: the leader may have exited on SIGTERM
    # while a child in the group ignored or delayed SIGTERM.
    _signal_process_group(pgid, signal.SIGKILL)
    if process.poll() is None:
        try:
            process.wait(timeout=STOP_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            pass


def stop_service(
    process: subprocess.Popen[bytes] | None,
    handle: Any,
    port: int | None,
    group_id: int | None = None,
) -> None:
    """Stop a service process tree and wait briefly for its port to close."""
    try:
        if process is not None:
            _terminate_tree(process, group_id)
    finally:
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass
    if process is not None and port is not None:
        deadline = time.monotonic() + PORT_RELEASE_SECONDS
        while time.monotonic() < deadline:
            if not _port_open(port, timeout=0.1):
                return
            time.sleep(SERVICE_POLL_SECONDS)


def _ensure_port_free(block: TranscriptBlock) -> None:
    port = block.wait_port
    if port is None:
        return
    if _port_open(port):
        holder = _find_port_holder(port)
        detail = f"holder pid {holder}" if holder is not None else "holder pid unavailable"
        raise SetupError(
            f"service for block '{block.name}': port {port} on {SERVICE_HOST} "
            f"is already in use ({detail})"
        )


# ------------------------------------------------------------- running / updating


def run_command(
    shell: str,
    command: Command,
    cwd: Path,
    env: dict[str, str],
    timeout: float,
    output_path: Path,
) -> CommandRun:
    """Run one command with a timeout and process-tree cleanup."""
    with open(output_path, "wb") as handle:
        try:
            process, group_id = _spawn_shell(shell, command.text, cwd, env, handle)
        except OSError as exc:
            raise SetupError(f"could not run command in shell {shell}: {exc}") from exc
        timed_out = False
        try:
            process.wait(timeout=max(timeout, 0.01))
        except subprocess.TimeoutExpired:
            timed_out = True
            _terminate_tree(process, group_id)
        exit_code = process.returncode if process.returncode is not None else -1
    raw = output_path.read_bytes().decode("utf-8", errors="replace")
    return CommandRun(
        output=raw, lines=tuple(split_output(raw)), exit_code=exit_code, timed_out=timed_out
    )


def _run_commands(
    block: TranscriptBlock, shell: str, cwd: Path, env: dict[str, str], work_root: Path
) -> tuple[CommandRun, ...]:
    deadline = time.monotonic() + block.timeout
    runs: list[CommandRun] = []
    for number, command in enumerate(block.commands, 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            runs.append(CommandRun(output="", lines=(), exit_code=-1, timed_out=True))
            continue
        output_path = work_root / f"command-{number}.out"
        runs.append(run_command(shell, command, cwd, env, remaining, output_path))
    return tuple(runs)


def _compare_runs(block: TranscriptBlock, runs: Sequence[CommandRun]) -> list[str]:
    failures: list[str] = []
    for number, (command, run) in enumerate(zip(block.commands, runs), 1):
        header = f"{block.path}:{block.opening_line}: transcript '{block.name}' command {number}"
        if run.timed_out:
            failures.append(f"{header} timed out after {block.timeout}s; output so far:")
            failures.extend(f"  {line}" for line in run.lines)
        elif run.exit_code != command.expected_exit:
            failures.append(f"{header} exited {run.exit_code}, expected {command.expected_exit}")
        if not match_output(command.expected, run.lines):
            failures.extend(
                difflib.unified_diff(
                    list(command.expected),
                    list(run.lines),
                    fromfile=f"{block.path}:{block.opening_line} command {number} expected",
                    tofile="actual",
                    lineterm="",
                )
            )
    return failures


def run_block(
    block: TranscriptBlock, *, shell: str, curl: str, python_exe: str, repo_root: Path
) -> BlockRun:
    """Execute one transcript block in a fresh isolated temporary workspace."""
    with tempfile.TemporaryDirectory(prefix="playback-transcript-") as directory:
        work_root = Path(directory)
        cwd_dir = work_root / "cwd"
        bin_dir = work_root / "bin"
        for folder in (cwd_dir, work_root / "home", work_root / "tmp", bin_dir):
            folder.mkdir()
        create_wrappers(bin_dir, python_exe, curl)
        env = build_env(work_root, bin_dir, shell, repo_root)
        log_path = work_root / "service.log"
        service_process: subprocess.Popen[bytes] | None = None
        service_group: int | None = None
        service_handle: Any = None
        try:
            if block.service is not None and block.wait_port is not None:
                _ensure_port_free(block)
                service_handle, service_process, service_group = start_service(
                    block, cwd_dir, env, shell, log_path
                )
                wait_for_port(
                    block.wait_port, service_process, log_path, SERVICE_WAIT_SECONDS, block.name
                )
            runs = _run_commands(block, shell, cwd_dir, env, work_root)
            failures = _compare_runs(block, runs)
            service_log = _log_tail(log_path) if log_path.is_file() else ""
            return BlockRun(
                block=block,
                runs=runs,
                failures=tuple(failures),
                service_log=service_log,
                ok=not failures,
                timed_out=any(run.timed_out for run in runs),
            )
        finally:
            stop_service(service_process, service_handle, block.wait_port, service_group)


def _read_source_lines(block: TranscriptBlock) -> list[str]:
    source = Path(block.path).read_bytes().decode("utf-8")
    return source.splitlines(keepends=True)


def _current_body_lines(block: TranscriptBlock) -> list[str]:
    raw_lines = _read_source_lines(block)
    current: list[str] = []
    for raw in raw_lines[block.content_start:block.content_end]:
        content, _ = _line_ending(raw)
        current.append(_dedent_line(content, block.indent))
    return current


def update_block_text(block: TranscriptBlock, runs: Sequence[CommandRun]) -> str | None:
    """Render the expected-output interior for a block; None when unchanged."""
    body_lines: list[str] = []
    for command, run in zip(block.commands, runs):
        if run.timed_out:
            raise SetupError(f"cannot update transcript '{block.name}': a command timed out")
        body_lines.extend(command.raw_lines)
        if match_output(command.expected, run.lines) and run.exit_code == command.expected_exit:
            expected_lines = list(command.expected)
        else:
            expected_lines = list(run.lines)
        for line in expected_lines:
            if line.startswith("$ ") or line == "$" or EXIT_LINE.match(line):
                raise SetupError(
                    f"cannot represent output line {line!r} in transcript '{block.name}'"
                )
        body_lines.extend(expected_lines)
        if not 0 <= run.exit_code <= 255:
            raise SetupError(
                f"cannot represent exit code {run.exit_code} in transcript '{block.name}'"
            )
        if command.explicit_exit or run.exit_code != 0:
            body_lines.append(f"exit {run.exit_code}")
    if body_lines == _current_body_lines(block):
        return None
    return "\n".join(body_lines)


def write_updated_block(block: TranscriptBlock, new_body_lines: list[str]) -> bool:
    """Rewrite only the selected block's interior, preserving all other bytes."""
    path = Path(block.path)
    original_bytes = path.read_bytes()
    original = original_bytes.decode("utf-8")
    raw_lines = original.splitlines(keepends=True)
    opening_raw = raw_lines[block.opening_line - 1]
    _, opening_ending = _line_ending(opening_raw)
    ending = opening_ending or "\n"
    rendered = "".join(block.indent + line + ending for line in new_body_lines)
    updated = (
        "".join(raw_lines[:block.content_start])
        + rendered
        + "".join(raw_lines[block.content_end:])
    )
    updated_bytes = updated.encode("utf-8")
    if updated_bytes == original_bytes:
        return False
    path.write_bytes(updated_bytes)
    return True


# ------------------------------------------------------------------------ CLI


def _run_all(blocks: Sequence[TranscriptBlock], shell: str, curl: str) -> int:
    failed = False
    for block in blocks:
        try:
            block_run = run_block(
                block, shell=shell, curl=curl, python_exe=sys.executable, repo_root=REPO_ROOT
            )
        except SetupError as exc:
            print(f"FAIL {block.name}", file=sys.stderr)
            print(f"error: {exc}", file=sys.stderr)
            failed = True
            continue
        if block_run.ok:
            print(f"ok {block.name}")
            continue
        print(f"FAIL {block.name}", file=sys.stderr)
        for failure in block_run.failures:
            print(failure, file=sys.stderr)
        failed = True
    return 1 if failed else 0


def _run_update(block: TranscriptBlock, shell: str, curl: str) -> int:
    try:
        block_run = run_block(
            block, shell=shell, curl=curl, python_exe=sys.executable, repo_root=REPO_ROOT
        )
    except SetupError as exc:
        print(f"FAIL {block.name}", file=sys.stderr)
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if block_run.timed_out:
        print(f"FAIL {block.name}", file=sys.stderr)
        for failure in block_run.failures:
            print(failure, file=sys.stderr)
        return 1
    try:
        new_text = update_block_text(block, block_run.runs)
    except SetupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if new_text is not None:
        write_updated_block(block, new_text.split("\n"))
    print(f"updated {block.name}")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Run the transcript CLI and return the documented exit code (0, 1 or 2)."""
    parser = argparse.ArgumentParser(
        prog="run_transcripts.py",
        description=(
            "Run and update executable transcript blocks in docs-site "
            "and a sibling examples docs-site."
        ),
    )
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--only", metavar="NAME", help="run one transcript block")
    selection.add_argument("--update", metavar="NAME", help="run one block and rewrite its output")
    selection.add_argument("--list", action="store_true", dest="list_blocks", help="list blocks")
    parser.add_argument(
        "--root",
        action="append",
        default=None,
        help=(
            "docs root (repeatable; default: <repo>/docs-site plus a sibling "
            "examples docs-site when present)"
        ),
    )
    args = parser.parse_args(argv)

    roots = [Path(item) for item in args.root] if args.root else default_roots(REPO_ROOT)
    for root in roots:
        if not root.is_dir():
            print(f"error: docs root not found or not a directory: {root}", file=sys.stderr)
            return 1
    blocks, parse_errors = _collect_roots(roots)
    if parse_errors:
        for message in parse_errors:
            print(message, file=sys.stderr)
        return 2
    if args.list_blocks:
        for block in blocks:
            print(f"{block.name} {block.visibility}")
        return 0
    selected = blocks
    if args.only is not None or args.update is not None:
        wanted = args.only if args.only is not None else args.update
        found = next((block for block in blocks if block.name == wanted), None)
        if found is None:
            print(f"error: unknown transcript {wanted!r}", file=sys.stderr)
            return 2
        selected = [found]
    try:
        shell = resolve_shell()
        curl = resolve_curl()
    except SetupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.update is not None:
        return _run_update(selected[0], shell, curl)
    return _run_all(selected, shell, curl)


if __name__ == "__main__":
    sys.exit(main())
