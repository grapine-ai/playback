"""Generate docs-site/llms.txt and llms-full.txt for AI readers."""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

TOP_LEVEL_RE = re.compile(r"^(?P<key>[A-Za-z_][A-Za-z0-9_]*):[ \t]*(?P<value>.*)$")
FENCE_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")
COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def parse_mkdocs(text: str) -> dict[str, str]:
    """Read the handful of top-level mkdocs settings this generator needs."""
    settings: dict[str, str] = {}
    for line in text.splitlines():
        if line[:1].isspace() or line.lstrip().startswith("#"):
            continue
        match = TOP_LEVEL_RE.match(line)
        if not match:
            continue
        key = match.group("key")
        if key in {"site_name", "site_description", "site_url", "docs_dir"}:
            settings[key] = _unquote(match.group("value"))
    return settings


def strip_front_matter(text: str) -> str:
    """Remove a leading YAML front matter block while keeping the page body."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if lines and lines[0].strip() == "---":
        for index in range(1, len(lines)):
            if lines[index].strip() == "---":
                body = "\n".join(lines[index + 1 :])
                return body.lstrip("\n")
    return normalized


def page_title(body: str, rel: str) -> str:
    """Use the first H1 heading, falling back to the file stem."""
    fence: str | None = None
    for line in body.splitlines():
        fence = _update_fence(fence, line)
        if fence is not None:
            continue
        if line.startswith("# "):
            title = line[2:].strip()
            if title:
                return title
    return Path(rel).stem


def _update_fence(fence: str | None, line: str) -> str | None:
    match = FENCE_RE.match(line)
    if not match:
        return fence
    marker = match.group(1)
    if fence is None:
        return marker[0]
    if marker.startswith(fence):
        return None
    return fence


def page_summary(body: str, title: str) -> str:
    """Collapse the first paragraph after the H1 into a single-line summary."""
    lines = body.splitlines()
    start = 0
    fence: str | None = None
    found_heading = False
    heading_index = -1
    for index, line in enumerate(lines):
        fence = _update_fence(fence, line)
        if fence is not None:
            continue
        if line.startswith("# "):
            found_heading = True
            heading_index = index
            break
    if found_heading:
        start = heading_index + 1
    elif title:
        start = 0
    collected: list[str] = []
    in_comment = False
    fence = None
    for line in lines[start:]:
        stripped = line.strip()
        if in_comment:
            if "-->" in stripped:
                in_comment = False
            continue
        if fence is not None:
            fence = _update_fence(fence, line)
            continue
        if not stripped:
            if collected:
                break
            continue
        if stripped.startswith("<!--"):
            if "-->" not in stripped:
                in_comment = True
            continue
        if stripped.startswith("#") or FENCE_RE.match(line):
            if collected:
                break
            if FENCE_RE.match(line):
                fence = _update_fence(None, line)
            continue
        cleaned = COMMENT_RE.sub("", stripped).strip()
        if not cleaned:
            continue
        collected.append(cleaned)
        if "<!--" in cleaned and "-->" not in cleaned:
            in_comment = True
    return " ".join(" ".join(collected).split())


def page_url(site_url: str, rel: str) -> str:
    base = site_url.rstrip("/")
    if rel == "index.md":
        return base + "/"
    if rel.endswith("/index.md"):
        return base + "/" + rel[:-len("index.md")]
    return base + "/" + rel[:-3] + "/"


def collect_pages(docs_dir: Path) -> list[dict[str, str]]:
    pages: list[dict[str, str]] = []
    for path in sorted(docs_dir.rglob("*.md"), key=lambda item: item.relative_to(docs_dir).as_posix()):
        rel = path.relative_to(docs_dir).as_posix()
        body = strip_front_matter(path.read_text(encoding="utf-8"))
        title = page_title(body, rel)
        pages.append(
            {
                "rel": rel,
                "body": body,
                "title": title,
                "summary": page_summary(body, title),
            }
        )
    return pages


def render_outputs(root: Path) -> tuple[bytes, bytes]:
    mkdocs_path = root / "mkdocs.yml"
    if not mkdocs_path.is_file():
        raise FileNotFoundError(f"mkdocs.yml not found: {mkdocs_path}")
    settings = parse_mkdocs(mkdocs_path.read_text(encoding="utf-8"))
    docs_dir = root / (settings.get("docs_dir") or "docs-site")
    if not docs_dir.is_dir():
        raise FileNotFoundError(f"docs directory not found: {docs_dir}")
    site_name = settings.get("site_name", "")
    description = settings.get("site_description", "")
    site_url = settings.get("site_url", "")
    # mike publishes each version in its own folder; links must name one or they are not found.
    if re.search(r"(?m)^\s*provider:\s*mike\s*$", (root / "mkdocs.yml").read_text(encoding="utf-8")):
        site_url = site_url.rstrip("/") + "/latest/"
    pages = collect_pages(docs_dir)

    llms_lines = [f"# {site_name}", "", f"> {description}", "", "## Pages", ""]
    for page in pages:
        url = page_url(site_url, page["rel"])
        summary = page["summary"]
        if summary:
            llms_lines.append(f"- [{page['title']}]({url}): {summary}")
        else:
            llms_lines.append(f"- [{page['title']}]({url})")
    llms_text = "\n".join(llms_lines).rstrip("\n") + "\n"

    header = f"# {site_name}\n\n> {description}\n\n"
    bodies = [page["body"].rstrip() for page in pages]
    full_text = header + "\n\n---\n\n".join(bodies) + "\n"
    return llms_text.encode("utf-8"), full_text.encode("utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate or check llms.txt and llms-full.txt.")
    parser.add_argument("--check", action="store_true", help="compare without writing")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[1]))
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    try:
        llms_bytes, full_bytes = render_outputs(root)
    except (OSError, UnicodeDecodeError) as error:
        print(f"gen_llms_txt: {error}", file=sys.stderr)
        return 2
    settings = parse_mkdocs((root / "mkdocs.yml").read_text(encoding="utf-8"))
    docs_rel = (settings.get("docs_dir") or "docs-site").replace("\\", "/").strip("/")
    llms_path = root / docs_rel / "llms.txt"
    full_path = root / docs_rel / "llms-full.txt"
    if args.check:
        stale = False
        for path, payload in ((llms_path, llms_bytes), (full_path, full_bytes)):
            rel = f"{docs_rel}/{path.name}"
            if not path.is_file() or path.read_bytes() != payload:
                print(f"stale: {rel}")
                stale = True
        if stale:
            return 1
        print("gen_llms_txt: OK")
        return 0
    try:
        llms_path.write_bytes(llms_bytes)
        full_path.write_bytes(full_bytes)
    except OSError as error:
        print(f"gen_llms_txt: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
