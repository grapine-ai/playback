"""Acceptance tests for the standard-library docstring checker."""
from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from scripts import check_docstrings

TESTS_DIR = Path(__file__).resolve().parent
FIXTURES_DIR = TESTS_DIR / "fixtures"
SDK_PACKAGE = TESTS_DIR.parent / "playback"
CONNECTOR_PACKAGE = TESTS_DIR.parents[1] / "playback-connector" / "playback_connector"


class DocstringChecker(unittest.TestCase):
    def test_each_rule_reports(self) -> None:
        problems = check_docstrings.check_file(str(FIXTURES_DIR / "docs_bad.py"), set())

        self.assertEqual({problem.rule for problem in problems}, {f"R{number}" for number in range(1, 8)})

    def test_good_fixture_passes(self) -> None:
        problems = check_docstrings.check_file(str(FIXTURES_DIR / "docs_good.py"), set())

        self.assertEqual(problems, [])

    def test_todo_docs_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            module_path = Path(directory) / "todo_public.py"
            module_path.write_text(
                '"""Module for checking unfinished public documentation."""\n'
                'def public_api() -> None:\n'
                '    """TODO(docs): explain this public API."""\n'
                '    return None\n',
                encoding="utf-8",
            )

            problems = check_docstrings.check_file(str(module_path), set())

        self.assertTrue(
            any("TODO(docs):" in problem.message for problem in problems),
            problems,
        )

    def test_variadic_parameters_are_required(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            module_path = Path(directory) / "variadic.py"
            module_path.write_text(
                '"""A module with a variadic API."""\n'
                'def public(*args, **kwargs):\n'
                '    """Accept variable arguments.\n\n'
                '    Example:\n        ```python\n        public(1, flag=True)\n        ```\n'
                '    """\n', encoding="utf-8",
            )
            problems = check_docstrings.check_file(str(module_path), set())

        self.assertEqual(
            {problem.message for problem in problems if problem.rule == "R3"},
            {"parameter '*args' not documented in Args (public)", "parameter '**kwargs' not documented in Args (public)"},
        )

    def test_class_init_parameters_use_class_args_section(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            module_path = Path(directory) / "constructor.py"
            module_path.write_text(
                '"""A module with a documented constructor."""\n'
                'class Public:\n'
                '    """Create a public value.\n\n'
                '    Args:\n        value: Initial value.\n\n'
                '    Example:\n        ```python\n        Public(3)\n        ```\n'
                '    """\n'
                '    def __init__(self, value, mode):\n'
                '        """Store the inputs."""\n', encoding="utf-8",
            )
            problems = check_docstrings.check_file(str(module_path), set())

        self.assertTrue(
            any(problem.rule == "R3" and "constructor parameter 'mode'" in problem.message for problem in problems),
            problems,
        )

    def test_real_packages_pass_without_r7_findings(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            exit_code = check_docstrings.main(
                ["--packages", str(SDK_PACKAGE), str(CONNECTOR_PACKAGE)]
            )

        self.assertEqual(exit_code, 0, output.getvalue())
        self.assertNotIn("R7", output.getvalue())


if __name__ == "__main__":
    unittest.main()
