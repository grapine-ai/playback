"""Acceptance tests for executable transcripts (spec 24)."""
from __future__ import annotations

import contextlib
import importlib
import io
import json
import os
import re
import shlex
import signal
import socket
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs-site"

ALWAYS_ENV = frozenset(
    {
        "PATH",
        "HOME",
        "PYTHONPATH",
        "PYTHONIOENCODING",
        "PYTHONUTF8",
        "PYTHONDONTWRITEBYTECODE",
        "PLAYBACK_ENV_FILE",
    }
)
POSIX_ENV = frozenset({"TMPDIR", "LANG", "LC_ALL"})
WINDOWS_ENV = frozenset({"USERPROFILE", "SYSTEMROOT", "TEMP", "TMP"})
# Bash/Git Bash adds these shell-generated runtime variables to child processes.
# They never come from the caller's environment: EXEPATH, MSYSTEM and
# PLINK_PROTOCOL are added by Git for Windows' bash wrapper, TERM and WINDIR by
# the MSYS runtime, and the rest by bash itself.
SHELL_RUNTIME_ENV = frozenset(
    {"PWD", "SHLVL", "_", "OLDPWD", "TERM", "WINDIR", "EXEPATH", "MSYSTEM", "PLINK_PROTOCOL"}
)

SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("bearer", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}")),
    (
        "assignment",
        re.compile(
            r"(?i)\b(?:api[_-]?key|token|secret|password|authorization|x-playback-key)"
            r"\b\s*[:=]\s*['\"]?[^\s'\"]{4,}"
        ),
    ),
    ("sk-pk-rk", re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{8,}")),
    ("github-token", re.compile(r"\bgh[pors]_[A-Za-z0-9]{20,}\b")),
    ("aws-key", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    ("slack-token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{8,}")),
    ("pem-private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("playback-project-key", re.compile(r"\bpb_[A-Za-z0-9_-]{16,}\b")),
)

SERVICE_SCRIPT = '''\
import http.server
import os
import pathlib
import sys

port = int(sys.argv[1])
pidfile = pathlib.Path(sys.argv[2])
pidfile.write_text(str(os.getpid()), encoding="utf-8")


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"ok\\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        return


http.server.HTTPServer(("127.0.0.1", port), Handler).serve_forever()
'''

CRASH_SCRIPT = """\
import sys
sys.exit(7)
"""

SLEEP_SCRIPT = """\
import time
time.sleep(60)
"""

HANG_SCRIPT = '''\
import os
import pathlib
import sys
import time

pathlib.Path(sys.argv[1]).write_text(str(os.getpid()), encoding="utf-8")
print("started", flush=True)
time.sleep(60)
'''

GROUP_CLEANUP_SCRIPT = '''\
import pathlib
import subprocess
import sys
import time

pidfile = pathlib.Path(sys.argv[1])
leader_action = sys.argv[2]
child_code = (
    "import os, pathlib, signal, time\\n"
    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\\n"
    f"pathlib.Path({str(pidfile)!r}).write_text(str(os.getpid()), encoding='utf-8')\\n"
    "time.sleep(60)\\n"
)
subprocess.Popen([sys.executable, "-c", child_code])
deadline = time.monotonic() + 5
while time.monotonic() < deadline:
    if pidfile.is_file() and pidfile.read_text(encoding="utf-8").strip().isdigit():
        break
    time.sleep(0.01)
if leader_action == "exit":
    sys.exit(0)
print("started", flush=True)
time.sleep(60)
'''

RECORD_SCRIPT = '''\
import json
import os
import sys

target = sys.argv[1]
payload = {
    "cwd": os.getcwd(),
    "entries": sorted(os.listdir(".")),
    "env": dict(os.environ),
}
with open(target, "w", encoding="utf-8") as handle:
    json.dump(payload, handle)
print("ok")
'''

MARK_SCRIPT = '''\
import pathlib
import sys

pathlib.Path(sys.argv[1]).write_text("marked", encoding="utf-8")
'''


def _load_runner():
    """Import the transcript runner lazily so collection works before it exists."""
    try:
        return importlib.import_module("scripts.run_transcripts")
    except ModuleNotFoundError as exc:
        if exc.name in {"scripts.run_transcripts", "scripts"}:
            raise AssertionError(
                "scripts/run_transcripts.py is not implemented yet (spec 24 transcript runner)"
            ) from exc
        raise


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _fence(info_string: str, *lines: str, char: str = "`", length: int = 3) -> str:
    marker = char * length
    fence_header = f"{marker}{info_string}" if info_string else marker
    if not lines:
        return "\n".join([fence_header, marker])
    return "\n".join([fence_header, *lines, marker])


def _page(*parts: str) -> str:
    return "\n\n".join(part.rstrip("\n") for part in parts) + "\n"


def _run_main(runner, *args: object) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = runner.main([str(arg) for arg in args])
    return int(code), out.getvalue(), err.getvalue()


def _run_main_exit(runner, *args: object) -> tuple[int, str, str]:
    """Like _run_main but accepts argparse SystemExit for invalid flag combinations."""
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = runner.main([str(arg) for arg in args])
    except SystemExit as exc:
        code = exc.code
        if code is None:
            code = 0
        elif not isinstance(code, int):
            code = 1
    return int(code), out.getvalue(), err.getvalue()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _port_open(port: int, timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def _wait_until(predicate, timeout: float = 5.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _pid_alive(pid: int) -> bool:
    """Platform-safe process liveness check (never os.kill on Windows)."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)

    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    stat_path = Path(f"/proc/{int(pid)}/stat")
    if stat_path.is_file():
        try:
            stat_text = stat_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return True
        close = stat_text.rfind(")")
        if close != -1:
            fields = stat_text[close + 1 :].strip().split()
            if fields and fields[0] == "Z":
                return False
    return True


def _wait_pid_dead(pid: int, timeout: float = 5.0) -> bool:
    return _wait_until(lambda: not _pid_alive(pid), timeout=timeout)


def _wait_port_closed(port: int, timeout: float = 5.0) -> bool:
    return _wait_until(lambda: not _port_open(port), timeout=timeout)


def _service_flag(service: str, port: int) -> str:
    if '"' in service:
        raise AssertionError("test service command must not contain double quotes")
    return f'service="{service}" wait_port={port}'


def _service_command(script: Path, *args: str) -> str:
    parts = ["python", shlex.quote(script.as_posix())]
    parts.extend(shlex.quote(str(arg)) for arg in args)
    return " ".join(parts)


def _secret_matches(line: str) -> list[str]:
    return [name for name, pattern in SECRET_PATTERNS if pattern.search(line)]


def _mkdocs_hooks(text: str) -> list[str]:
    lines = text.splitlines()
    hooks: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if not re.match(r"^hooks:\s*(?:#.*)?$", line) and not re.match(r"^hooks:\s*\[", line):
            index += 1
            continue
        inline = line.split(":", 1)[1].strip()
        if inline.startswith("["):
            body = inline.strip("[]")
            hooks.extend(part.strip().strip("'\"") for part in body.split(",") if part.strip())
            index += 1
            continue
        index += 1
        while index < len(lines):
            child = lines[index]
            if not child.strip():
                index += 1
                continue
            if child[0] not in " \t":
                break
            item = child.strip()
            if item.startswith("-"):
                value = item[1:].split("#", 1)[0].strip().strip("'\"")
                if value:
                    hooks.append(value)
            index += 1
    return hooks


def _validate_transcript_refs(runner, docs_root: Path) -> list[str]:
    """Validate cli_extras transcript references and CLI-page blocks both ways."""
    blocks = runner.parse_root(docs_root)
    problems: list[str] = []
    seen: set[str] = set()
    blocks_by_name: dict[str, object] = {}
    for block in blocks:
        if block.name in seen:
            problems.append(f"duplicate transcript name: {block.name!r}")
        seen.add(block.name)
        blocks_by_name[block.name] = block

    extras_path = docs_root / "cli_extras.json"
    extras: dict = {}
    if extras_path.is_file():
        extras = json.loads(extras_path.read_text(encoding="utf-8"))

    referenced: set[str] = set()
    if isinstance(extras, dict):
        for command, entry in sorted(extras.items()):
            if not isinstance(entry, dict):
                continue
            examples = entry.get("examples")
            if not isinstance(examples, list):
                continue
            for index, example in enumerate(examples):
                if not isinstance(example, dict):
                    continue
                name = example.get("transcript")
                if not name:
                    continue
                name = str(name).strip()
                referenced.add(name)
                if name not in blocks_by_name:
                    problems.append(
                        f"cli_extras.json: {command} example {index + 1} "
                        f"references missing transcript {name!r}"
                    )

    docs_resolved = docs_root.resolve()
    for block in blocks:
        block_path = Path(block.path).resolve()
        try:
            relative = block_path.relative_to(docs_resolved)
        except ValueError:
            continue
        parts = relative.parts
        if len(parts) >= 3 and parts[0] == "reference" and parts[1] == "cli":
            if block.name not in referenced:
                problems.append(
                    f"{relative.as_posix()}: transcript {block.name!r} "
                    "has no cli_extras example reference"
                )
    return problems


def _write_ref_fixture(root: Path, *, dangling: str | None = None, orphan: bool = False) -> None:
    _write_text(
        root / "guide.md",
        _page(_fence("transcript name=guide-block", "$ printf 'guide\\n'", "guide")),
    )
    cli_blocks = [_fence("transcript name=page-block", "$ printf 'page\\n'", "page")]
    if orphan:
        cli_blocks.append(_fence("transcript name=orphan-block", "$ printf 'orphan\\n'", "orphan"))
    _write_text(root / "reference" / "cli" / "tool.md", _page(*cli_blocks))
    examples = [
        {"title": "Page example", "command": "tool page", "transcript": "page-block"},
        {"title": "Guide example", "command": "tool guide", "transcript": "guide-block"},
    ]
    if dangling:
        examples.append({"title": "Missing", "command": "tool missing", "transcript": dangling})
    extras = {"tool": {"examples": examples}}
    _write_text(root / "cli_extras.json", json.dumps(extras, indent=2) + "\n")


class Transcripts(unittest.TestCase):
    def test_parse_and_match(self) -> None:
        runner = _load_runner()
        self.assertEqual(runner.DEFAULT_TIMEOUT, 120)
        self.assertEqual(runner.SERVICE_WAIT_SECONDS, 30)

        parse_document = _page(
            "# Parse",
            _fence("transcript name=defaults", "$ printf 'hi\\n'", "hi"),
            _fence(
                "transcript name=explicit visibility=internal timeout=30 "
                'service="run server" wait_port=8080',
                "$ printf 'a\\n'",
                "a",
                "exit 3",
            ),
            _fence(
                "transcript name=bounds timeout=1 visibility=public service=true wait_port=1",
                "$ true",
                "exit 255",
            ),
            _fence(
                "transcript name=high-port service=true wait_port=65535",
                "$ true",
                "exit 0",
            ),
        )
        blocks = runner.parse_text(parse_document)
        self.assertEqual([block.name for block in blocks], ["defaults", "explicit", "bounds", "high-port"])
        self.assertIsInstance(blocks[0], runner.TranscriptBlock)

        default = blocks[0]
        self.assertEqual(default.visibility, "public")
        self.assertEqual(default.timeout, 120)
        self.assertIsNone(default.service)
        self.assertIsNone(default.wait_port)
        self.assertEqual(len(default.commands), 1)
        self.assertEqual(default.commands[0].text, "printf 'hi\\n'")
        self.assertEqual(default.commands[0].expected, ("hi",))
        self.assertEqual(default.commands[0].expected_exit, 0)
        self.assertFalse(default.commands[0].explicit_exit)

        explicit = blocks[1]
        self.assertEqual(explicit.visibility, "internal")
        self.assertEqual(explicit.timeout, 30)
        self.assertEqual(explicit.service, "run server")
        self.assertEqual(explicit.wait_port, 8080)
        self.assertEqual(explicit.commands[0].expected_exit, 3)
        self.assertTrue(explicit.commands[0].explicit_exit)
        self.assertEqual(explicit.commands[0].expected, ("a",))

        bounds = blocks[2]
        self.assertEqual(bounds.timeout, 1)
        self.assertEqual(bounds.visibility, "public")
        self.assertEqual(bounds.service, "true")
        self.assertEqual(bounds.wait_port, 1)
        self.assertEqual(bounds.commands[0].expected_exit, 255)
        self.assertTrue(bounds.commands[0].explicit_exit)

        high_port = blocks[3]
        self.assertEqual(high_port.wait_port, 65535)
        self.assertEqual(high_port.timeout, 120)
        self.assertEqual(high_port.commands[0].expected_exit, 0)
        self.assertTrue(high_port.commands[0].explicit_exit)

        complex_document = _page(
            _fence(
                "transcript name=complex",
                "$ printf '%s\\n' \\",
                "  'continued'",
                "continued",
                "$ cat > notes.txt <<'EOF'",
                "$ not-a-command",
                "exit 7",
                "regular line",
                "EOF",
                "$ python -c \"print(sum(1 for _ in open('notes.txt')))\"",
                "3",
            )
        )
        complex_block = runner.parse_text(complex_document)[0]
        self.assertEqual(len(complex_block.commands), 3)
        continued = complex_block.commands[0]
        self.assertEqual(continued.text, "printf '%s\\n' \\\n  'continued'")
        self.assertEqual(continued.expected, ("continued",))
        self.assertEqual(continued.expected_exit, 0)
        self.assertFalse(continued.explicit_exit)

        heredoc = complex_block.commands[1]
        self.assertIn("<<'EOF'", heredoc.text)
        self.assertIn("$ not-a-command", heredoc.text)
        self.assertIn("exit 7", heredoc.text)
        self.assertTrue(heredoc.text.rstrip().endswith("EOF"))
        self.assertEqual(heredoc.expected, ())
        self.assertEqual(heredoc.expected_exit, 0)
        self.assertFalse(heredoc.explicit_exit)

        counter = complex_block.commands[2]
        self.assertEqual(counter.expected, ("3",))
        self.assertEqual(counter.expected_exit, 0)

        patterns_document = _page(
            _fence(
                "transcript name=patterns",
                "$ true",
                "$ printf 'line\\n'",
                "...",
                "id {{re:[0-9a-f]{8}}} at {{re:[0-9]+}}ms",
                "$ printf 'done\\n'",
                "done",
                "exit 0",
            )
        )
        pattern_block = runner.parse_text(patterns_document)[0]
        self.assertEqual(len(pattern_block.commands), 3)
        self.assertEqual(pattern_block.commands[0].expected, ())
        self.assertEqual(pattern_block.commands[0].expected_exit, 0)
        self.assertFalse(pattern_block.commands[0].explicit_exit)
        self.assertEqual(
            pattern_block.commands[1].expected,
            ("...", "id {{re:[0-9a-f]{8}}} at {{re:[0-9]+}}ms"),
        )
        self.assertEqual(pattern_block.commands[1].expected_exit, 0)
        self.assertFalse(pattern_block.commands[1].explicit_exit)
        self.assertEqual(pattern_block.commands[2].expected, ("done",))
        self.assertEqual(pattern_block.commands[2].expected_exit, 0)
        self.assertTrue(pattern_block.commands[2].explicit_exit)

        malformed_cases = {
            "missing name": _page(_fence("transcript visibility=public", "$ printf 'x\\n'", "x")),
            "unknown flag": _page(_fence("transcript name=bad bogus=1", "$ printf 'x\\n'", "x")),
            "duplicate flag": _page(_fence("transcript name=bad name=other", "$ printf 'x\\n'", "x")),
            "missing flag value": _page(_fence("transcript name=bad timeout", "$ printf 'x\\n'", "x")),
            "invalid visibility": _page(
                _fence("transcript name=bad visibility=secret", "$ printf 'x\\n'", "x")
            ),
            "zero timeout": _page(_fence("transcript name=bad timeout=0", "$ printf 'x\\n'", "x")),
            "negative timeout": _page(_fence("transcript name=bad timeout=-1", "$ printf 'x\\n'", "x")),
            "non-integer timeout": _page(
                _fence("transcript name=bad timeout=abc", "$ printf 'x\\n'", "x")
            ),
            "service without wait_port": _page(
                _fence("transcript name=bad service=\"true\"", "$ true")
            ),
            "wait_port without service": _page(_fence("transcript name=bad wait_port=80", "$ true")),
            "wait_port zero": _page(
                _fence("transcript name=bad service=\"true\" wait_port=0", "$ true")
            ),
            "wait_port too high": _page(
                _fence("transcript name=bad service=\"true\" wait_port=65536", "$ true")
            ),
            "wait_port not integer": _page(
                _fence("transcript name=bad service=\"true\" wait_port=abc", "$ true")
            ),
            "invalid name": _page(_fence("transcript name=-bad", "$ true")),
            "empty command": _page(_fence("transcript name=bad", "$", "exit 0")),
            "no commands": _page(_fence("transcript name=bad")),
            "output before command": _page(_fence("transcript name=bad", "stray output")),
            "exit before command": _page(_fence("transcript name=bad", "exit 0")),
            "unterminated fence": "```transcript name=bad\n$ printf 'x\\n'\nx\n",
            "unterminated heredoc": _page(
                _fence("transcript name=bad", "$ cat <<'EOF'", "body only")
            ),
            "invalid regex": _page(
                _fence("transcript name=bad", "$ printf 'x\\n'", "{{re:[}}")
            ),
            "empty regex": _page(_fence("transcript name=bad", "$ printf 'x\\n'", "{{re:}}")),
            "exit out of range": _page(_fence("transcript name=bad", "$ true", "exit 256")),
            "content after exit": _page(
                _fence("transcript name=bad", "$ true", "exit 0", "stray")
            ),
            "duplicate exit": _page(
                _fence("transcript name=bad", "$ true", "exit 0", "exit 0")
            ),
        }
        for label, document in malformed_cases.items():
            with self.subTest(case=label):
                with self.assertRaises(runner.BlockError):
                    runner.parse_text(document)

        with tempfile.TemporaryDirectory() as directory:
            duplicate_root = Path(directory)
            _write_text(duplicate_root / "a.md", _page(_fence("transcript name=dup", "$ true")))
            _write_text(duplicate_root / "b.md", _page(_fence("transcript name=dup", "$ true")))
            with self.assertRaises(runner.BlockError):
                runner.parse_root(duplicate_root)

        self.assertEqual(runner.split_output(""), [])
        self.assertEqual(runner.split_output("a \t\r\nb\r\n"), ["a", "b"])
        self.assertEqual(runner.split_output("line\n\nlast  "), ["line", "", "last"])
        self.assertEqual(runner.split_output("one\rtwo\r\n"), ["one", "two"])

        self.assertTrue(runner.match_output(("a", "b"), ("a", "b")))
        self.assertTrue(runner.match_output(("a   ", "b\t"), ("a", "b")))
        self.assertFalse(runner.match_output(("a",), ("a", "extra")))
        self.assertFalse(runner.match_output(("a", "b"), ("a",)))
        self.assertFalse(runner.match_output(("a",), ()))
        self.assertTrue(runner.match_output((), ()))
        self.assertTrue(runner.match_output(("...",), ()))
        self.assertTrue(runner.match_output(("...",), ("anything", "at all")))
        self.assertTrue(runner.match_output(("start", "...", "end"), ("start", "end")))
        self.assertTrue(
            runner.match_output(("start", "...", "end"), ("start", "a", "b", "c", "end"))
        )
        self.assertTrue(runner.match_output(("a", "...", "b", "...", "c"), ("a", "b", "c")))
        self.assertTrue(
            runner.match_output(("a", "...", "b", "...", "c"), ("a", "x", "b", "y", "z", "c"))
        )
        self.assertFalse(runner.match_output(("start", "...", "end"), ("start", "end", "tail")))
        self.assertTrue(runner.match_output(("id {{re:[0-9a-f]{8}}} done",), ("id deadbeef done",)))
        self.assertFalse(runner.match_output(("id {{re:[0-9a-f]{8}}} done",), ("id deadbee done",)))
        self.assertFalse(
            runner.match_output(("id {{re:[0-9a-f]{8}}} done",), ("id deadbeef done extra",))
        )
        self.assertTrue(
            runner.match_output(
                ("{{re:[0-9a-f]{8}}} at {{re:[0-9]+}}ms",),
                ("a1b2c3d4 at 12ms",),
            )
        )
        self.assertFalse(
            runner.match_output(("{{re:[0-9a-f]{8}}} at {{re:[0-9]+}}ms",), ("a1b2c3d4 at xms",))
        )
        self.assertTrue(runner.match_output(("version 1.0 (ok)",), ("version 1.0 (ok)",)))
        self.assertFalse(runner.match_output(("version 1.0 (ok)",), ("version 1x0 (ok)",)))
        self.assertFalse(runner.match_output(("start {{re:a.*b}}",), ("start a", "b")))

        demo_lines = [
            "$ cat > greeting.txt <<'EOF'",
            "hello",
            "EOF",
            "$ cat greeting.txt",
            "hello",
            "$ printf '%s\\n' \\",
            "  'continued'",
            "continued",
            "$ printf 'header\\nid 1234abcd\\n'",
            "...",
            "id {{re:[0-9a-f]{8}}}",
            "$ exit 3",
            "exit 3",
        ]
        with tempfile.TemporaryDirectory() as directory:
            temp_root = Path(directory) / "docs"
            temp_root.mkdir()
            page_path = temp_root / "demo.md"
            _write_text(
                page_path,
                _page("# Demo", _fence("transcript name=exec-demo", *demo_lines)),
            )
            code, out, err = _run_main(runner, "--root", temp_root)
            self.assertEqual(code, 0, f"demo transcript failed:\nstdout={out}\nstderr={err}")
            self.assertIn("ok exec-demo", [line.strip() for line in out.splitlines()])
            parsed = runner.parse_root(temp_root)
            self.assertEqual([block.name for block in parsed], ["exec-demo"])
            block = parsed[0]
            self.assertEqual(Path(block.path).resolve(), page_path.resolve())
            self.assertEqual(block.visibility, "public")
            self.assertEqual(len(block.commands), 5)
            self.assertIn("cat > greeting.txt <<'EOF'", block.commands[0].text)
            self.assertEqual(block.commands[0].expected, ())
            self.assertEqual(block.commands[1].text, "cat greeting.txt")
            self.assertEqual(block.commands[1].expected, ("hello",))
            self.assertEqual(block.commands[2].text, "printf '%s\\n' \\\n  'continued'")
            self.assertEqual(block.commands[2].expected, ("continued",))
            self.assertEqual(block.commands[3].expected, ("...", "id {{re:[0-9a-f]{8}}}"))
            self.assertEqual(block.commands[4].text, "exit 3")
            self.assertEqual(block.commands[4].expected_exit, 3)
            self.assertTrue(block.commands[4].explicit_exit)

        with tempfile.TemporaryDirectory() as directory:
            malformed_root = Path(directory)
            _write_text(
                malformed_root / "bad-one.md",
                _page(_fence("transcript name=bad-one bogusone=1", "$ true")),
            )
            _write_text(
                malformed_root / "bad-two.md",
                _page(_fence("transcript name=bad-two bogustwo=1", "$ true")),
            )
            before = {path.name: path.read_bytes() for path in malformed_root.iterdir()}
            code, out, err = _run_main(runner, "--root", malformed_root)
            self.assertEqual(code, 2, f"malformed blocks must return 2\nstdout={out}\nstderr={err}")
            self.assertIn("bogusone", err)
            self.assertIn("bogustwo", err)
            after = {path.name: path.read_bytes() for path in malformed_root.iterdir()}
            self.assertEqual(before, after, "malformed blocks must not rewrite files")

    def test_mismatch_and_update(self) -> None:
        runner = _load_runner()
        page_text = _page(
            "# Update demo",
            "Intro prose before blocks.",
            _fence("text", "plain example block"),
            _fence("transcript name=one", "$ printf 'actual-one\\n'", "wrong-one"),
            "Middle prose stays.",
            _fence("transcript name=two", "$ printf 'actual-two\\n'", "actual-two"),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            page = root / "page.md"
            _write_text(page, page_text)

            code, out, err = _run_main(runner, "--root", root)
            self.assertEqual(code, 1, f"mismatch must fail\nstdout={out}\nstderr={err}")
            self.assertIn("FAIL one", err)
            self.assertIn("---", err)
            self.assertIn("+++", err)
            self.assertIn("@@", err)
            self.assertIn("wrong-one", err)
            self.assertIn("actual-one", err)
            self.assertEqual(sorted(path.name for path in root.iterdir()), ["page.md"])

            update_code, update_out, update_err = _run_main(runner, "--root", root, "--update", "one")
            self.assertEqual(
                update_code, 0, f"--update one failed\nstdout={update_out}\nstderr={update_err}"
            )
            self.assertIn("updated one", update_out)
            new_text = page.read_text(encoding="utf-8")
            self.assertEqual(new_text, page_text.replace("wrong-one", "actual-one", 1))
            self.assertEqual(sorted(path.name for path in root.iterdir()), ["page.md"])

            rerun_code, rerun_out, rerun_err = _run_main(runner, "--root", root)
            self.assertEqual(
                rerun_code, 0, f"updated page must pass\nstdout={rerun_out}\nstderr={rerun_err}"
            )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_text(
                root / "page.md",
                _page(
                    _fence("transcript name=good", "$ printf 'good\\n'", "good"),
                    _fence("transcript name=bad", "$ printf 'real\\n'", "different"),
                ),
            )
            code, out, err = _run_main(runner, "--root", root, "--only", "good")
            self.assertEqual(code, 0, f"--only good failed\nstdout={out}\nstderr={err}")
            lines = [line.strip() for line in out.splitlines() if line.strip()]
            self.assertIn("ok good", lines)
            self.assertFalse(any(line.startswith("FAIL") for line in lines), out)
            self.assertNotIn("bad", out)

            only_missing_code, _, only_missing_err = _run_main(
                runner, "--root", root, "--only", "missing"
            )
            self.assertEqual(only_missing_code, 2)
            self.assertIn("missing", only_missing_err)

            update_missing_code, _, update_missing_err = _run_main(
                runner, "--root", root, "--update", "missing"
            )
            self.assertEqual(update_missing_code, 2)
            self.assertIn("missing", update_missing_err)

            conflict_code, _, _ = _run_main_exit(
                runner, "--root", root, "--only", "good", "--update", "bad"
            )
            self.assertEqual(conflict_code, 2)
            list_conflict_code, _, _ = _run_main_exit(
                runner, "--root", root, "--list", "--only", "good"
            )
            self.assertEqual(list_conflict_code, 2)

        with tempfile.TemporaryDirectory() as directory:
            missing_root = Path(directory) / "does-not-exist"
            code, out, err = _run_main(runner, "--root", missing_root)
            self.assertEqual(code, 1)
            self.assertTrue((out + err).strip())

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wild_text = _page(
                _fence(
                    "transcript name=wild",
                    "$ printf 'id 1234abcd\\n'",
                    "id {{re:[0-9a-f]{8}}}",
                )
            )
            page = root / "wild.md"
            _write_text(page, wild_text)
            code, out, err = _run_main(runner, "--root", root, "--update", "wild")
            self.assertEqual(code, 0, f"--update wild failed\nstdout={out}\nstderr={err}")
            self.assertEqual(page.read_text(encoding="utf-8"), wild_text)
            blocks = runner.parse_root(root)
            self.assertEqual(blocks[0].commands[0].expected, ("id {{re:[0-9a-f]{8}}}",))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_text(
                root / "exit.md",
                _page(_fence("transcript name=exit-wrong", "$ exit 3", "exit 0")),
            )
            code, out, err = _run_main(runner, "--root", root)
            self.assertEqual(code, 1, f"exit mismatch must fail\nstdout={out}\nstderr={err}")
            self.assertRegex(err, r"exited\s+3\b")
            self.assertRegex(err, r"expected\s+0\b")

    def test_service_lifecycle(self) -> None:
        runner = _load_runner()

        # Success scenario with the real port in the command line.
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            support = work / "support"
            support.mkdir()
            docs = work / "docs"
            docs.mkdir()
            script = support / "service.py"
            _write_text(script, SERVICE_SCRIPT)
            port = _free_port()
            pidfile = support / "success.pid"
            service = _service_command(script, str(port), pidfile.as_posix())
            _write_text(
                docs / "service.md",
                _page(
                    _fence(
                        f"transcript name=service-ok {_service_flag(service, port)}",
                        f"$ curl -s http://127.0.0.1:{port}/",
                        "ok",
                        "exit 0",
                    )
                ),
            )
            code, out, err = _run_main(runner, "--root", docs)
            self.assertEqual(code, 0, f"service transcript failed\nstdout={out}\nstderr={err}")
            self.assertIn("ok service-ok", [line.strip() for line in out.splitlines()])
            self.assertTrue(pidfile.is_file(), "service helper did not write its pid file")
            pid = int(pidfile.read_text(encoding="utf-8").strip())
            self.assertTrue(_wait_pid_dead(pid), f"service process {pid} still alive after success")
            self.assertTrue(_wait_port_closed(port), f"port {port} still accepts connections after success")

        # Mismatch still stops the service.
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            support = work / "support"
            support.mkdir()
            docs = work / "docs"
            docs.mkdir()
            script = support / "service.py"
            _write_text(script, SERVICE_SCRIPT)
            port = _free_port()
            pidfile = support / "wrong.pid"
            service = _service_command(script, str(port), pidfile.as_posix())
            _write_text(
                docs / "service.md",
                _page(
                    _fence(
                        f"transcript name=service-bad {_service_flag(service, port)}",
                        f"$ curl -s http://127.0.0.1:{port}/",
                        "not-ok",
                        "exit 0",
                    )
                ),
            )
            code, out, err = _run_main(runner, "--root", docs)
            self.assertEqual(code, 1, f"wrong output must fail\nstdout={out}\nstderr={err}")
            self.assertIn("FAIL service-bad", err)
            self.assertIn("not-ok", err)
            self.assertIn("ok", err)
            self.assertTrue(pidfile.is_file(), "service helper did not write its pid file")
            pid = int(pidfile.read_text(encoding="utf-8").strip())
            self.assertTrue(_wait_pid_dead(pid), f"service process {pid} still alive after mismatch")
            self.assertTrue(_wait_port_closed(port), f"port {port} still accepts connections after mismatch")

        # Hanging command: timeout kills the command, stops the service, --update does not write.
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            support = work / "support"
            support.mkdir()
            docs = work / "docs"
            docs.mkdir()
            script = support / "service.py"
            _write_text(script, SERVICE_SCRIPT)
            hang_script = support / "hang.py"
            _write_text(hang_script, HANG_SCRIPT)
            port = _free_port()
            pidfile = support / "hang.pid"
            command_pidfile = support / "hang-command.pid"
            service = _service_command(script, str(port), pidfile.as_posix())
            hang_command = (
                f"python {shlex.quote(hang_script.as_posix())} "
                f"{shlex.quote(command_pidfile.as_posix())}"
            )
            hang_text = _page(
                _fence(
                    f"transcript name=service-hang timeout=3 {_service_flag(service, port)}",
                    f"$ {hang_command}",
                    "started",
                )
            )
            page = docs / "hang.md"
            _write_text(page, hang_text)
            started = time.monotonic()
            code, out, err = _run_main(runner, "--root", docs)
            elapsed = time.monotonic() - started
            self.assertEqual(code, 1, f"timeout must fail\nstdout={out}\nstderr={err}")
            self.assertLess(elapsed, 25.0, "timeout=3 must finish promptly")
            combined = out + err
            self.assertIn("started", combined, "partial output must be reported on timeout")
            self.assertRegex(combined, r"(?i)tim(e|ed)?\s*out|timeout")
            self.assertTrue(pidfile.is_file(), "service helper did not write its pid file")
            pid = int(pidfile.read_text(encoding="utf-8").strip())
            self.assertTrue(_wait_pid_dead(pid), f"service process {pid} still alive after timeout")
            self.assertTrue(_wait_port_closed(port), f"port {port} still accepts connections after timeout")
            self.assertTrue(command_pidfile.is_file(), "hanging command did not write its pid file")
            command_pid = int(command_pidfile.read_text(encoding="utf-8").strip())
            self.assertTrue(
                _wait_pid_dead(command_pid),
                f"hanging command process {command_pid} still alive after timeout",
            )
            before = page.read_bytes()
            update_code, update_out, update_err = _run_main(
                runner, "--root", docs, "--update", "service-hang"
            )
            self.assertEqual(
                update_code, 1, f"--update after timeout must fail\nstdout={update_out}\nstderr={update_err}"
            )
            self.assertEqual(page.read_bytes(), before, "--update must not write after a timeout")

        # Service that exits immediately fails fast (no 30s wait) with exit code and diagnostics.
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            support = work / "support"
            support.mkdir()
            docs = work / "docs"
            docs.mkdir()
            crash = support / "crash.py"
            _write_text(crash, CRASH_SCRIPT)
            port = _free_port()
            service = _service_command(crash)
            _write_text(
                docs / "crash.md",
                _page(
                    _fence(
                        f"transcript name=service-crash {_service_flag(service, port)}",
                        "$ printf 'never\\n'",
                        "never",
                    )
                ),
            )
            started = time.monotonic()
            code, out, err = _run_main(runner, "--root", docs)
            elapsed = time.monotonic() - started
            self.assertEqual(code, 1, f"crashed service must fail\nstdout={out}\nstderr={err}")
            self.assertLess(elapsed, 10.0, "early service exit must not wait for the 30s port timeout")
            combined = out + err
            self.assertIn("service-crash", combined)
            self.assertRegex(combined, r"(?i)service")
            self.assertIn("7", combined)

        # POSIX: a leader that exits while its child ignores SIGTERM must still have
        # the whole process group killed (both service shutdown and command timeout).
        if os.name != "nt":
            with tempfile.TemporaryDirectory() as directory:
                work = Path(directory)
                support = work / "support"
                support.mkdir()
                docs = work / "docs"
                docs.mkdir()
                script = support / "group_cleanup.py"
                _write_text(script, GROUP_CLEANUP_SCRIPT)
                port = _free_port()
                child_pidfile = support / "service-child.pid"
                service = _service_command(script, child_pidfile.as_posix(), "exit")
                _write_text(
                    docs / "service-group.md",
                    _page(
                        _fence(
                            f"transcript name=service-group {_service_flag(service, port)}",
                            "$ printf 'never\\n'",
                            "never",
                        )
                    ),
                )
                started = time.monotonic()
                code, out, err = _run_main(runner, "--root", docs)
                elapsed = time.monotonic() - started
                self.assertEqual(code, 1, f"service group failure must fail\nstdout={out}\nstderr={err}")
                self.assertLess(elapsed, 10.0, "exited service leader cleanup must be fast")
                self.assertIn("service-group", out + err)
                self.assertTrue(child_pidfile.is_file(), "service child did not write its pid file")
                service_child = int(child_pidfile.read_text(encoding="utf-8").strip())
                try:
                    self.assertTrue(
                        _wait_pid_dead(service_child),
                        f"service child {service_child} survived leader exit cleanup",
                    )
                finally:
                    if _pid_alive(service_child):
                        try:
                            os.kill(service_child, signal.SIGKILL)
                        except OSError:
                            pass

            with tempfile.TemporaryDirectory() as directory:
                work = Path(directory)
                support = work / "support"
                support.mkdir()
                docs = work / "docs"
                docs.mkdir()
                script = support / "group_cleanup.py"
                _write_text(script, GROUP_CLEANUP_SCRIPT)
                command_pidfile = support / "command-child.pid"
                command = (
                    f"python {shlex.quote(script.as_posix())} "
                    f"{shlex.quote(command_pidfile.as_posix())} hold"
                )
                _write_text(
                    docs / "command-group.md",
                    _page(
                        _fence(
                            "transcript name=command-group timeout=3",
                            f"$ {command}",
                            "started",
                        )
                    ),
                )
                started = time.monotonic()
                code, out, err = _run_main(runner, "--root", docs)
                elapsed = time.monotonic() - started
                self.assertEqual(code, 1, f"command timeout must fail\nstdout={out}\nstderr={err}")
                self.assertLess(elapsed, 10.0, "timed-out command group cleanup must be fast")
                self.assertRegex(out + err, r"(?i)tim(e|ed)?\s*out|timeout")
                self.assertTrue(command_pidfile.is_file(), "command child did not write its pid file")
                command_child = int(command_pidfile.read_text(encoding="utf-8").strip())
                try:
                    self.assertTrue(
                        _wait_pid_dead(command_child),
                        f"command child {command_child} survived timeout cleanup",
                    )
                finally:
                    if _pid_alive(command_child):
                        try:
                            os.kill(command_child, signal.SIGKILL)
                        except OSError:
                            pass

        # Port already held by another listener: fail fast and name port and block.
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            support = work / "support"
            support.mkdir()
            docs = work / "docs"
            docs.mkdir()
            sleeper = support / "sleep.py"
            _write_text(sleeper, SLEEP_SCRIPT)
            port = _free_port()
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                listener.bind(("127.0.0.1", port))
                listener.listen(1)
                service = _service_command(sleeper)
                _write_text(
                    docs / "held.md",
                    _page(
                        _fence(
                            f"transcript name=port-held {_service_flag(service, port)}",
                            "$ printf 'ran\\n'",
                            "ran",
                        )
                    ),
                )
                started = time.monotonic()
                code, out, err = _run_main(runner, "--root", docs)
                elapsed = time.monotonic() - started
            finally:
                listener.close()
            self.assertEqual(code, 1, f"held port must fail\nstdout={out}\nstderr={err}")
            self.assertLess(elapsed, 10.0, "held-port failure must be fast")
            combined = out + err
            self.assertIn("port-held", combined)
            self.assertIn(str(port), combined)

    def test_clean_environment(self) -> None:
        runner = _load_runner()
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            support = work / "support"
            support.mkdir()
            record = support / "record.py"
            _write_text(record, RECORD_SCRIPT)
            out_a = support / "a.json"
            out_b = support / "b.json"
            marker_bin = work / "caller-marker-bin"
            marker_bin.mkdir()
            marker_home = work / "caller-marker-home"
            marker_home.mkdir()
            docs = work / "docs"
            docs.mkdir()

            page = docs / "env.md"
            _write_text(
                page,
                _page(
                    _fence(
                        "transcript name=env-a",
                        f"$ python {shlex.quote(record.as_posix())} {shlex.quote(out_a.as_posix())}",
                        "ok",
                        "$ printf 'leftover\\n' > leftover.txt",
                    ),
                    _fence(
                        "transcript name=env-b",
                        f"$ python {shlex.quote(record.as_posix())} {shlex.quote(out_b.as_posix())}",
                        "ok",
                    ),
                ),
            )

            original_path = os.environ.get("PATH", "")
            updates = {
                "PLAYBACK_API_KEY": "sentinel-playback-api-key-9f3a",
                "PLAYBACK_INGEST_URL": "sentinel-ingest-url-9f3a",
                "LLM_API_KEY": "sentinel-llm-key-9f3a",
                "JUDGE_ENABLED": "sentinel-judge-flag-9f3a",
                "CUSTOM_CALLER_VAR": "sentinel-custom-var-9f3a",
                "SECRET_TEST_VAR": "sentinel-secret-test-var-9f3a",
                "HTTP_PROXY": "http://sentinel-proxy-9f3a.invalid:9",
                "HTTPS_PROXY": "http://sentinel-proxy-9f3a.invalid:9",
                "ALL_PROXY": "http://sentinel-proxy-9f3a.invalid:9",
                "NO_PROXY": "sentinel-noproxy-9f3a.invalid",
                "PATH": str(marker_bin) + os.pathsep + original_path,
                "HOME": str(marker_home),
                "USERPROFILE": str(marker_home),
            }
            with patch.dict(os.environ, updates):
                code, out, err = _run_main(runner, "--root", docs)
            self.assertEqual(code, 0, f"env transcripts failed\nstdout={out}\nstderr={err}")

            payload_a = json.loads(out_a.read_text(encoding="utf-8"))
            payload_b = json.loads(out_b.read_text(encoding="utf-8"))
            platform_env = WINDOWS_ENV if os.name == "nt" else POSIX_ENV
            marker_bin_norm = str(marker_bin).replace("\\", "/").casefold()
            marker_home_norm = str(marker_home).replace("\\", "/").casefold()

            for label, payload in (("env-a", payload_a), ("env-b", payload_b)):
                with self.subTest(block=label):
                    env = payload["env"]
                    self.assertEqual(payload["entries"], [], f"{label}: block cwd must start empty")
                    allowed = set(ALWAYS_ENV) | set(platform_env) | set(SHELL_RUNTIME_ENV)
                    unexpected = sorted(set(env) - allowed)
                    self.assertFalse(
                        unexpected,
                        f"{label}: unexpected environment keys: {unexpected}",
                    )
                    for required in sorted(ALWAYS_ENV | platform_env):
                        self.assertIn(required, env, f"{label}: missing environment key {required}")
                    self.assertEqual(env["PYTHONIOENCODING"], "utf-8")
                    self.assertEqual(env["PYTHONUTF8"], "1")
                    self.assertEqual(env["PYTHONDONTWRITEBYTECODE"], "1")
                    if os.name != "nt":
                        self.assertEqual(env["LANG"], "C.UTF-8")
                        self.assertEqual(env["LC_ALL"], "C.UTF-8")

                    pythonpath_entries = [
                        Path(part).resolve()
                        for part in env["PYTHONPATH"].split(os.pathsep)
                        if part
                    ]
                    self.assertIn(
                        ROOT.resolve(),
                        pythonpath_entries,
                        f"{label}: PYTHONPATH must resolve to the SDK repository root",
                    )
                    env_file = Path(env["PLAYBACK_ENV_FILE"])
                    self.assertFalse(env_file.exists(), f"{label}: PLAYBACK_ENV_FILE must not exist")
                    self.assertEqual(env_file.name, "no.env")
                    if os.name != "nt":
                        self.assertEqual(
                            env_file.resolve().parent,
                            Path(payload["cwd"]).resolve().parent,
                            f"{label}: PLAYBACK_ENV_FILE must sit under the block temp root",
                        )

                    self.assertNotIn(
                        marker_bin_norm,
                        env["PATH"].replace("\\", "/").casefold(),
                        f"{label}: caller PATH marker leaked",
                    )
                    self.assertNotIn(
                        marker_home_norm,
                        env["HOME"].replace("\\", "/").casefold(),
                        f"{label}: caller HOME marker leaked",
                    )
                    self.assertNotIn(
                        marker_home_norm,
                        env.get("USERPROFILE", "").replace("\\", "/").casefold(),
                        f"{label}: caller USERPROFILE marker leaked",
                    )
                    for forbidden in (
                        "PLAYBACK_API_KEY",
                        "LLM_API_KEY",
                        "JUDGE_ENABLED",
                        "CUSTOM_CALLER_VAR",
                        "SECRET_TEST_VAR",
                        "HTTP_PROXY",
                        "HTTPS_PROXY",
                        "ALL_PROXY",
                        "NO_PROXY",
                    ):
                        self.assertNotIn(forbidden, env, f"{label}: caller variable {forbidden} leaked")
                    for key, value in env.items():
                        self.assertFalse(
                            key.startswith(("LLM_", "JUDGE_")),
                            f"{label}: unexpected key {key}",
                        )
                        lowered = value.casefold()
                        self.assertNotIn("sentinel-", lowered, f"{label}: sentinel value leaked in {key}")
                        self.assertNotIn(
                            marker_home_norm,
                            value.replace("\\", "/").casefold(),
                            f"{label}: marker path leaked in {key}",
                        )

            self.assertNotEqual(payload_a["cwd"], payload_b["cwd"], "blocks must not share a cwd")
            self.assertFalse(
                Path(payload_a["cwd"]).exists(), "first block temp directory must be removed after run"
            )
            self.assertFalse(
                Path(payload_b["cwd"]).exists(), "second block temp directory must be removed after run"
            )

    def test_internal_blocks_hidden(self) -> None:
        runner = _load_runner()
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            support = work / "support"
            support.mkdir()
            mark = support / "mark.py"
            _write_text(mark, MARK_SCRIPT)
            public_marker = support / "public.marker"
            internal_marker = support / "internal.marker"
            docs = work / "docs"
            docs.mkdir()

            public_body = (
                f"$ python {shlex.quote(mark.as_posix())} {shlex.quote(public_marker.as_posix())}",
                "$ printf 'public-block-output\\n'",
                "public-block-output",
            )
            internal_body = (
                f"$ python {shlex.quote(mark.as_posix())} {shlex.quote(internal_marker.as_posix())}",
                "$ printf 'internal-block-output\\n'",
                "internal-block-output",
            )
            page_text = _page(
                "# Hidden blocks",
                "Intro prose mentions internal as an ordinary word.",
                _fence("transcript name=public-block", *public_body),
                _fence("text", "internal plain text fence"),
                _fence("transcript name=hidden-block visibility=internal", *internal_body),
                "Closing prose about hidden material.",
            )
            _write_text(docs / "page.md", page_text)

            code, out, err = _run_main(runner, "--root", docs, "--list")
            self.assertEqual(code, 0, f"--list failed\nstdout={out}\nstderr={err}")
            listed = [line.strip() for line in out.splitlines() if line.strip()]
            self.assertEqual(listed, ["public-block public", "hidden-block internal"])
            self.assertFalse(public_marker.exists(), "--list must not run commands")
            self.assertFalse(internal_marker.exists(), "--list must not run commands")

            code, out, err = _run_main(runner, "--root", docs)
            self.assertEqual(code, 0, f"transcripts failed\nstdout={out}\nstderr={err}")
            self.assertTrue(public_marker.is_file(), "public block did not run")
            self.assertTrue(internal_marker.is_file(), "internal blocks must still run in CI")
            self.assertEqual(public_marker.read_text(encoding="utf-8"), "marked")
            self.assertEqual(internal_marker.read_text(encoding="utf-8"), "marked")

            stripped = runner.strip_internal_blocks(page_text)
            self.assertNotIn("hidden-block", stripped)
            self.assertNotIn("internal-block-output", stripped)
            self.assertNotIn("visibility=internal", stripped)
            self.assertNotIn(internal_marker.as_posix(), stripped)
            self.assertIn("public-block-output", stripped)
            self.assertIn("```transcript name=public-block", stripped)
            self.assertIn("Intro prose mentions internal as an ordinary word.", stripped)
            self.assertIn("```text\ninternal plain text fence\n```", stripped)
            self.assertIn("Closing prose about hidden material.", stripped)
            self.assertEqual(runner.on_page_markdown(page_text), stripped)
            self.assertEqual(
                runner.on_page_markdown(page_text, page=None, config={}, files=None), stripped
            )

            plain = _page(
                "# Plain",
                "No transcript blocks here, just the word internal.",
                _fence("text", "internal text outside a transcript"),
            )
            self.assertEqual(runner.strip_internal_blocks(plain), plain)

            crlf_page = page_text.replace("\n", "\r\n")
            stripped_crlf = runner.strip_internal_blocks(crlf_page)
            self.assertNotIn("hidden-block", stripped_crlf)
            self.assertIn("public-block-output", stripped_crlf)
            self.assertNotIn(
                "\n",
                stripped_crlf.replace("\r\n", ""),
                "strip_internal_blocks must preserve CRLF line endings",
            )

            malformed = _page(_fence("transcript bogus=1", "$ printf 'x\\n'", "x"))
            with self.assertRaises(runner.BlockError):
                runner.strip_internal_blocks(malformed)

        mkdocs_text = (ROOT / "mkdocs.yml").read_text(encoding="utf-8")
        hooks = _mkdocs_hooks(mkdocs_text)
        self.assertIn(
            "scripts/run_transcripts.py",
            hooks,
            "mkdocs.yml must list scripts/run_transcripts.py under hooks: so internal blocks "
            "are removed from built HTML",
        )

    def test_example_refs_resolve(self) -> None:
        runner = _load_runner()
        real_problems = _validate_transcript_refs(runner, DOCS)
        self.assertFalse(
            real_problems,
            "real docs-site transcript references must resolve:\n" + "\n".join(real_problems),
        )
        blocks = runner.parse_root(DOCS)
        names = [block.name for block in blocks]
        self.assertEqual(
            len(names), len(set(names)), "transcript names under docs-site must be unique"
        )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_ref_fixture(root)
            problems = _validate_transcript_refs(runner, root)
            self.assertFalse(problems, "valid fixture must pass: " + "\n".join(problems))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_ref_fixture(root, dangling="ghost-transcript")
            problems = _validate_transcript_refs(runner, root)
            self.assertTrue(
                problems, "validator must detect a dangling cli_extras transcript reference"
            )
            self.assertTrue(
                any("ghost-transcript" in problem for problem in problems),
                f"problem must name the missing transcript: {problems}",
            )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_ref_fixture(root, orphan=True)
            problems = _validate_transcript_refs(runner, root)
            self.assertTrue(
                problems,
                "validator must detect a CLI page transcript without a cli_extras reference",
            )
            self.assertTrue(
                any("orphan-block" in problem for problem in problems),
                f"problem must name the orphaned transcript: {problems}",
            )

    def test_no_secrets_in_output(self) -> None:
        runner = _load_runner()
        blocks = runner.parse_root(DOCS)
        scanned = 0
        problems: list[str] = []
        for block in blocks:
            for command in block.commands:
                for line in command.expected:
                    scanned += 1
                    matched = _secret_matches(line)
                    if matched:
                        problems.append(
                            f"{block.path}:{block.opening_line} transcript {block.name}: "
                            f"secret-like pattern(s) {', '.join(matched)} in output line: {line!r}"
                        )
        self.assertFalse(
            problems,
            "transcript output must not contain secret-looking values:\n" + "\n".join(problems),
        )
        self.assertGreater(
            scanned,
            0,
            "no transcript expected output lines found under docs-site; "
            "the shipped transcripts must be present",
        )

        positive_samples = {
            "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9": "bearer",
            "api_key=supersecretvalue123": "assignment",
            "sk-live-1234567890abcdef": "sk-pk-rk",
            "ghp_abcdefghijklmnopqrstuvwxyz0123456789": "github-token",
            "AKIAIOSFODNN7EXAMPLE": "aws-key",
            "xoxb-1234567890-abcdefghij": "slack-token",
            "-----BEGIN RSA PRIVATE KEY-----": "pem-private-key",
            "pb_abcdef1234567890abcdef1234": "playback-project-key",
            "x-playback-key: pb_abcdef1234567890abcdef": "playback-project-key",
            "password=hunter2secret": "assignment",
        }
        for sample, expected_name in positive_samples.items():
            with self.subTest(secret=sample):
                matched = _secret_matches(sample)
                self.assertIn(
                    expected_name,
                    matched,
                    f"secret scanner missed {expected_name} in {sample!r} (matched {matched})",
                )

        normal_lines = (
            "Order TS-10007 is shipped.",
            '{"ok": true, "traces": 1}',
            "a1b2c3d4e5f60718293a4b5c6d7e8f90 quickstart.handle 1 1",
            'dataset "demo-set" is now v1 (3 items, hash 0123456789ab)',
            "demo-set  v1  3 items (0 with fixtures)  0123456789ab",
        )
        for line in normal_lines:
            with self.subTest(normal=line):
                self.assertEqual(
                    _secret_matches(line), [], f"false positive on normal output: {line!r}"
                )


if __name__ == "__main__":
    unittest.main()
