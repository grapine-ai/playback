"""Check built distributions for files that should not be published."""
from __future__ import annotations

import argparse
import re
import email.parser
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path, PurePosixPath

FORBIDDEN = (
    "agent_playback",
    "agent-playback",
    ".env",
    ".db",
    "db.json",
    "__pycache__",
    "node_modules",
)
MAX_FILE_BYTES = 1_048_576
VERSION = re.search(r'(?m)^version\s*=\s*"([^"]+)"', (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8")).group(1)


def _check_wheel(path: str, package: str, problems: list[str]) -> None:
    try:
        with zipfile.ZipFile(path) as archive:
            members = archive.infolist()
            top_names = {PurePosixPath(member.filename).parts[0] for member in members}
            expected_top = package.replace("-", "_")
            expected_info = f"{expected_top}-{VERSION}.dist-info"
            unexpected = top_names - {expected_top, expected_info}
            for name in sorted(unexpected):
                problems.append(f"Unexpected wheel top-level entry: {name}")
            _check_forbidden((member.filename for member in members), "wheel", problems)
            for member in members:
                if not member.is_dir() and member.file_size >= MAX_FILE_BYTES:
                    problems.append(f"Wheel file is too large: {member.filename}")
            metadata_name = f"{expected_info}/METADATA"
            if metadata_name not in {member.filename for member in members}:
                problems.append(f"Wheel is missing {metadata_name}")
                return
            metadata = email.parser.Parser().parsestr(
                archive.read(metadata_name).decode("utf-8", errors="replace")
            )
            expected_name = package.replace("_", "-").lower()
            if (metadata.get("Name") or "").replace("_", "-").lower() != expected_name:
                problems.append(f"Wheel Name must be {package}")
            if metadata.get("Version") != VERSION:
                problems.append(f"Wheel Version must be {VERSION}")
            if metadata.get("License-Expression") != "Apache-2.0":
                problems.append("Wheel License-Expression must be Apache-2.0")
            if metadata.get("Requires-Python") != ">=3.10":
                problems.append("Wheel Requires-Python must be exactly >=3.10")
    except (OSError, zipfile.BadZipFile, UnicodeError) as exc:
        problems.append(f"Cannot inspect wheel {path}: {exc}")


def _check_forbidden(names, kind: str, problems: list[str]) -> None:
    for name in names:
        for fragment in FORBIDDEN:
            if fragment in name:
                problems.append(f"Forbidden {kind} member: {name}")
                break


def _check_sdist(path: str, problems: list[str]) -> None:
    try:
        with tarfile.open(path, "r:*") as archive:
            members = archive.getmembers()
            _check_forbidden((member.name for member in members), "sdist", problems)
            roots = {PurePosixPath(member.name).parts[0] for member in members}
            root = next(iter(roots)) if len(roots) == 1 else None
            present = {member.name for member in members}
            if root is None:
                problems.append("Sdist must contain exactly one top-level project directory")
                root_files = {
                    PurePosixPath(member.name).name
                    for member in members
                    if len(PurePosixPath(member.name).parts) == 2
                }
            else:
                root_files = {
                    name.rsplit("/", 1)[-1]
                    for name in present
                    if name.startswith(f"{root}/")
                    and len(PurePosixPath(name).parts) == 2
                }
            for required_name in ("LICENSE", "NOTICE"):
                if required_name not in root_files:
                    problems.append(f"Sdist is missing {required_name} at its project root")
            for member in members:
                if member.isfile() and member.size >= MAX_FILE_BYTES:
                    problems.append(f"Sdist file is too large: {member.name}")
    except (OSError, tarfile.TarError) as exc:
        problems.append(f"Cannot inspect sdist {path}: {exc}")


def check(wheel_path: str, sdist_path: str, package: str) -> list[str]:
    """Return distribution problems so unsafe artifacts are not released."""
    problems: list[str] = []
    _check_wheel(wheel_path, package, problems)
    _check_sdist(sdist_path, problems)
    twine = shutil.which("twine")
    if twine:
        try:
            result = subprocess.run(
                [twine, "check", wheel_path, sdist_path],
                capture_output=True,
                text=True,
                check=False,
            )
            if result.returncode:
                details = result.stderr.strip() or result.stdout.strip()
                problems.append(f"twine check failed: {details}")
        except OSError as exc:
            problems.append(f"Cannot run twine check: {exc}")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check wheel and sdist contents")
    parser.add_argument("--wheel", required=True)
    parser.add_argument("--sdist", required=True)
    parser.add_argument("--package", required=True)
    args = parser.parse_args(argv)
    problems = check(args.wheel, args.sdist, args.package)
    if shutil.which("twine") is None:
        print("twine check skipped")
    if problems:
        print("\n".join(problems))
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
