"""Snapshot the public surface and orchestrate documentation sync work."""
from __future__ import annotations

import argparse
import difflib
import importlib
import inspect
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath

SCHEMA = 1
ENV_URL = "DOCS_LLM_URL"
ENV_MODEL = "DOCS_LLM_MODEL"
ENV_API_KEY = "DOCS_LLM_API_KEY"
OUTPUT_ENV = "GITHUB_OUTPUT"
SURFACE_REL = "docs-site/.surface.json"
FAIL_RE = re.compile(r"(?m)^FAIL\s+(\S+)")
FENCE_OPEN_RE = re.compile(
    r"^(?P<indent>[ \t]{0,3})(?P<fence>`{3,}|~{3,})[ \t]*(?P<header>.*)$"
)
TAIL_LINES = 20


class SyncError(Exception):
    """Setup problem that prevents sync work from running."""


def _load_config(root: Path) -> dict:
    path = root / "docs-site" / "docs_config.json"
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise SyncError(f"cannot read {path}: {error}") from error
    if not isinstance(parsed, dict) or not isinstance(parsed.get("packages"), list):
        raise SyncError(f"invalid docs configuration: {path}")
    return parsed


def _add_package_paths(root: Path, config: dict) -> None:
    sys.dont_write_bytecode = True
    for package in reversed(config["packages"]):
        src = Path(str(package.get("src", "")))
        resolved = src if src.is_absolute() else (root / src).resolve()
        parent = str(resolved.parent)
        if parent not in sys.path:
            sys.path.insert(0, parent)


def _export_entry(name: str, obj: object) -> dict:
    if inspect.isclass(obj):
        kind = "class"
    elif callable(obj):
        kind = "function"
    else:
        kind = "other"
    signature = ""
    if kind != "other":
        try:
            signature = str(inspect.signature(obj))
        except (TypeError, ValueError):
            signature = ""
    return {"name": name, "kind": kind, "signature": signature}


def _collect_packages(config: dict) -> list[dict]:
    packages: list[dict] = []
    for package in sorted(config["packages"], key=lambda item: str(item.get("name", ""))):
        module_name = str(package["name"])
        module = importlib.import_module(module_name)
        names = sorted(str(name) for name in getattr(module, "__all__", []))
        exports = [_export_entry(name, getattr(module, name)) for name in names]
        packages.append({"name": module_name, "exports": exports})
    return packages


def _walk_parser(
    path: str,
    parser: argparse.ArgumentParser,
    inherited: frozenset[str],
    result: dict[str, set[str]],
) -> None:
    own = frozenset(
        option for action in parser._actions for option in action.option_strings
    )
    flags = inherited | own
    result.setdefault(path, set()).update(flags)
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        registered = {
            choice.dest: choice.help
            for choice in getattr(action, "_choices_actions", [])
        }
        for name, sub_parser in action.choices.items():
            if registered.get(name) is argparse.SUPPRESS:
                continue
            _walk_parser(f"{path} {name}", sub_parser, frozenset(flags), result)


def _collect_cli(config: dict) -> list[dict]:
    collected: dict[str, set[str]] = {}
    for entry in config.get("cli", []):
        module_name, separator, attribute = str(entry["factory"]).partition(":")
        if not separator or not module_name or not attribute:
            raise SyncError(f"invalid CLI factory: {entry.get('factory')!r}")
        module = importlib.import_module(module_name)
        factory = getattr(module, attribute, None)
        if not callable(factory):
            raise SyncError(f"CLI factory is not callable: {entry.get('factory')!r}")
        parser = factory()
        if not isinstance(parser, argparse.ArgumentParser):
            raise SyncError(f"CLI factory did not return a parser: {entry.get('factory')!r}")
        _walk_parser(str(entry["command"]), parser, frozenset(), collected)
    return [
        {"command": command, "flags": sorted(collected[command])}
        for command in sorted(collected)
    ]


def collect_surface(root: Path, config: dict) -> dict:
    """Collect the deterministic public Python and CLI surface."""
    root = Path(root).resolve()
    _add_package_paths(root, config)
    return {
        "schema": SCHEMA,
        "packages": _collect_packages(config),
        "cli": _collect_cli(config),
    }


def render_surface(surface: dict) -> bytes:
    """Render the surface snapshot as stable UTF-8 JSON bytes."""
    text = json.dumps(surface, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    return text.encode("utf-8")


def _package_map(surface: dict) -> dict[str, dict[str, dict]]:
    result: dict[str, dict[str, dict]] = {}
    for package in surface.get("packages", []):
        exports = {entry["name"]: entry for entry in package.get("exports", [])}
        result[str(package.get("name", ""))] = exports
    return result


def _semantic_surface_diff(old: dict, new: dict) -> list[str]:
    lines: list[str] = []
    old_packages = _package_map(old)
    new_packages = _package_map(new)
    for package in sorted(set(old_packages) | set(new_packages)):
        if package not in old_packages:
            lines.append(f"package {package}: added")
            continue
        if package not in new_packages:
            lines.append(f"package {package}: removed")
            continue
        old_exports = old_packages[package]
        new_exports = new_packages[package]
        for name in sorted(set(old_exports) | set(new_exports)):
            if name not in old_exports:
                entry = new_exports[name]
                lines.append(
                    f"export {package}.{name}: added ({entry.get('kind')}{entry.get('signature')})"
                )
            elif name not in new_exports:
                lines.append(f"export {package}.{name}: removed")
            elif old_exports[name] != new_exports[name]:
                lines.append(
                    f"export {package}.{name}: changed "
                    f"({old_exports[name].get('signature')} -> {new_exports[name].get('signature')})"
                )
    old_cli = {entry["command"]: entry.get("flags", []) for entry in old.get("cli", [])}
    new_cli = {entry["command"]: entry.get("flags", []) for entry in new.get("cli", [])}
    for command in sorted(set(old_cli) | set(new_cli)):
        if command not in old_cli:
            lines.append(f"cli {command}: added")
        elif command not in new_cli:
            lines.append(f"cli {command}: removed")
        elif set(old_cli[command]) != set(new_cli[command]):
            lines.append(
                f"cli {command}: flags {sorted(set(old_cli[command]))} -> "
                f"{sorted(set(new_cli[command]))}"
            )
    return lines


def surface_diff_text(old_text: str, new_text: str) -> str:
    """Return a deterministic description of public surface changes."""
    try:
        old_surface = json.loads(old_text) if old_text.strip() else {}
        new_surface = json.loads(new_text)
        lines = _semantic_surface_diff(old_surface, new_surface)
        if lines:
            return "\n".join(lines) + "\n"
        return ""
    except (json.JSONDecodeError, TypeError, AttributeError):
        diff = difflib.unified_diff(
            old_text.splitlines(),
            new_text.splitlines(),
            fromfile="old surface",
            tofile="new surface",
            lineterm="",
        )
        return "\n".join(diff) + ("\n" if diff else "")


def _scrubbed_env() -> dict[str, str]:
    """Copy the environment without the drafting agent settings."""
    return {
        key: value
        for key, value in os.environ.items()
        if key not in (ENV_URL, ENV_MODEL, ENV_API_KEY)
    }


def _run(
    root: Path,
    command: list[str],
    env: dict[str, str] | None = None,
    timeout: int = 900,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        command,
        cwd=str(root),
        env=env if env is not None else _scrubbed_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _tail(text: str) -> str:
    lines = [line for line in text.splitlines() if line.strip()]
    return "\n".join(lines[-TAIL_LINES:])


def _python(
    root: Path, script: str, *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess:
    return _run(root, [sys.executable, str(root / "scripts" / script), *args], env=env)


def _surface_path(root: Path) -> Path:
    return root / SURFACE_REL


def _read_optional(path: Path) -> bytes:
    if not path.is_file():
        return b""
    return path.read_bytes()


def _deterministic_steps(root: Path) -> tuple[list[tuple[str, bool, str]], bool]:
    results: list[tuple[str, bool, str]] = []
    failed = False
    gen_cli = _python(root, "gen_cli_docs.py")
    results.append(("gen_cli_docs", gen_cli.returncode == 0, _tail(gen_cli.stdout + gen_cli.stderr)))
    if gen_cli.returncode != 0:
        failed = True
    transcripts = _python(root, "run_transcripts.py")
    transcript_ok = transcripts.returncode == 0
    transcript_output = transcripts.stdout + transcripts.stderr
    if transcripts.returncode == 1:
        names = FAIL_RE.findall(transcripts.stderr)
        update_ok = bool(names)
        for name in names:
            updated = _python(root, "run_transcripts.py", "--update", name)
            transcript_output += updated.stdout + updated.stderr
            if updated.returncode != 0:
                update_ok = False
        transcript_ok = update_ok
    elif transcripts.returncode != 0:
        transcript_ok = False
    results.append(("run_transcripts", transcript_ok, _tail(transcript_output)))
    if not transcript_ok:
        failed = True
    gen_llms = _python(root, "gen_llms_txt.py")
    results.append(("gen_llms_txt", gen_llms.returncode == 0, _tail(gen_llms.stdout + gen_llms.stderr)))
    if gen_llms.returncode != 0:
        failed = True
    return results, failed


def _is_transcript_header(header: str) -> bool:
    stripped = header.strip()
    if not stripped:
        return False
    try:
        tokens = shlex.split(stripped, posix=True)
    except ValueError:
        return stripped == "transcript" or stripped.startswith(
            ("transcript ", "transcript\t")
        )
    return bool(tokens) and tokens[0] == "transcript"


def _is_closing_fence(line: str, char: str, length: int) -> bool:
    pattern = r"^[ \t]*" + re.escape(char) + "{" + str(length) + r",}[ \t]*$"
    return bool(re.match(pattern, line))


def _extract_transcript_blocks(text: str) -> tuple[tuple[str, ...], ...]:
    """Return the raw lines of every transcript fence block in a document."""
    lines = text.splitlines()
    blocks: list[tuple[str, ...]] = []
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
        closing = None
        for cursor in range(index + 1, len(lines)):
            if _is_closing_fence(lines[cursor], char, length):
                closing = cursor
                break
        if not _is_transcript_header(header):
            if closing is None:
                break
            index = closing + 1
            continue
        end = closing if closing is not None else len(lines) - 1
        blocks.append(tuple(lines[index : end + 1]))
        index = end + 1
    return tuple(blocks)


def _path_allowed(root: Path, value: object) -> tuple[str | None, str]:
    if not isinstance(value, str) or not value.strip():
        return None, "missing path"
    if "\\" in value or value.startswith("/") or (len(value) > 1 and value[1] == ":"):
        return None, "path is not relative POSIX"
    pure = PurePosixPath(value)
    if ".." in pure.parts:
        return None, "path escapes root"
    try:
        relative = (root.resolve() / pure).resolve().relative_to(root.resolve()).as_posix()
    except (ValueError, OSError):
        return None, "path escapes root"
    if relative in {"mkdocs.yml", "CHANGELOG.md"}:
        return relative, ""
    if relative.startswith("docs-site/") or relative.endswith(".py"):
        return relative, ""
    return None, "path is not allowed"


def _apply_agent_edits(
    root: Path, edits: object
) -> tuple[list[dict[str, str]], dict[str, bytes], list[dict[str, str]]]:
    accepted: list[dict[str, str]] = []
    rejected: list[dict[str, str]] = []
    originals: dict[str, bytes] = {}
    texts: dict[str, str] = {}
    if not isinstance(edits, list):
        return accepted, originals, rejected
    for edit in edits:
        if not isinstance(edit, dict):
            continue
        rel, reason = _path_allowed(root, edit.get("path"))
        if rel is None or reason:
            continue
        old = edit.get("old")
        new = edit.get("new")
        if not isinstance(old, str) or not isinstance(new, str) or not old or old == new:
            continue
        path = root.resolve() / rel
        if not path.is_file():
            continue
        if rel not in texts:
            raw = path.read_bytes()
            try:
                texts[rel] = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            originals[rel] = raw
        current = texts[rel]
        if current.count(old) != 1:
            continue
        candidate = current.replace(old, new, 1)
        if _extract_transcript_blocks(candidate) != _extract_transcript_blocks(current):
            rejected.append(
                {
                    "path": rel,
                    "old": old,
                    "new": new,
                    "reason": f"transcript edit rejected: {rel}: transcript blocks changed",
                }
            )
            continue
        texts[rel] = candidate
        accepted.append({"path": rel, "old": old, "new": new})
    for rel, text in texts.items():
        encoded = text.encode("utf-8")
        if encoded != originals[rel]:
            (root.resolve() / rel).write_bytes(encoded)
    return accepted, originals, rejected


def _restore_originals(root: Path, originals: dict[str, bytes]) -> None:
    for rel, raw in originals.items():
        (root.resolve() / rel).write_bytes(raw)


def _agent_settings() -> tuple[str, str, str] | None:
    values = (
        os.environ.get(ENV_URL, "").strip(),
        os.environ.get(ENV_MODEL, "").strip(),
        os.environ.get(ENV_API_KEY, "").strip(),
    )
    if not all(values):
        return None
    return values


def _run_agent(
    root: Path, surface_diff: str, surface_diff_arg: str | None
) -> dict:
    state: dict = {
        "status": "not needed",
        "applied": [],
        "suggestions": [],
        "rejected": [],
        "guard_failed": False,
        "detail": "",
    }
    with tempfile.TemporaryDirectory(prefix="docs-sync-") as directory:
        if surface_diff_arg:
            diff_file = Path(surface_diff_arg)
        else:
            diff_file = Path(directory) / "surface.diff"
            diff_file.parent.mkdir(parents=True, exist_ok=True)
            diff_file.write_bytes(surface_diff.encode("utf-8"))
        out_file = Path(directory) / "edits.json"
        agent = _python(
            root,
            "docs_agent.py",
            "--surface-diff",
            str(diff_file),
            "--out",
            str(out_file),
            "--root",
            str(root),
            env=os.environ.copy(),
        )
        if agent.returncode != 0:
            state["status"] = "failed"
            state["detail"] = _tail(agent.stdout + agent.stderr)
            return state
        try:
            edits = json.loads(out_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            state["status"] = "failed"
            state["detail"] = "agent output unreadable"
            return state
        accepted, originals, rejected = _apply_agent_edits(root, edits)
        if rejected:
            state["rejected"] = rejected
            state["guard_failed"] = True
        if not accepted:
            state["status"] = "rejected transcript edits" if rejected else "applied 0"
            return state
        guard = _python(root, "check_docs_diff.py", "--base", "HEAD", "--root", str(root))
        if guard.returncode != 0:
            _restore_originals(root, originals)
            state["guard_failed"] = True
            state["status"] = "suggestions only"
            state["suggestions"] = accepted
            state["detail"] = _tail(guard.stdout + guard.stderr)
            return state
        state["status"] = f"applied {len(accepted)}"
        state["applied"] = accepted
        if rejected:
            state["status"] += f"; rejected {len(rejected)}"
        return state


def _run_gates(root: Path) -> list[tuple[str, bool, str]]:
    gates: list[tuple[str, list[str]]] = [
        ("check_docstrings", [sys.executable, str(root / "scripts" / "check_docstrings.py")]),
        ("gen_cli_docs --check", [sys.executable, str(root / "scripts" / "gen_cli_docs.py"), "--check"]),
        ("check_env_docs", [sys.executable, str(root / "scripts" / "check_env_docs.py")]),
        ("gen_llms_txt --check", [sys.executable, str(root / "scripts" / "gen_llms_txt.py"), "--check"]),
        ("run_transcripts", [sys.executable, str(root / "scripts" / "run_transcripts.py")]),
        ("check_contrast", [sys.executable, str(root / "scripts" / "check_contrast.py")]),
        ("check_kit_copies", [sys.executable, str(root / "scripts" / "check_kit_copies.py")]),
        ("mkdocs build --strict", [sys.executable, "-m", "mkdocs", "build", "--strict"]),
        ("check_pages --require-site", [sys.executable, str(root / "scripts" / "check_pages.py"), "--require-site"]),
    ]
    results: list[tuple[str, bool, str]] = []
    for name, command in gates:
        try:
            completed = _run(root, command)
            ok = completed.returncode == 0
            output = _tail(completed.stdout + completed.stderr)
        except (OSError, subprocess.TimeoutExpired) as error:
            ok = False
            output = error.__class__.__name__
        results.append((name, ok, output))
    return results


def _changed_files(root: Path) -> list[str]:
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain"],
            env=_scrubbed_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ["git status unavailable"]
    if completed.returncode != 0:
        return ["git status unavailable"]
    return [line for line in completed.stdout.splitlines() if line.strip()]


def _render_report(
    changed: list[str],
    surface_changed: bool,
    surface_diff: str,
    agent_state: dict,
    deterministic: list[tuple[str, bool, str]],
    gates: list[tuple[str, bool, str]],
) -> str:
    lines = ["## docs-sync report", "", "### Changed files", ""]
    if changed:
        lines.extend(f"- `{line}`" for line in changed)
    else:
        lines.append("- none")
    lines.extend(["", "### Public surface", ""])
    lines.append(f"Surface changed: {'yes' if surface_changed else 'no'}")
    if surface_changed and surface_diff.strip():
        lines.extend(["", "```text", surface_diff.strip(), "```"])
    lines.extend(["", "### Drafting agent", ""])
    lines.append(f"Status: {agent_state['status']}")
    if agent_state.get("detail"):
        lines.extend(["", "```text", str(agent_state["detail"]).strip(), "```"])
    if agent_state.get("applied"):
        lines.append("")
        lines.append("Applied edits:")
        for edit in agent_state["applied"]:
            lines.append(f"- `{edit['path']}`")
    if agent_state.get("suggestions"):
        lines.append("")
        lines.append("Suggestions (not applied):")
        for edit in agent_state["suggestions"]:
            lines.append(f"- `{edit['path']}`: `{edit['old']}` -> `{edit['new']}`")
    if agent_state.get("rejected"):
        lines.append("")
        lines.append("Rejected edits:")
        for edit in agent_state["rejected"]:
            lines.append(f"- {edit.get('reason', 'rejected')}")
    if surface_changed and agent_state["status"] == "skipped":
        lines.extend(["", "Needs a person: the public surface changed and the agent settings are not all set."])
    lines.extend(["", "### Deterministic steps", ""])
    for name, ok, output in deterministic:
        lines.append(f"- {name}: {'PASS' if ok else 'FAIL'}")
        if not ok and output:
            lines.extend(["", "```text", output, "```"])
    lines.extend(["", "### Gates", "", "| Gate | Result |", "| --- | --- |"])
    for name, ok, _ in gates:
        lines.append(f"| {name} | {'PASS' if ok else 'FAIL'} |")
    if not changed and not surface_changed:
        lines.extend(["", "Nothing to do."])
    lines.extend(
        [
            "",
            "If this pull request was opened with `GITHUB_TOKEN`, run `docs-check` manually "
            "or push an empty commit so the check runs on the pull request.",
        ]
    )
    return "\n".join(lines) + "\n"


def _write_github_output(draft: bool) -> None:
    output_path = os.environ.get(OUTPUT_ENV, "")
    if not output_path:
        return
    try:
        with open(output_path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(f"draft={'true' if draft else 'false'}\n")
    except OSError as error:
        print(
            f"docs_sync: cannot write GITHUB_OUTPUT: {error.__class__.__name__}",
            file=sys.stderr,
        )


def _run_sync(root: Path, config: dict, args: argparse.Namespace) -> int:
    deterministic, deterministic_failed = _deterministic_steps(root)
    surface = collect_surface(root, config)
    new_bytes = render_surface(surface)
    surface_path = _surface_path(root)
    old_bytes = _read_optional(surface_path)
    old_text = old_bytes.decode("utf-8", errors="replace")
    new_text = new_bytes.decode("utf-8")
    surface_changed = old_bytes != new_bytes
    surface_diff = surface_diff_text(old_text, new_text) if surface_changed else ""
    try:
        surface_path.parent.mkdir(parents=True, exist_ok=True)
        surface_path.write_bytes(new_bytes)
        if args.surface_diff:
            diff_path = Path(args.surface_diff)
            diff_path.parent.mkdir(parents=True, exist_ok=True)
            diff_path.write_bytes(surface_diff.encode("utf-8"))
    except OSError as error:
        raise SyncError(f"cannot write surface snapshot: {error}") from error
    agent_state: dict = {
        "status": "not needed",
        "applied": [],
        "suggestions": [],
        "rejected": [],
        "guard_failed": False,
        "detail": "",
    }
    if surface_changed:
        if _agent_settings() is None:
            agent_state["status"] = "skipped"
            missing = [
                key
                for key in (ENV_URL, ENV_MODEL, ENV_API_KEY)
                if not os.environ.get(key, "").strip()
            ]
            agent_state["detail"] = "missing settings: " + ", ".join(missing)
        else:
            agent_state = _run_agent(root, surface_diff, args.surface_diff)
    gates = _run_gates(root)
    any_gate_failed = any(not ok for _, ok, _ in gates)
    draft = (
        deterministic_failed
        or any_gate_failed
        or bool(agent_state.get("guard_failed"))
    )
    report = _render_report(
        _changed_files(root), surface_changed, surface_diff, agent_state, deterministic, gates
    )
    try:
        if args.report:
            report_path = Path(args.report)
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_bytes(report.encode("utf-8"))
        else:
            print(report, end="")
    except OSError as error:
        raise SyncError(f"cannot write report: {error}") from error
    print(f"draft={'true' if draft else 'false'}")
    _write_github_output(draft)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Snapshot and sync Playback documentation.")
    parser.add_argument(
        "command", nargs="?", choices=("snapshot", "diff", "run"), default="run"
    )
    parser.add_argument("--report")
    parser.add_argument("--surface-diff")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[1]))
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    try:
        config = _load_config(root)
        if args.command == "snapshot":
            surface = collect_surface(root, config)
            payload = render_surface(surface)
            surface_path = _surface_path(root)
            surface_path.parent.mkdir(parents=True, exist_ok=True)
            surface_path.write_bytes(payload)
            print(str(surface_path))
            return 0
        if args.command == "diff":
            surface = collect_surface(root, config)
            payload = render_surface(surface)
            old_bytes = _read_optional(_surface_path(root))
            old_text = old_bytes.decode("utf-8", errors="replace")
            new_text = payload.decode("utf-8")
            diff_text = surface_diff_text(old_text, new_text) if old_bytes != payload else ""
            if args.surface_diff:
                diff_path = Path(args.surface_diff)
                diff_path.parent.mkdir(parents=True, exist_ok=True)
                diff_path.write_bytes(diff_text.encode("utf-8"))
            if old_bytes != payload:
                if diff_text:
                    print(diff_text, end="")
                return 1
            print("docs_sync: surface current")
            return 0
        return _run_sync(root, config, args)
    except (
        SyncError,
        OSError,
        subprocess.TimeoutExpired,
        ImportError,
        KeyError,
        TypeError,
        ValueError,
    ) as error:
        print(f"docs_sync: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
