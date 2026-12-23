"""Vendor pinned Fontsource WOFF2 files with a checked manifest.

Provenance: the fonts come from Fontsource packages @fontsource/inter-tight 5.3.0
and @fontsource/jetbrains-mono 5.3.1. Both families are distributed under the
SIL Open Font License 1.1 (OFL-1.1).
"""
from __future__ import annotations

import hashlib
import io
import tarfile
import urllib.request
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[1]
DEST = ROOT / "docs-site" / "assets" / "fonts"
DOWNLOAD_TIMEOUT_SECONDS = 30
MAX_FONT_BYTES = 2 * 1024 * 1024
MAX_ARCHIVE_BYTES = 8 * 1024 * 1024
CANDIDATE_SUFFIXES = (
    "latin-wght-normal.woff2",
    "latin-400-normal.woff2",
    "latin-500-normal.woff2",
    "latin-600-normal.woff2",
)


class _Package(NamedTuple):
    url: str
    family: str
    filename: str


PACKAGES = {
    "inter-tight": _Package(
        "https://registry.npmjs.org/@fontsource/inter-tight/-/inter-tight-5.3.0.tgz",
        "inter-tight",
        "inter-tight-latin-wght-normal.woff2",
    ),
    "jetbrains-mono": _Package(
        "https://registry.npmjs.org/@fontsource/jetbrains-mono/-/jetbrains-mono-5.3.1.tgz",
        "jetbrains-mono",
        "jetbrains-mono-latin-wght-normal.woff2",
    ),
}


def _select_member(members: list[tarfile.TarInfo], family: str) -> tarfile.TarInfo:
    by_basename: dict[str, tarfile.TarInfo] = {}
    for member in sorted(members, key=lambda item: item.name):
        if member.isfile():
            basename = member.name.rsplit("/", 1)[-1]
            by_basename.setdefault(basename, member)
    for suffix in CANDIDATE_SUFFIXES:
        chosen = by_basename.get(f"{family}-{suffix}")
        if chosen is not None:
            return chosen
    discovered = sorted(member.name for member in members if member.name.endswith(".woff2"))
    raise RuntimeError(f"No supported latin normal WOFF2 font found in {family}; files: {discovered}")


def _read_member(archive: tarfile.TarFile, chosen: tarfile.TarInfo, family: str) -> bytes:
    extracted = archive.extractfile(chosen)
    if extracted is None:
        raise RuntimeError(f"Could not read {chosen.name} from Fontsource package {family}")
    payload = extracted.read(MAX_FONT_BYTES + 1)
    if len(payload) > MAX_FONT_BYTES:
        raise RuntimeError(f"Font {chosen.name} exceeds {MAX_FONT_BYTES} bytes")
    return payload


def _font_from_package(url: str, family: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "Playback-font-vendor/1"})
    with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:
        archive_bytes = response.read(MAX_ARCHIVE_BYTES + 1)
    if len(archive_bytes) > MAX_ARCHIVE_BYTES:
        raise RuntimeError(f"Font package archive exceeds {MAX_ARCHIVE_BYTES} bytes: {url}")
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as archive:
        chosen = _select_member(archive.getmembers(), family)
        payload = _read_member(archive, chosen, family)
    return payload


def _verified_payloads(destination: Path) -> tuple[list[tuple[Path, bytes]], str]:
    payloads: list[tuple[Path, bytes]] = []
    expected: dict[str, str] = {}
    # Local filenames are canonical and stable even when the package member is weight-suffixed.
    for package in PACKAGES.values():
        payload = _font_from_package(package.url, package.family)
        digest = hashlib.sha256(payload).hexdigest()
        target = destination / package.filename
        if target.exists() and target.read_bytes() != payload:
            raise RuntimeError(f"Existing font differs from pinned Fontsource package: {target}")
        expected[package.filename] = digest
        payloads.append((target, payload))
    manifest_text = "".join(f"{digest}  {name}\n" for name, digest in sorted(expected.items()))
    manifest = destination / "FONTS.sha256"
    if manifest.exists() and manifest.read_text(encoding="utf-8") != manifest_text:
        raise RuntimeError("Existing FONTS.sha256 differs from the pinned Fontsource manifest")
    return payloads, manifest_text


def vendor(destination: Path = DEST) -> None:
    payloads, manifest_text = _verified_payloads(destination)
    destination.mkdir(parents=True, exist_ok=True)
    for target, payload_bytes in payloads:
        if not target.exists() or target.read_bytes() != payload_bytes:
            target.write_bytes(payload_bytes)
    manifest = destination / "FONTS.sha256"
    if not manifest.exists() or manifest.read_text(encoding="utf-8") != manifest_text:
        manifest.write_text(manifest_text, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    vendor()
