"""Copy the sibling examples repository docs pages into the SDK docs-site workspace."""
from __future__ import annotations

import argparse
from pathlib import Path

SIBLING_EXAMPLES_REPOS = ("playback-examples", "agent-playback-examples")
NO_EXAMPLES_MESSAGE = "sync_examples_docs: no sibling examples docs found"


def find_examples_docs(root: Path) -> Path | None:
    """Return the sibling examples repository docs directory, or None when absent."""
    for name in SIBLING_EXAMPLES_REPOS:
        docs_dir = root.parent / name / "docs-site"
        if docs_dir.is_dir():
            return docs_dir
    return None


def sync_docs(root: Path) -> list[str]:
    """Copy Markdown pages from the sibling examples docs-site into this docs-site.

    Args:
        root: SDK repository root containing docs-site.

    Returns:
        Relative paths of the pages written, sorted.
    """
    source = find_examples_docs(root)
    if source is None:
        return []
    destination = root / "docs-site"
    written: list[str] = []
    for page in sorted(source.rglob("*.md"), key=lambda item: item.relative_to(source).as_posix()):
        relative = page.relative_to(source).as_posix()
        text = page.read_text(encoding="utf-8")
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(normalized.encode("utf-8"))
        written.append(relative)
    return written


def main(argv: list[str] | None = None) -> int:
    """Copy sibling examples docs into the SDK docs-site and return 0."""
    parser = argparse.ArgumentParser(
        description="Copy the sibling examples repository docs into docs-site."
    )
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[1]))
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    if find_examples_docs(root) is None:
        print(NO_EXAMPLES_MESSAGE)
        return 0
    for relative in sync_docs(root):
        print(relative)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
