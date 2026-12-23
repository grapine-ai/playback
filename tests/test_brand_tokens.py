"""Drift test: dashboard and docs share the site's brand colours, fonts and theme default."""
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
PURPLES = ("#B39DFF", "#6A46D9", "#6E54D6", "#C3B1FF")
LIGHT = {"bg": "#F7F7F4", "text": "#0E1013", "accent": "#067780", "rec": "#C8402C", "ok": "#0A7A50",
         "bad": "#C42235", "live": "#1F6FD1", "warn": "#9A6200"}
DARK = {"bg": "#0A0B0D", "text": "#E9EBEE", "accent": "#2DD4D8", "rec": "#FF6B57", "ok": "#3DDC97",
        "bad": "#FF6170", "live": "#6CB4FF", "warn": "#F5B94A"}


def read(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


class BrandTokens(unittest.TestCase):
    def test_no_purple(self):
        for rel in ("playback/server/ui.html", "docs-site/assets/css/extra.css", "docs-site/assets/diagrams/loop.svg"):
            text = read(rel).upper()
            for p in PURPLES:
                self.assertNotIn(p, text, f"{rel} still uses {p}")

    def test_dashboard_matches_brand(self):
        ui = read("playback/server/ui.html")
        for name, value in LIGHT.items():   # light: the :root block only
            self.assertEqual(len(re.findall(rf"--{name}:\s*{re.escape(value)}", ui)), 1, f"light --{name}")
        for name, value in DARK.items():    # dark: the explicit block and the media block
            self.assertEqual(len(re.findall(rf"--{name}:\s*{re.escape(value)}", ui)), 2, f"dark --{name}")

    def test_dashboard_light_first(self):
        ui = read("playback/server/ui.html")
        self.assertIn('prefers-color-scheme: dark', ui)
        self.assertNotIn('prefers-color-scheme: light', ui)

    def test_dashboard_fonts(self):
        ui = read("playback/server/ui.html")
        self.assertIn('"Inter Tight"', ui)
        self.assertIn('"JetBrains Mono"', ui)
        for f in ("inter-tight-latin-wght-normal.woff2", "jetbrains-mono-latin-wght-normal.woff2", "OFL.txt"):
            self.assertTrue((ROOT / "playback/server/fonts" / f).is_file(), f)

    def test_docs_follow_system_light_first(self):
        y = read("mkdocs.yml")
        self.assertLess(y.index("prefers-color-scheme: light"), y.index("prefers-color-scheme: dark"))
        css = read("docs-site/assets/css/extra.css")
        self.assertIn("--live:#6CB4FF", css)
        self.assertIn("--live:#1F6FD1", css)
