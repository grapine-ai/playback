"""Acceptance tests for the written Playback documentation pages (spec 23)."""
from __future__ import annotations

import ast
import json
import re
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs-site"
CONFIG = DOCS / "docs_config.json"
DIAGRAMS = DOCS / "assets" / "diagrams"
EXIT_PAGE = DOCS / "reference" / "exit-codes.md"

OWNED_PAGES = (
    "index.md",
    "getting-started/install.md",
    "getting-started/quickstart.md",
    "concepts/overview.md",
    "concepts/recording.md",
    "concepts/replay.md",
    "concepts/experiments.md",
    "concepts/gates.md",
    "concepts/datasets.md",
    "concepts/monitors.md",
    "guides/instrument-your-agent.md",
    "guides/ci-gating.md",
    "guides/model-providers.md",
    "guides/datasets-from-runs.md",
    "guides/troubleshooting.md",
    "connector/index.md",
    "connector/how-it-works.md",
    "connector/data-we-receive.md",
    "connector/security.md",
    "reference/configuration.md",
    "reference/wire-protocol.md",
    "reference/exit-codes.md",
    "reference/api/index.md",
    "reference/api/tracing.md",
    "reference/api/recording.md",
    "reference/api/evals.md",
    "reference/api/server.md",
    "reference/api/connector.md",
    "about/changelog.md",
    "about/license.md",
    "about/security.md",
    "about/contributing.md",
)

FENCE_RE = re.compile(r"^(?P<indent>[ \t]*)(?P<fence>`{3,}|~{3,})[ \t]*(?P<fence_info>.*?)\s*$")
MD_IMAGE_RE = re.compile(
    r"!\[(?P<alt>[^\]]*)\]\((?P<target>[^)\s]+)(?:\s+(?:\"[^\"]*\"|'[^']*'|\([^)]*\)))?\)"
)
HTML_IMG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
HTML_ALT_RE = re.compile(r"""\balt\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE)
HTML_SRC_RE = re.compile(r"""\bsrc\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE)


def _load_config() -> dict:
    return json.loads(CONFIG.read_text(encoding="utf-8"))


def _parse_module(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _expr_exit_codes(node: ast.AST) -> set[int]:
    """Extract literal integer exit codes from a return or exit expression."""
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return {node.value}
    if isinstance(node, ast.IfExp):
        return _expr_exit_codes(node.body) | _expr_exit_codes(node.orelse)
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "finish"
        and node.args
    ):
        return _expr_exit_codes(node.args[0])
    return set()


def _uses_argparse(tree: ast.Module) -> bool:
    imported = any(
        (isinstance(node, ast.Import) and any(alias.name == "argparse" for alias in node.names))
        or (isinstance(node, ast.ImportFrom) and node.module == "argparse")
        for node in ast.walk(tree)
    )
    if not imported:
        return False
    return any(
        isinstance(node, ast.Attribute) and node.attr in {"parse_args", "error"}
        for node in ast.walk(tree)
    )


def _main_returns_none(tree: ast.Module) -> bool:
    """True when a top-level main() has no explicit return value (implicit exit 0)."""
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "main":
            returns = [n for n in ast.walk(node) if isinstance(n, ast.Return)]
            return not any(n.value is not None for n in returns)
    return False


def _exit_codes_from_source(path: Path) -> set[str]:
    """Derive the integer exit codes a command can return without running it."""
    tree = _parse_module(path)
    codes: set[int] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Return) and node.value is not None:
            codes.update(_expr_exit_codes(node.value))
        elif isinstance(node, ast.Call):
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "exit"
                and isinstance(func.value, ast.Name)
                and func.value.id == "sys"
                and node.args
            ):
                codes.update(_expr_exit_codes(node.args[0]))

    if _uses_argparse(tree):
        codes.add(2)
    if _main_returns_none(tree):
        codes.add(0)
    return {str(code) for code in sorted(codes)}


def _connector_source_path(config: dict) -> Path | None:
    for package in config.get("packages", []):
        if package.get("name") == "playback_connector":
            src = (ROOT / package["src"]).resolve()
            return src / "connector.py" if src.is_dir() else src
    return None


def _split_table_row(line: str) -> list[str] | None:
    stripped = line.strip()
    if not (stripped.startswith("|") and stripped.endswith("|")):
        return None
    cells = [cell.strip() for cell in stripped.strip("|").split("|")]
    return cells if len(cells) >= 2 else None


def _is_separator_row(cells: list[str]) -> bool:
    return all(cell and set(cell) <= set("-: ") for cell in cells)


def _clean_cell(cell: str) -> str:
    return cell.strip().strip("`").strip()


def _exit_code_table_rows(text: str) -> list[tuple[str, str, int]]:
    """Parse the Markdown table whose header starts with Command | Code."""
    lines = text.splitlines()
    rows: list[tuple[str, str, int]] = []
    index = 0
    while index < len(lines):
        cells = _split_table_row(lines[index])
        if (
            cells is not None
            and len(cells) >= 2
            and _clean_cell(cells[0]).lower() == "command"
            and _clean_cell(cells[1]).lower() == "code"
        ):
            index += 1
            if index < len(lines):
                sep = _split_table_row(lines[index])
                if sep is not None and _is_separator_row(sep):
                    index += 1
            while index < len(lines):
                row = _split_table_row(lines[index])
                if row is None:
                    break
                if not _is_separator_row(row):
                    rows.append((_clean_cell(row[0]), _clean_cell(row[1]), index + 1))
                index += 1
            continue
        index += 1
    return rows


def _normalize_path(value: str) -> str:
    normalized = value.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized.lstrip("/")


def _documentation_files() -> list[Path]:
    return sorted(DOCS.rglob("*.md"))


def _fence_language(fence_info: str) -> str:
    fence_info = fence_info.strip()
    if not fence_info:
        return ""
    if fence_info.startswith("{"):
        for token in fence_info.strip("{}").split():
            token = token.strip()
            if token.startswith("."):
                return token[1:].lower()
            if token.startswith("language="):
                return token.split("=", 1)[1].strip("\"'").lower()
        return ""
    token = fence_info.split(None, 1)[0]
    if "{" in token:
        token = token.split("{", 1)[0]
    return token.strip().lower()


def _strip_indent(line: str, width: int) -> str:
    count = 0
    while count < width and count < len(line) and line[count] in " \t":
        count += 1
    return line[count:]


def _fenced_blocks(text: str) -> list[tuple[str, int, str]]:
    """Return (language, opening fence line, content) for each fenced block."""
    lines = text.splitlines()
    blocks: list[tuple[str, int, str]] = []
    index = 0
    while index < len(lines):
        match = FENCE_RE.match(lines[index])
        if not match:
            index += 1
            continue
        fence = match.group("fence")
        fence_info = match.group("fence_info")
        if fence[0] == "`" and "`" in fence_info:
            index += 1
            continue
        char = fence[0]
        length = len(fence)
        indent_width = len(match.group("indent"))
        opening_line = index + 1
        close_re = re.compile(
            r"^[ \t]*" + re.escape(char) + "{" + str(length) + r",}[ \t]*$"
        )
        content: list[str] = []
        index += 1
        while index < len(lines):
            if close_re.match(lines[index]):
                index += 1
                break
            content.append(_strip_indent(lines[index], indent_width))
            index += 1
        blocks.append(
            (_fence_language(fence_info), opening_line, "\n".join(content))
        )
    return blocks


def _xml_local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _first_text(root: ET.Element, name: str) -> str:
    for element in root.iter():
        if _xml_local_name(element.tag) == name:
            text = "".join(element.itertext()).strip()
            if text:
                return text
    return ""


def _numeric_length(value: str | None) -> float | None:
    if value is None:
        return None
    match = re.match(r"\s*([0-9]+(?:\.[0-9]+)?)", value)
    return float(match.group(1)) if match else None


def _is_external_target(target: str) -> bool:
    return bool(re.match(r"^(?:[A-Za-z][A-Za-z0-9+.-]*:|//)", target))


def _resolve_local_target(page: Path, target: str) -> Path:
    from urllib.parse import unquote

    cleaned = target.split("#", 1)[0].split("?", 1)[0]
    cleaned = unquote(cleaned)
    if cleaned.startswith("/"):
        return (DOCS / cleaned.lstrip("/")).resolve()
    return (page.parent / cleaned).resolve()


class DocsPages(unittest.TestCase):
    def test_no_stubs_left_for_written_pages(self) -> None:
        for relative in OWNED_PAGES:
            with self.subTest(page=relative):
                page = DOCS / relative
                self.assertTrue(page.is_file(), f"expected written page {relative} to exist")
                content = page.read_text(encoding="utf-8")
                self.assertNotIn(
                    "<!-- stub -->",
                    content,
                    f"{relative} is still a stub; replace it with the written page",
                )

    def test_exit_codes_documented(self) -> None:
        config = _load_config()
        connector_source = _connector_source_path(config)
        sources = {
            "playback-eval": ROOT / "playback" / "cli.py",
            "playback-server": ROOT / "playback" / "server" / "app.py",
            "playback-connector": connector_source,
        }
        derived: dict[str, set[str]] = {}
        for command, source in sources.items():
            with self.subTest(command=command):
                self.assertIsNotNone(source, f"{command} source file could not be resolved")
                assert source is not None
                self.assertTrue(source.is_file(), f"{command} source file not found: {source}")
                derived[command] = _exit_codes_from_source(source)
                self.assertTrue(
                    derived[command],
                    f"no exit codes derived from {source}; parser needs updating",
                )

        self.assertTrue(EXIT_PAGE.is_file(), f"missing exit-codes page: {EXIT_PAGE}")
        page_rows = _exit_code_table_rows(EXIT_PAGE.read_text(encoding="utf-8"))
        self.assertTrue(
            page_rows,
            "reference/exit-codes.md must contain a Markdown table with header "
            "'| Command | Code | Meaning |'",
        )

        known_commands = set(derived)
        page_pairs: set[tuple[str, str]] = set()
        for command, code, lineno in page_rows:
            with self.subTest(page_line=lineno, command=command, code=code):
                self.assertIn(
                    command,
                    known_commands,
                    f"reference/exit-codes.md:{lineno}: unknown command {command!r}",
                )
                self.assertRegex(
                    code,
                    r"^\d+$",
                    f"reference/exit-codes.md:{lineno}: code {code!r} is not an integer",
                )
                page_pairs.add((command, code))

        missing: list[str] = []
        for command, codes in derived.items():
            for code in sorted(codes):
                if (command, code) not in page_pairs:
                    missing.append(
                        f"exit code {code} for {command} is missing from reference/exit-codes.md"
                    )
        self.assertFalse(missing, "\n".join(missing))

        unexpected = sorted(page_pairs - {(cmd, code) for cmd, codes in derived.items() for code in codes})
        self.assertFalse(
            unexpected,
            "reference/exit-codes.md documents codes the code does not define: "
            + ", ".join(f"{cmd}={code}" for cmd, code in unexpected),
        )

    def test_no_forbidden_terms(self) -> None:
        config = _load_config()
        terms = [str(term) for term in config.get("forbidden_terms", [])]
        allowed = {_normalize_path(str(entry)) for entry in config.get("forbidden_allow", [])}
        violations: list[str] = []
        for path in _documentation_files():
            relative_repo = path.relative_to(ROOT).as_posix()
            relative_docs = path.relative_to(DOCS).as_posix()
            if relative_repo in allowed or relative_docs in allowed:
                continue
            text = path.read_text(encoding="utf-8")
            for lineno, line in enumerate(text.splitlines(), 1):
                folded = line.casefold()
                for term in terms:
                    if term and term.casefold() in folded:
                        violations.append(
                            f"{relative_repo}:{lineno}: forbidden term {term!r}: {line.strip()}"
                        )
        self.assertFalse(violations, "\n".join(violations))

    def test_python_blocks_parse(self) -> None:
        errors: list[str] = []
        for path in _documentation_files():
            relative = path.relative_to(ROOT).as_posix()
            text = path.read_text(encoding="utf-8")
            for language, opening_line, code in _fenced_blocks(text):
                if language != "python":
                    continue
                try:
                    ast.parse(code, filename=f"{relative}#L{opening_line}")
                except SyntaxError as exc:
                    errors.append(
                        f"{relative}:{opening_line}: fenced python block does not parse: "
                        f"{exc.msg} (block line {exc.lineno})"
                    )
        self.assertFalse(errors, "\n".join(errors))

    def test_diagram_accessibility(self) -> None:
        self.assertTrue(
            DIAGRAMS.is_dir(),
            f"diagram directory missing: {DIAGRAMS.relative_to(ROOT)}",
        )
        svg_files = sorted(DIAGRAMS.glob("*.svg"))
        self.assertTrue(svg_files, f"no SVG diagrams found in {DIAGRAMS.relative_to(ROOT)}")
        self.assertIn(
            "loop.svg",
            [path.name for path in svg_files],
            "the Playback loop diagram assets/diagrams/loop.svg is missing",
        )

        for svg_path in svg_files:
            relative = svg_path.relative_to(ROOT).as_posix()
            with self.subTest(svg=relative):
                try:
                    root = ET.parse(svg_path).getroot()
                except ET.ParseError as exc:
                    self.fail(f"{relative}: invalid SVG XML: {exc}")
                self.assertTrue(
                    _first_text(root, "title"),
                    f"{relative}: SVG needs a non-empty <title>",
                )
                self.assertTrue(
                    _first_text(root, "desc"),
                    f"{relative}: SVG needs a non-empty <desc>",
                )
                width = _numeric_length(root.attrib.get("width"))
                if width is not None:
                    self.assertLessEqual(width, 800, f"{relative}: SVG width {width} exceeds 800")
                view_box = root.attrib.get("viewBox")
                if view_box:
                    parts = [part for part in re.split(r"[\s,]+", view_box.strip()) if part]
                    if len(parts) == 4:
                        try:
                            view_width = float(parts[2])
                        except ValueError:
                            view_width = None
                        if view_width is not None:
                            self.assertLessEqual(
                                view_width,
                                800,
                                f"{relative}: SVG viewBox width {view_width} exceeds 800",
                            )

        problems: list[str] = []
        for path in _documentation_files():
            relative = path.relative_to(ROOT).as_posix()
            text = path.read_text(encoding="utf-8")
            for match in MD_IMAGE_RE.finditer(text):
                lineno = text.count("\n", 0, match.start()) + 1
                alt = match.group("alt").strip()
                target = match.group("target").strip()
                if target.startswith("<") and target.endswith(">"):
                    target = target[1:-1]
                if not alt:
                    problems.append(
                        f"{relative}:{lineno}: image {target!r} has empty alt text"
                    )
                if not _is_external_target(target):
                    if not _resolve_local_target(path, target).is_file():
                        problems.append(
                            f"{relative}:{lineno}: image path does not exist: {target}"
                        )
            for match in HTML_IMG_RE.finditer(text):
                lineno = text.count("\n", 0, match.start()) + 1
                tag = match.group(0)
                alt_match = HTML_ALT_RE.search(tag)
                alt = ""
                if alt_match:
                    alt = (alt_match.group(1) or alt_match.group(2) or "").strip()
                src_match = HTML_SRC_RE.search(tag)
                src = ""
                if src_match:
                    src = (src_match.group(1) or src_match.group(2) or "").strip()
                if not alt:
                    problems.append(
                        f"{relative}:{lineno}: <img> {src!r} has empty alt text"
                    )
                if src and not _is_external_target(src):
                    if not _resolve_local_target(path, src).is_file():
                        problems.append(
                            f"{relative}:{lineno}: image path does not exist: {src}"
                        )
        self.assertFalse(problems, "\n".join(problems))


if __name__ == "__main__":
    unittest.main()
