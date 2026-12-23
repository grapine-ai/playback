"""Package naming, version, and import-boundary contract tests."""
from __future__ import annotations

import importlib
import re
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
OLD_NAME_RE = re.compile(r"(?<![A-Za-z0-9_-])agent[-_]playback(?![A-Za-z0-9_-])")
EXCLUDED_PATHS = {"CHANGELOG.md", "scripts/check_dist.py"}
EXCLUDED_PREFIXES = ("release/placeholders/",)


def _find_old_names() -> list[str]:
    result = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=REPO_ROOT,
        capture_output=True,
        check=True,
    )
    tracked_files = [
        entry.decode("utf-8", errors="replace")
        for entry in result.stdout.split(b"\x00")
        if entry
    ]

    matches: list[str] = []
    for rel_path in tracked_files:
        if (
            rel_path in EXCLUDED_PATHS
            or rel_path.startswith(EXCLUDED_PREFIXES)
        ):
            continue
        file_path = REPO_ROOT / rel_path
        if not file_path.is_file():
            continue
        raw = file_path.read_bytes()
        if b"\x00" in raw:
            continue
        text = raw.decode("utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), start=1):
            if OLD_NAME_RE.search(line):
                matches.append(f"{rel_path}:{lineno}: {line.strip()}")
    return matches


class NamesTest(unittest.TestCase):
    def test_no_old_package_name(self) -> None:
        matches = _find_old_names()
        if matches:
            self.fail(
                "Old package/distribution name found in tracked files:\n"
                + "\n".join(matches)
            )

    def test_no_old_names(self) -> None:
        matches = _find_old_names()
        if matches:
            self.fail(
                "Old package/distribution name found in tracked files:\n"
                + "\n".join(matches)
            )

    def test_playback_version_is_0_2_0(self) -> None:
        playback = importlib.import_module("playback")
        self.assertEqual(playback.__version__, "0.2.0")

    def test_old_package_import_fails(self) -> None:
        old_pkg = "agent" + "_" + "playback"
        with self.assertRaises(ModuleNotFoundError):
            importlib.import_module(old_pkg)


if __name__ == "__main__":
    unittest.main()
