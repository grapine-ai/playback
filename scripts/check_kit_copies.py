"""Check that shared documentation scripts match docs-kit.json and sibling copies."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

SHA_RE = re.compile(r"^[0-9a-f]{64}$")
SCHEMA = 1


class KitError(Exception):
    """Setup problem that prevents checking the shared script copies."""


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_manifest(path: Path) -> list[dict[str, str]]:
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise KitError(f"cannot read manifest {path}: {error}") from error
    if not isinstance(parsed, dict) or parsed.get("schema") != SCHEMA:
        raise KitError(f"invalid manifest schema: {path}")
    scripts = parsed.get("scripts")
    if not isinstance(scripts, list) or not scripts:
        raise KitError(f"manifest has no scripts: {path}")
    entries: list[dict[str, str]] = []
    for item in scripts:
        if not isinstance(item, dict):
            raise KitError(f"invalid script entry in {path}")
        rel = item.get("path")
        digest = item.get("sha256")
        if not isinstance(rel, str) or not rel or not isinstance(digest, str):
            raise KitError(f"invalid script entry in {path}")
        if not SHA_RE.fullmatch(digest):
            raise KitError(f"invalid sha256 for {rel} in {path}")
        entries.append({"path": rel, "sha256": digest})
    paths = [entry["path"] for entry in entries]
    if paths != sorted(paths) or len(paths) != len(set(paths)):
        raise KitError(f"manifest scripts must be sorted and unique: {path}")
    return entries


def _load_config(root: Path) -> dict:
    path = root / "docs-site" / "docs_config.json"
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise KitError(f"cannot read {path}: {error}") from error
    if not isinstance(parsed, dict):
        raise KitError(f"invalid docs configuration: {path}")
    return parsed


def connector_root(root: Path, config: dict) -> Path:
    for package in config.get("packages", []):
        if not isinstance(package, dict) or package.get("name") != "playback_connector":
            continue
        src = Path(str(package.get("src", "")))
        resolved = src if src.is_absolute() else (root / src).resolve()
        return resolved.parent
    raise KitError("docs_config.json has no playback_connector package")


def check_kit(root: Path, manifest_path: Path) -> tuple[list[str], list[str]]:
    entries = load_manifest(manifest_path)
    config = _load_config(root)
    sibling = connector_root(root, config)
    mismatches: list[str] = []
    notices: list[str] = []
    for entry in entries:
        rel = entry["path"]
        self_path = root / rel
        if not self_path.is_file():
            mismatches.append(f"self mismatch: {rel} (missing)")
        elif _sha256(self_path) != entry["sha256"]:
            mismatches.append(f"self mismatch: {rel}")
        copy_path = sibling / rel
        label = f"{sibling.name}/{rel}"
        if not copy_path.is_file() or _sha256(copy_path) != entry["sha256"]:
            mismatches.append(f"copy mismatch: {label}")
    candidates = (
        root.parent / "playback-examples",
        root.parent / "agent-playback-examples",
    )
    examples = next((path for path in candidates if path.is_dir()), None)
    if examples is None or not all((examples / entry["path"]).is_file() for entry in entries):
        target = examples if examples is not None else candidates[0]
        notices.append(f"NEEDS_EXAMPLES: skipped examples copies ({target})")
    else:
        for entry in entries:
            rel = entry["path"]
            copy_path = examples / rel
            if _sha256(copy_path) != entry["sha256"]:
                mismatches.append(f"copy mismatch: {examples.name}/{rel}")
    return mismatches, notices


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check shared documentation script copies.")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--kit")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    manifest_path = Path(args.kit).resolve() if args.kit else root / "docs-kit.json"
    try:
        mismatches, notices = check_kit(root, manifest_path)
    except KitError as error:
        print(f"check_kit_copies: {error}", file=sys.stderr)
        return 2
    for notice in notices:
        print(notice)
    if mismatches:
        for mismatch in mismatches:
            print(mismatch)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
