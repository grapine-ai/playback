"""Acceptance tests for the local Playback documentation site."""
from __future__ import annotations

import hashlib
import re
import unittest
from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from scripts import vendor_fonts

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs-site"
SITE = ROOT / "site"

PAGES = {
    "index.md": "Home",
    "getting-started/install.md": "Install",
    "getting-started/quickstart.md": "Quickstart (5 minutes)",
    "getting-started/walkthrough.md": "Refund-desk walkthrough",
    "concepts/overview.md": "How Playback works",
    "concepts/recording.md": "Recording and fixtures",
    "concepts/replay.md": "Replay",
    "concepts/experiments.md": "Experiments and statistics",
    "concepts/gates.md": "Gates and CI",
    "concepts/datasets.md": "Datasets",
    "concepts/monitors.md": "Monitors and suggestions",
    "guides/instrument-your-agent.md": "Instrument your agent",
    "guides/ci-gating.md": "Gate a pull request in CI",
    "guides/model-providers.md": "Use any OpenAI-compatible model",
    "guides/datasets-from-runs.md": "Build a dataset from real runs",
    "guides/troubleshooting.md": "Troubleshooting",
    "connector/index.md": "Playback Connector",
    "connector/how-it-works.md": "How the connector works",
    "connector/data-we-receive.md": "Data we receive",
    "connector/security.md": "Connector security",
    "reference/configuration.md": "Configuration",
    "reference/wire-protocol.md": "Wire protocol",
    "reference/exit-codes.md": "Exit codes",
    "reference/api/index.md": "Python API",
    "reference/api/tracing.md": "Tracing",
    "reference/api/recording.md": "Recording and replay",
    "reference/api/evals.md": "Experiments",
    "reference/api/server.md": "Local server",
    "reference/api/connector.md": "Connector",
    "about/changelog.md": "Changelog",
    "about/license.md": "License",
    "about/security.md": "Security policy",
    "about/contributing.md": "Contributing",
}


class _AssetParser(HTMLParser):
    """Collect asset URLs without treating page text as an asset."""

    def __init__(self) -> None:
        super().__init__()
        self.urls: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "script" and values.get("src"):
            self.urls.append(values["src"] or "")
        if tag == "link":
            rel = set((values.get("rel") or "").split())
            if rel & {"stylesheet", "icon", "preload", "modulepreload"} and values.get("href"):
                self.urls.append(values["href"] or "")
        if tag in {"img", "iframe", "source"} and values.get("src"):
            self.urls.append(values["src"] or "")


class DocsSite(unittest.TestCase):
    def test_every_listed_page_exists(self) -> None:
        config = (ROOT / "mkdocs.yml").read_text(encoding="utf-8")
        for relative, title in PAGES.items():
            with self.subTest(page=relative):
                page = DOCS / relative
                content = page.read_text(encoding="utf-8")
                self.assertRegex(content, rf"(?m)^title: {re.escape(title)}$")
                self.assertIn(f"# {title}", content)
                self.assertNotIn("<!-- stub -->", content)
                self.assertIn(relative, config)

    def test_schemes_defined(self) -> None:
        css = (DOCS / "assets" / "css" / "extra.css").read_text(encoding="utf-8")
        config = (ROOT / "mkdocs.yml").read_text(encoding="utf-8")
        self.assertIn('data-md-color-scheme="playback-dark"', css)
        self.assertIn('data-md-color-scheme="playback-light"', css)
        palette = re.search(r"(?ms)^theme:\s*\n.*?^  palette:\s*\n((?:^    .*\n|^      .*\n)+)", config)
        self.assertIsNotNone(palette)
        self.assertLess(palette.group(1).find("playback-light"), palette.group(1).find("playback-dark"))

    def test_fonts_are_local(self) -> None:
        self.assertTrue(SITE.is_dir(), f"Built site not found at {SITE}; run `mkdocs build --strict` first")
        fonts = list((SITE / "assets" / "fonts").glob("*.woff2"))
        self.assertTrue(
            fonts,
            f"MkDocs output must contain the self-hosted WOFF2 fonts in {SITE / 'assets' / 'fonts'}; "
            "run `mkdocs build --strict` first",
        )
        css = (DOCS / "assets" / "css" / "fonts.css").read_text(encoding="utf-8")
        urls = re.findall(r"url\(([^)]+)\)", css)
        self.assertTrue(urls)
        self.assertTrue(all(not re.match(r"(?:https?:)?//|/", url.strip(" '\"")) for url in urls))

    def test_no_third_party_assets(self) -> None:
        self.assertTrue(
            SITE.is_dir() and any(SITE.rglob("*.html")),
            f"Built site not found at {SITE}; run `mkdocs build --strict` first",
        )
        for html_path in SITE.rglob("*.html"):
            parser = _AssetParser()
            parser.feed(html_path.read_text(encoding="utf-8"))
            for url in parser.urls:
                with self.subTest(page=html_path.relative_to(SITE), url=url):
                    self.assertFalse(url.startswith(("http://", "https://", "//")), url)
        for css_path in SITE.rglob("*.css"):
            for url in re.findall(r"url\(([^)]+)\)", css_path.read_text(encoding="utf-8")):
                cleaned = url.strip(" '\"")
                with self.subTest(css=css_path.relative_to(SITE), url=cleaned):
                    self.assertFalse(cleaned.startswith(("http://", "https://", "//")), cleaned)

    def test_vendor_fonts_hash(self) -> None:
        with TemporaryDirectory() as directory:
            destination = Path(directory)
            def font_payload(_url: str, family: str) -> bytes:
                return family.encode("ascii")

            with patch.object(vendor_fonts, "_font_from_package", side_effect=font_payload):
                vendor_fonts.vendor(destination)
                first = {path.name: path.read_bytes() for path in destination.iterdir()}
                vendor_fonts.vendor(destination)
                second = {path.name: path.read_bytes() for path in destination.iterdir()}
            self.assertEqual(first, second)
            manifest = destination / "FONTS.sha256"
            for line in manifest.read_text(encoding="utf-8").splitlines():
                digest, filename = line.split(maxsplit=1)
                self.assertEqual(hashlib.sha256((destination / filename).read_bytes()).hexdigest(), digest)
            target = destination / "inter-tight-latin-wght-normal.woff2"
            target.write_bytes(b"altered font")
            with patch.object(vendor_fonts, "_font_from_package", side_effect=font_payload):
                with self.assertRaisesRegex(RuntimeError, "differs"):
                    vendor_fonts.vendor(destination)
            self.assertEqual(target.read_bytes(), b"altered font")
            target.write_bytes(b"inter-tight")
            manifest.write_text(
                manifest.read_text(encoding="utf-8") + "0" * 64 + "  stray.woff2\n",
                encoding="utf-8",
            )
            fonts_before = {path.name: path.read_bytes() for path in destination.glob("*.woff2")}
            with patch.object(vendor_fonts, "_font_from_package", side_effect=font_payload):
                with self.assertRaisesRegex(RuntimeError, "differs"):
                    vendor_fonts.vendor(destination)
            fonts_after = {path.name: path.read_bytes() for path in destination.glob("*.woff2")}
            self.assertEqual(fonts_before, fonts_after)

    def test_requirements_pinned(self) -> None:
        requirements = ROOT / "requirements-docs.txt"
        lines = [line.strip() for line in requirements.read_text(encoding="utf-8").splitlines()]
        packages = [line for line in lines if line and not line.startswith("#")]
        self.assertTrue(packages)
        for package in packages:
            with self.subTest(package=package):
                self.assertRegex(package, r"^[A-Za-z0-9_.-]+(?:\[[A-Za-z0-9_,.-]+\])?==[^\s;]+$")


if __name__ == "__main__":
    unittest.main()
