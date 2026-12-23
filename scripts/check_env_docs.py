"""Check that every environment variable read by Playback's packages is documented.

The checker is static: it parses package source with ``ast`` and never imports or
executes it. It scans literal reads (``os.environ.get``, ``os.getenv``, subscript
loads) and env-key expressions resolved through local helper functions and
constant f-string prefixes, such as ``providers._get(f"{prefix}_URL")``.

Unresolved dynamic keys, such as the generic dotenv loader key in
``playback/env.py``, are intentionally skipped because they cannot be mapped to a
fixed variable name.

Exit codes: 0 clean, 1 problems found, 2 setup error.
"""
from __future__ import annotations

import ast
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_CODE_TOKEN_RE = re.compile(r"^`([^`]+)`$")
_MODULE_SCOPE = 0
_MAX_FIXED_POINT_STEPS = 100
_MAX_EXPANSIONS = 1000


class _SetupError(Exception):
    """Report a missing or invalid checker input."""


_EXPECTED_HEADER = ["Variable", "Default", "Used by", "Effect"]


def _read_config(root: Path) -> dict:
    path = root / "docs-site" / "docs_config.json"
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise _SetupError(f"cannot read docs-site/docs_config.json: {exc}") from exc
    if not isinstance(document, dict):
        raise _SetupError("docs_config.json must contain a JSON object")
    packages = document.get("packages")
    if not isinstance(packages, list) or not packages:
        raise _SetupError("docs_config.json needs a non-empty packages list")
    for entry in packages:
        if not isinstance(entry, dict):
            raise _SetupError("docs_config.json packages entries must be objects")
        if not isinstance(entry.get("src"), str) or not entry["src"]:
            raise _SetupError("docs_config.json packages entries need a string src")
    prefixes = document.get("env_prefixes")
    if not isinstance(prefixes, list) or not prefixes or not all(
        isinstance(prefix, str) and prefix for prefix in prefixes
    ):
        raise _SetupError("docs_config.json needs a non-empty env_prefixes list of strings")
    page = document.get("env_page")
    if not isinstance(page, str) or not page:
        raise _SetupError("docs_config.json needs a string env_page")
    return document


def _display_path(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return Path(os.path.relpath(path.resolve(), root.resolve())).as_posix()


def _iter_python_files(src: Path) -> list[Path]:
    files: list[Path] = []
    for path in sorted(src.rglob("*.py")):
        parts = path.relative_to(src).parts
        if any(part == "__pycache__" or part.startswith(".") for part in parts):
            continue
        files.append(path)
    return files


def _walk_scope_nodes(nodes: list[ast.stmt]):
    """Yield nodes in one scope without entering nested functions or classes."""
    stack: list[ast.AST] = list(nodes)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        yield node
        stack.extend(ast.iter_child_nodes(node))


def _function_parameters(node: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[list[str], dict[str, set[str]]]:
    args = node.args
    positional = [*args.posonlyargs, *args.args]
    names = [arg.arg for arg in positional] + [arg.arg for arg in args.kwonlyargs]
    defaults: dict[str, set[str]] = {}
    if args.defaults:
        for arg, default in zip(positional[-len(args.defaults):], args.defaults):
            if isinstance(default, ast.Constant) and isinstance(default.value, str):
                defaults.setdefault(arg.arg, set()).add(default.value)
    for arg, default in zip(args.kwonlyargs, args.kw_defaults):
        if default is not None and isinstance(default, ast.Constant) and isinstance(default.value, str):
            defaults.setdefault(arg.arg, set()).add(default.value)
    return names, defaults


def _collect_scopes(tree: ast.Module) -> dict[int, dict[str, Any]]:
    scopes: dict[int, dict[str, Any]] = {
        _MODULE_SCOPE: {
            "name": None,
            "parent": None,
            "body": tree.body,
            "positional": [],
            "bindings": {},
            "children": {},
            "calls": [],
        }
    }
    children: dict[int, dict[str, int]] = {_MODULE_SCOPE: {}}

    def visit(node: ast.AST, parent_scope: int) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                scope_id = id(child)
                names, defaults = _function_parameters(child)
                positional = [arg.arg for arg in [*child.args.posonlyargs, *child.args.args]]
                bindings = {name: set() for name in names}
                for name, values in defaults.items():
                    bindings.setdefault(name, set()).update(values)
                scopes[scope_id] = {
                    "name": child.name,
                    "parent": parent_scope,
                    "body": child.body,
                    "positional": positional,
                    "bindings": bindings,
                    "children": {},
                    "calls": [],
                }
                children.setdefault(parent_scope, {})[child.name] = scope_id
                visit(child, scope_id)
            else:
                visit(child, parent_scope)

    visit(tree, _MODULE_SCOPE)
    for scope_id, scope in scopes.items():
        scope["children"] = children.get(scope_id, {})
        scope["calls"] = [node for node in _walk_scope_nodes(scope["body"]) if isinstance(node, ast.Call)]
    return scopes


def _find_scope(scopes: dict[int, dict[str, Any]], name: str, scope_id: int) -> int | None:
    current: int | None = scope_id
    while current is not None:
        match = scopes[current]["children"].get(name)
        if match is not None:
            return match
        if current == _MODULE_SCOPE:
            return None
        current = scopes[current]["parent"]
    return None


def _eval_strings(node: ast.expr, bindings: dict[str, set[str]]) -> set[str]:
    if isinstance(node, ast.Constant):
        return {node.value} if isinstance(node.value, str) else set()
    if isinstance(node, ast.Name):
        return set(bindings.get(node.id, ()))
    if isinstance(node, ast.JoinedStr):
        parts: list[set[str]] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append({value.value})
            elif isinstance(value, ast.FormattedValue):
                if value.format_spec is not None or value.conversion != -1:
                    return set()
                values = _eval_strings(value.value, bindings)
                if not values:
                    return set()
                parts.append(values)
            else:
                return set()
        result = {""}
        for part in parts:
            result = {prefix + suffix for prefix in result for suffix in part}
            if len(result) > _MAX_EXPANSIONS:
                return set()
        return result
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _eval_strings(node.left, bindings)
        right = _eval_strings(node.right, bindings)
        if not left or not right or len(left) * len(right) > _MAX_EXPANSIONS:
            return set()
        return {a + b for a in left for b in right}
    if isinstance(node, ast.IfExp):
        return _eval_strings(node.body, bindings) | _eval_strings(node.orelse, bindings)
    return set()


def _propagate_bindings(scopes: dict[int, dict[str, Any]]) -> None:
    """Bind literal/default and f-string function arguments to callee parameters."""
    for _ in range(_MAX_FIXED_POINT_STEPS):
        changed = False
        for scope_id, scope in scopes.items():
            bindings = scope["bindings"]
            for call in scope["calls"]:
                if not isinstance(call.func, ast.Name):
                    continue
                callee_id = _find_scope(scopes, call.func.id, scope_id)
                if callee_id is None:
                    continue
                callee = scopes[callee_id]
                targets: list[tuple[str, ast.expr]] = []
                for index, arg in enumerate(call.args):
                    if index >= len(callee["positional"]):
                        break
                    if isinstance(arg, ast.Starred):
                        continue
                    targets.append((callee["positional"][index], arg))
                for keyword in call.keywords:
                    if keyword.arg is None:
                        continue
                    if keyword.arg in callee["bindings"]:
                        targets.append((keyword.arg, keyword.value))
                for parameter, expression in targets:
                    values = _eval_strings(expression, bindings)
                    if not values:
                        continue
                    bucket = callee["bindings"].setdefault(parameter, set())
                    before = len(bucket)
                    bucket.update(values)
                    if len(bucket) != before:
                        changed = True
        if not changed:
            return


def _is_os_environ(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "environ"
        and isinstance(node.value, ast.Name)
        and node.value.id == "os"
    )


def _record_env_keys(
    key_expression: ast.expr,
    bindings: dict[str, set[str]],
    prefixes: list[str],
    location: str,
    evidence: dict[str, set[str]],
) -> None:
    keys = _eval_strings(key_expression, bindings)
    if not keys:
        return
    is_literal = isinstance(key_expression, ast.Constant)
    for key in keys:
        if not _NAME_RE.match(key):
            continue
        if not is_literal and not any(key.startswith(prefix) for prefix in prefixes):
            continue
        evidence.setdefault(key, set()).add(location)


def _collect_file_env_vars(
    tree: ast.Module,
    prefixes: list[str],
    display_path: str,
    evidence: dict[str, set[str]],
) -> None:
    scopes = _collect_scopes(tree)
    _propagate_bindings(scopes)
    for scope in scopes.values():
        bindings = scope["bindings"]
        for node in _walk_scope_nodes(scope["body"]):
            if isinstance(node, ast.Call):
                func = node.func
                is_os_getenv = (
                    isinstance(func, ast.Attribute)
                    and func.attr == "getenv"
                    and isinstance(func.value, ast.Name)
                    and func.value.id == "os"
                )
                is_environ_get = (
                    isinstance(func, ast.Attribute)
                    and func.attr in ("get", "setdefault")
                    and _is_os_environ(func.value)
                )
                if (is_os_getenv or is_environ_get) and node.args:
                    _record_env_keys(
                        node.args[0],
                        bindings,
                        prefixes,
                        f"{display_path}:{node.lineno}",
                        evidence,
                    )
            elif (
                isinstance(node, ast.Subscript)
                and isinstance(node.ctx, ast.Load)
                and _is_os_environ(node.value)
            ):
                _record_env_keys(
                    node.slice,
                    bindings,
                    prefixes,
                    f"{display_path}:{node.lineno}",
                    evidence,
                )


def collect_env_vars(root: Path, config: dict) -> dict[str, list[str]]:
    """Return every statically resolvable environment variable name and its reads."""
    prefixes = list(config["env_prefixes"])
    evidence: dict[str, set[str]] = {}
    for package in config["packages"]:
        src_value = Path(package["src"])
        src = src_value if src_value.is_absolute() else (root / src_value)
        src = src.resolve()
        if not src.is_dir():
            raise _SetupError(f"package source directory not found: {package['src']}")
        for path in _iter_python_files(src):
            display_path = _display_path(path, root)
            try:
                text = path.read_text(encoding="utf-8")
                tree = ast.parse(text, filename=str(path))
            except (OSError, UnicodeDecodeError, SyntaxError) as exc:
                raise _SetupError(f"cannot parse {display_path}: {exc}") from exc
            _collect_file_env_vars(tree, prefixes, display_path, evidence)
    return {name: sorted(evidence[name]) for name in sorted(evidence)}


def _split_table_row(line: str) -> list[str] | None:
    stripped = line.strip()
    if not (stripped.startswith("|") and stripped.endswith("|")):
        return None
    cells = [cell.strip() for cell in stripped.strip("|").split("|")]
    return cells if len(cells) >= 2 else None


def _is_separator_row(cells: list[str]) -> bool:
    return bool(cells) and all(cell and set(cell) <= set("-: ") for cell in cells)


def documented_vars(page_path: Path) -> tuple[set[str], list[str]]:
    """Parse the ``Variable`` table and return declared names and problems."""
    try:
        lines = page_path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise _SetupError(f"cannot read {page_path}: {exc}") from exc
    declared: set[str] = set()
    problems: list[str] = []
    header_index: int | None = None
    malformed_header: tuple[int, str] | None = None
    for index, line in enumerate(lines):
        cells = _split_table_row(line)
        if cells is None or cells[0] != "Variable":
            continue
        if cells == _EXPECTED_HEADER:
            header_index = index
            break
        if malformed_header is None:
            malformed_header = (index + 1, line.strip())
    if header_index is None:
        if malformed_header is not None:
            line_number, line = malformed_header
            return declared, [
                f"{page_path.name}:{line_number}: invalid Variable table header "
                f"(expected | Variable | Default | Used by | Effect |): {line}"
            ]
        return declared, [f"{page_path.name}: no Variable table found"]
    index = header_index + 1
    if index < len(lines):
        separator = _split_table_row(lines[index])
        if separator is not None and _is_separator_row(separator):
            index += 1
    rows = 0
    while index < len(lines):
        line_number = index + 1
        cells = _split_table_row(lines[index])
        if cells is None:
            break
        if _is_separator_row(cells):
            index += 1
            continue
        rows += 1
        cell = cells[0].strip()
        match = _CODE_TOKEN_RE.match(cell)
        if not match or not _NAME_RE.match(match.group(1)):
            problems.append(f"{page_path.name}:{line_number}: malformed variable cell: {cell}")
        else:
            name = match.group(1)
            if name in declared:
                problems.append(f"{page_path.name}:{line_number}: duplicate variable: {name}")
            else:
                declared.add(name)
        index += 1
    if rows == 0:
        problems.append(f"{page_path.name}: Variable table has no rows")
    return declared, problems


def main(argv: list[str] | None = None) -> int:
    """Run the checker; return 0 when clean, 1 on problems, 2 on setup errors."""
    del argv  # The public interface takes no arguments.
    root = Path(__file__).resolve().parents[1]
    try:
        config = _read_config(root)
        env_page = Path(config["env_page"])
        if not env_page.is_absolute():
            env_page = root / env_page
        if not env_page.is_file():
            raise _SetupError(f"documentation page not found: {config['env_page']}")
        declared, problems = documented_vars(env_page)
        scanned = collect_env_vars(root, config)
    except _SetupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    scanned_names = set(scanned)
    for name in sorted(scanned_names - declared):
        locations = ", ".join(scanned.get(name, []))
        suffix = f" (read at {locations})" if locations else ""
        problems.append(f"undocumented environment variable: {name}{suffix}")
    for name in sorted(declared - scanned_names):
        problems.append(f"documented but never read: {name}")
    for problem in sorted(problems):
        print(problem)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
