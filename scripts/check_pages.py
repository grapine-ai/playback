"""Check docs pages and the built site against navigation, stub and asset rules."""
from __future__ import annotations

import argparse
import json
import re
import sys
from html.parser import HTMLParser
from pathlib import Path

DEFAULT_STUB_ALLOW = {"getting-started/walkthrough.md"}
SIBLING_EXAMPLES_REPOS = ("playback-examples", "agent-playback-examples")
NAV_TOKEN_RE = re.compile(r"[\"']?([A-Za-z0-9_./-]+\.md)[\"']?")
CSS_URL_RE = re.compile(r"url\(\s*(['\"]?)(.*?)\1\s*\)")
EXTERNAL_PREFIXES = ("http://", "https://", "//")
ASSET_TAGS = {
    "script": ("src",),
    "img": ("src",),
    "iframe": ("src",),
    "source": ("src",),
    "video": ("src",),
    "audio": ("src",),
    "embed": ("src",),
    "object": ("data",),
}
LINK_RELS = {"stylesheet", "icon", "preload", "modulepreload"}


def find_overlay_docs(root: Path) -> Path | None:
    """Return a sibling examples repository docs directory when one exists."""
    for name in SIBLING_EXAMPLES_REPOS:
        candidate = root.parent / name / "docs-site"
        if candidate.is_dir():
            return candidate
    return None


def _collect_pages(
    docs_dir: Path, overlay_dir: Path | None
) -> tuple[list[Path], list[str], set[str]]:
    page_map: dict[str, Path] = {}
    for path in docs_dir.rglob("*.md"):
        page_map[path.relative_to(docs_dir).as_posix()] = path
    overlay_rels: set[str] = set()
    if overlay_dir is not None:
        for path in overlay_dir.rglob("*.md"):
            relative = path.relative_to(overlay_dir).as_posix()
            page_map[relative] = path
            overlay_rels.add(relative)
    docs_rels = sorted(page_map)
    return [page_map[rel] for rel in docs_rels], docs_rels, overlay_rels


def read_docs_dir(mkdocs_text: str) -> str:
    for line in mkdocs_text.splitlines():
        if line[:1].isspace() or line.lstrip().startswith("#"):
            continue
        match = re.match(r"^docs_dir:[ \t]*(.*)$", line)
        if match:
            value = match.group(1).strip().strip("\"'")
            if value:
                return value
    return "docs-site"


def _strip_nav_comment(line: str) -> str:
    in_single = in_double = False
    for index, char in enumerate(line):
        if char == "'" and not in_double:
            in_single = not in_single
        elif char == '"' and not in_single:
            in_double = not in_double
        elif char == "#" and not in_single and not in_double:
            if index == 0 or line[index - 1].isspace():
                return line[:index]
    return line


def nav_pages(mkdocs_text: str) -> list[str]:
    """Extract markdown page paths from the nav block of mkdocs.yml."""
    lines = mkdocs_text.splitlines()
    pages: list[str] = []
    in_nav = False
    seen: set[str] = set()
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[:1].isspace():
            in_nav = line.strip() == "nav:"
            continue
        if not in_nav:
            continue
        cleaned = _strip_nav_comment(line)
        for token in NAV_TOKEN_RE.findall(cleaned):
            rel = token.replace("\\", "/")
            while rel.startswith("./"):
                rel = rel[2:]
            rel = rel.lstrip("/")
            if rel and rel not in seen:
                seen.add(rel)
                pages.append(rel)
    return pages


def _normalize_allow(entry: str) -> str:
    value = entry.replace("\\", "/").strip()
    while value.startswith("./"):
        value = value[2:]
    return value.lstrip("/")


def load_config(config_path: Path) -> dict:
    try:
        parsed = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"cannot read config {config_path}: {error}") from error
    if not isinstance(parsed, dict):
        raise ValueError(f"config must be a JSON object: {config_path}")
    return parsed


def _allowed_set(config: dict, docs_dir: Path, root: Path) -> set[str]:
    allowed: set[str] = set()
    entries = list(config.get("forbidden_allow", []) or [])
    for entry in entries:
        if not isinstance(entry, str):
            continue
        normalized = _normalize_allow(entry)
        allowed.add(normalized)
        docs_rel = docs_dir.relative_to(root).as_posix() if docs_dir.is_relative_to(root) else docs_dir.name
        if normalized.startswith(docs_rel + "/"):
            allowed.add(normalized[len(docs_rel) + 1 :])
    return allowed


class _AssetParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.urls: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag in ASSET_TAGS:
            for attr in ASSET_TAGS[tag]:
                url = values.get(attr)
                if url:
                    self.urls.append(url.strip())
        if tag == "link":
            rel = set((values.get("rel") or "").casefold().split())
            if rel & LINK_RELS and values.get("href"):
                self.urls.append(values["href"].strip())


def _is_external(url: str) -> bool:
    return url.casefold().startswith(EXTERNAL_PREFIXES)


def check_built_site(site_dir: Path, site_required: bool) -> tuple[list[str], str | None]:
    if not site_dir.is_dir():
        if site_required:
            return [f"built site not found: {site_dir}"], None
        return [], f"check_pages: built site not found, skipping site scan: {site_dir}"
    findings: list[str] = []
    for path in sorted(site_dir.rglob("*.html")):
        rel = path.relative_to(site_dir).as_posix()
        parser = _AssetParser()
        try:
            parser.feed(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError) as error:
            findings.append(f"cannot read built page {rel}: {error}")
            continue
        for url in parser.urls:
            if url and _is_external(url):
                findings.append(f"external host in built site: {rel}: {url}")
    for path in sorted(site_dir.rglob("*.css")):
        rel = path.relative_to(site_dir).as_posix()
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            findings.append(f"cannot read built stylesheet {rel}: {error}")
            continue
        for match in CSS_URL_RE.finditer(text):
            url = match.group(2).strip()
            if url and _is_external(url):
                findings.append(f"external host in built site: {rel}: {url}")
    return findings, None


def _navigation_findings(mkdocs_text: str, docs_rels: list[str]) -> list[str]:
    findings: list[str] = []
    nav = nav_pages(mkdocs_text)
    nav_set = set(nav)
    for rel in docs_rels:
        if rel not in nav_set:
            findings.append(f"page not in navigation: {rel}")
    existing = set(docs_rels)
    for rel in sorted(nav):
        if rel not in existing:
            findings.append(f"navigation page missing: {rel}")
    return findings


def _page_content_findings(
    root: Path,
    docs_dir: Path,
    pages: list[Path],
    docs_rels: list[str],
    config: dict,
    overlay_rels: set[str] | None = None,
) -> tuple[list[str], list[str]]:
    findings: list[str] = []
    warnings: list[str] = []
    stub_allow = set(DEFAULT_STUB_ALLOW)
    for entry in config.get("stub_allow", []) or []:
        if isinstance(entry, str):
            stub_allow.add(_normalize_allow(entry))
    stub_allow -= overlay_rels or set()
    forbidden_terms = [
        str(term) for term in (config.get("forbidden_terms", []) or []) if str(term)
    ]
    forbidden_allow = _allowed_set(config, docs_dir, root)
    try:
        docs_rel_root = docs_dir.relative_to(root).as_posix()
    except ValueError:
        docs_rel_root = docs_dir.name
    for path, rel in zip(pages, docs_rels):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            findings.append(f"cannot read page {rel}: {error}")
            continue
        repo_rel = f"{docs_rel_root}/{rel}"
        allowed_page = rel in forbidden_allow or repo_rel in forbidden_allow
        for lineno, line in enumerate(text.splitlines(), 1):
            if "<!-- stub -->" in line and rel not in stub_allow:
                findings.append(f"stub marker remains: {rel}:{lineno}")
            if "TODO(docs)" in line:
                warnings.append(f"warning: TODO(docs) remains: {rel}:{lineno}")
            if allowed_page:
                continue
            folded = line.casefold()
            for term in forbidden_terms:
                if term.casefold() in folded:
                    findings.append(f'forbidden term "{term}": {rel}:{lineno}')
    return findings, warnings


def check_pages(
    root: Path, docs_dir: Path, config: dict, site_dir: Path, site_required: bool
) -> tuple[list[str], list[str], list[str]]:
    """Return (findings, warnings, notices) for the page and site rules."""
    mkdocs_path = root / "mkdocs.yml"
    try:
        mkdocs_text = mkdocs_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise ValueError(f"cannot read mkdocs.yml: {error}") from error
    overlay_dir = find_overlay_docs(root)
    pages, docs_rels, overlay_rels = _collect_pages(docs_dir, overlay_dir)
    findings = _navigation_findings(mkdocs_text, docs_rels)
    content_findings, warnings = _page_content_findings(
        root, docs_dir, pages, docs_rels, config, overlay_rels
    )
    findings.extend(content_findings)
    site_findings, notice = check_built_site(site_dir, site_required)
    findings.extend(site_findings)
    notices = [notice] if notice else []
    return findings, warnings, notices


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check documentation pages and the built site.")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--docs-dir")
    parser.add_argument("--site")
    parser.add_argument("--config")
    parser.add_argument("--require-site", action="store_true")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    docs_dir_rel = args.docs_dir
    try:
        if docs_dir_rel is None:
            mkdocs_path = root / "mkdocs.yml"
            if not mkdocs_path.is_file():
                raise ValueError(f"mkdocs.yml not found: {mkdocs_path}")
            docs_dir_rel = read_docs_dir(mkdocs_path.read_text(encoding="utf-8"))
        docs_dir = (root / docs_dir_rel).resolve()
        config_path = (root / args.config).resolve() if args.config else docs_dir / "docs_config.json"
        config = load_config(config_path)
        site_dir = (root / args.site).resolve() if args.site else root / "site"
        findings, warnings, notices = check_pages(
            root, docs_dir, config, site_dir, args.require_site
        )
    except (ValueError, OSError) as error:
        print(f"check_pages: {error}", file=sys.stderr)
        return 2
    for warning in warnings:
        print(warning, file=sys.stderr)
    for notice in notices:
        print(notice)
    if findings:
        for finding in findings:
            print(finding)
        return 1
    print("check_pages: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
