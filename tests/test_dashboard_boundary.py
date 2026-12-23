"""Spec 27 local/cloud boundary: no cloud-only routes, words or Slack webhook references."""
from __future__ import annotations

import re
import unittest
from pathlib import Path

from playback.server import start_server

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / "playback" / "server" / "ui.html"
CLOUD_ONLY_PREFIXES = (
    "/api/users",
    "/api/members",
    "/api/invit",
    "/api/billing",
    "/api/keys",
    "/api/audit",
    "/api/integrations",
    "/api/workspaces",
    "/api/projects",
    "/api/settings",
)


class DashboardBoundary(unittest.TestCase):
    def test_no_cloud_only_routes_registered(self):
        srv = start_server(port=0, data_dir=None, quiet=True, monitor_interval=0)
        try:
            routes = list(srv.app.routes)
        finally:
            srv.close()
        self.assertTrue(routes, "the dashboard should register its API routes")
        for method, pattern, _handler in routes:
            for prefix in CLOUD_ONLY_PREFIXES:
                for path in (prefix, prefix + "/x"):
                    with self.subTest(route=pattern.pattern, path=path):
                        self.assertIsNone(
                            pattern.match(path),
                            f"{method} route {pattern.pattern} matches cloud-only path {path}",
                        )
                with self.subTest(route=pattern.pattern, prefix=prefix):
                    self.assertNotIn(
                        prefix,
                        pattern.pattern,
                        f"{method} route pattern mentions cloud-only prefix {prefix}",
                    )

    def test_ui_has_no_cloud_only_words_or_old_first_run_text(self):
        text = UI.read_text(encoding="utf-8")
        lowered = text.lower()
        for word in ("billing", "invite", "workspace", "slack"):
            with self.subTest(word=word):
                self.assertTrue(word not in lowered, f"ui.html contains the cloud-only word {word!r}")
        old_underscore = "agent" + "_" + "playback" + "_" + "examples"
        old_hyphen = "agent" + "-" + "playback" + "-" + "examples"
        self.assertTrue(old_underscore not in text, "ui.html still names the old examples package")
        self.assertTrue(old_hyphen not in text, "ui.html still names the old examples package")
        old_pattern = re.compile("agent" + "[-_]" + "playback" + "[-_]" + "examples")
        self.assertTrue(old_pattern.search(text) is None, "ui.html still names the old examples package")
        self.assertTrue(
            re.search(r"--serve(?!r)", text) is None,
            "the old standalone keep-serving flag must not remain (the new flag is --server)",
        )

    def test_no_playback_file_references_slack_webhook(self):
        playback_package = ROOT / "playback"
        checked = 0
        for path in sorted(playback_package.rglob("*")):
            if not path.is_file():
                continue
            relative = path.relative_to(ROOT)
            if "__pycache__" in path.parts or path.suffix in {".pyc", ".woff2", ".png"}:
                continue
            raw = path.read_bytes()
            if b"\x00" in raw:
                continue
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            checked += 1
            with self.subTest(path=str(relative)):
                self.assertTrue(
                    "PLAYBACK_SLACK_WEBHOOK" not in text,
                    f"{relative} still references the removed Slack webhook setting",
                )
        self.assertGreater(checked, 0)


if __name__ == "__main__":
    unittest.main()
