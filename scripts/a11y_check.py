"""Run pa11y when available, otherwise check core accessibility rules locally."""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path

PAGES = (
    "index.html",
    "reference/cli/playback-eval.html",
    "reference/api/tracing.html",
)
PA11Y_TIMEOUT = 120
# The theme's header forms (search, colour scheme) act on input and need no submit button.
IGNORED_RULES = ("WCAG2AA.Principle3.Guideline3_2.3_2_2.H32.2",)


class _A11yParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.lang: str | None = None
        self.html_seen = False
        self.title_text: list[str] = []
        self.in_title = False
        self.h1_count = 0
        self.images_without_alt = 0
        self.iframes_without_title = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "html":
            self.html_seen = True
            self.lang = (values.get("lang") or "").strip()
        elif tag == "title":
            self.in_title = True
        elif tag == "h1":
            self.h1_count += 1
        elif tag == "img":
            if "alt" not in values:
                self.images_without_alt += 1
        elif tag == "iframe":
            if not (values.get("title") or "").strip():
                self.iframes_without_title += 1

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self.in_title = False

    def handle_data(self, chunk: str) -> None:
        if self.in_title:
            self.title_text.append(chunk)


def _built_in_findings(page_rel: str, path: Path) -> list[str]:
    parser = _A11yParser()
    try:
        parser.feed(path.read_text(encoding="utf-8"))
        parser.close()
    except (OSError, UnicodeDecodeError) as error:
        return [f"{page_rel}: cannot read page: {error}"]
    findings: list[str] = []
    if not parser.html_seen or not parser.lang:
        findings.append(f"{page_rel}: html element needs a non-empty lang attribute")
    if not "".join(parser.title_text).strip():
        findings.append(f"{page_rel}: title element is empty")
    if parser.h1_count != 1:
        findings.append(f"{page_rel}: expected exactly one h1, found {parser.h1_count}")
    if parser.images_without_alt:
        findings.append(f"{page_rel}: {parser.images_without_alt} img element(s) without alt")
    if parser.iframes_without_title:
        findings.append(f"{page_rel}: {parser.iframes_without_title} iframe element(s) without title")
    return findings


def _resolve_page(site_dir: Path, rel: str) -> Path | None:
    """Resolve a page path, accepting MkDocs directory-style output as well."""
    exact = site_dir / rel
    if exact.is_file():
        return exact
    if rel.endswith(".html"):
        directory_form = site_dir / rel[:-5] / "index.html"
        if directory_form.is_file():
            return directory_form
    return None


def _check_pages(site_dir: Path) -> list[tuple[str, Path]]:
    missing = []
    pages: list[tuple[str, Path]] = []
    for rel in PAGES:
        path = _resolve_page(site_dir, rel)
        if path is None:
            missing.append(rel)
        else:
            pages.append((rel, path))
    if missing:
        raise FileNotFoundError(
            "missing built pages (" + ", ".join(missing) + "); run mkdocs build --strict first"
        )
    return pages


def _run_pa11y(pa11y: str, pages: list[tuple[str, Path]]) -> list[str]:
    findings: list[str] = []
    for rel, path in pages:
        command = [pa11y, "--standard", "WCAG2AA", "--threshold", "0", "--ignore", ";".join(IGNORED_RULES), path.resolve().as_uri()]
        try:
            result = subprocess.run(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=PA11Y_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            findings.append(f"{rel}: pa11y timed out")
            continue
        if result.returncode != 0:
            output = (result.stdout + result.stderr).strip()
            findings.append(f"{rel}: pa11y failed: {output}")
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check accessibility of key built pages.")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--site")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    site_dir = (root / args.site).resolve() if args.site else root / "site"
    if not site_dir.is_dir():
        print("a11y_check: built site not found; run mkdocs build --strict first", file=sys.stderr)
        return 2
    try:
        pages = _check_pages(site_dir)
    except FileNotFoundError as error:
        print(f"a11y_check: {error}", file=sys.stderr)
        return 2
    pa11y = shutil.which("pa11y")
    if pa11y:
        findings = _run_pa11y(pa11y, pages)
    else:
        print("a11y_check: pa11y not installed; running built-in checks")
        findings = []
        for rel, path in pages:
            findings.extend(_built_in_findings(rel, path))
    if findings:
        for finding in findings:
            print(finding)
        return 1
    print("a11y_check: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
