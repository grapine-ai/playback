"""Tests for scripts/check_dist.py using synthetic wheel and sdist archives."""
from __future__ import annotations

import contextlib
import io
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from scripts import check_dist

MAX_FILE_BYTES = 1_048_576
OLD_PKG_SEGMENT = "agent" + "_playback"
OLD_DIST_SEGMENT = "agent" + "-playback"


def _build_metadata(
    *,
    name: str = "playback",
    version: str = "0.2.0",
    license_expression: str = "Apache-2.0",
    requires_python: str | None = ">=3.10",
    requires_dist: list[str] | None = None,
) -> str:
    lines = [
        "Metadata-Version: 2.4",
        f"Name: {name}",
        f"Version: {version}",
    ]
    if license_expression:
        lines.append(f"License-Expression: {license_expression}")
    if requires_python is not None:
        lines.append(f"Requires-Python: {requires_python}")
    for dep in requires_dist or []:
        lines.append(f"Requires-Dist: {dep}")
    return "\n".join(lines) + "\n"


def _make_wheel(
    directory: Path,
    *,
    package: str = "playback",
    version: str = "0.2.0",
    metadata_text: str | None = None,
    extra_files: dict[str, bytes] | None = None,
    include_pkg_init: bool = True,
    include_metadata: bool = True,
) -> Path:
    top_pkg = package.replace("-", "_")
    dist_info = f"{top_pkg}-{version}.dist-info"
    wheel_path = directory / f"{top_pkg}-{version}-py3-none-any.whl"

    if metadata_text is None:
        metadata_text = _build_metadata(name=package.replace("_", "-"), version=version)

    with zipfile.ZipFile(wheel_path, "w") as zf:
        if include_pkg_init:
            zf.writestr(f"{top_pkg}/__init__.py", b'__version__ = "0.2.0"\n')
        if include_metadata:
            zf.writestr(f"{dist_info}/METADATA", metadata_text.encode("utf-8"))
        zf.writestr(
            f"{dist_info}/WHEEL",
            b"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        zf.writestr(f"{dist_info}/RECORD", b"")
        for arcname, content in (extra_files or {}).items():
            zf.writestr(arcname, content)

    return wheel_path


def _make_sdist(
    directory: Path,
    *,
    package: str = "playback",
    version: str = "0.2.0",
    include_license: bool = True,
    include_notice: bool = True,
    extra_files: dict[str, bytes] | None = None,
) -> Path:
    dist_name = package.replace("_", "-")
    top_pkg = package.replace("-", "_")
    root = f"{dist_name}-{version}"
    sdist_path = directory / f"{root}.tar.gz"

    entries: dict[str, bytes] = {
        f"{root}/pyproject.toml": f'[project]\nname = "{dist_name}"\nversion = "{version}"\n'.encode("utf-8"),
        f"{root}/{top_pkg}/__init__.py": b'__version__ = "0.2.0"\n',
    }
    if include_license:
        entries[f"{root}/LICENSE"] = b"Apache License 2.0\n"
    if include_notice:
        entries[f"{root}/NOTICE"] = b"Playback Notice\n"
    for rel_path, content in (extra_files or {}).items():
        entries[f"{root}/{rel_path}"] = content

    with tarfile.open(sdist_path, "w:gz") as tf:
        for name, data in entries.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))

    return sdist_path


class CheckDistTest(unittest.TestCase):
    def test_valid_dist_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            wheel = _make_wheel(tmp_dir)
            sdist = _make_sdist(tmp_dir)

            problems = check_dist.check(str(wheel), str(sdist), "playback")
            self.assertEqual(problems, [])

    def test_env_file_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            wheel = _make_wheel(tmp_dir, extra_files={"playback/.env": b"SECRET=1\n"})
            sdist = _make_sdist(tmp_dir)

            problems = check_dist.check(str(wheel), str(sdist), "playback")
            self.assertTrue(any(".env" in problem for problem in problems), problems)

    def test_sdist_forbidden_file_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            wheel = _make_wheel(tmp_dir)
            sdist = _make_sdist(tmp_dir, extra_files={"local.db": b"sqlite"})

            problems = check_dist.check(str(wheel), str(sdist), "playback")
            self.assertTrue(any("local.db" in problem for problem in problems), problems)

    def test_old_name_in_path_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            wheel = _make_wheel(
                tmp_dir,
                extra_files={f"playback/{OLD_PKG_SEGMENT}.py": b""},
            )
            sdist = _make_sdist(
                tmp_dir,
                extra_files={f"{OLD_DIST_SEGMENT}/README.md": b"old"},
            )

            problems = check_dist.check(str(wheel), str(sdist), "playback")
            self.assertTrue(any(OLD_PKG_SEGMENT in problem for problem in problems), problems)
            self.assertTrue(any(OLD_DIST_SEGMENT in problem for problem in problems), problems)

    def test_python_upper_cap_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            metadata = _build_metadata(requires_python=">=3.10,<3.14")
            wheel = _make_wheel(tmp_dir, metadata_text=metadata)
            sdist = _make_sdist(tmp_dir)

            problems = check_dist.check(str(wheel), str(sdist), "playback")
            self.assertTrue(
                any("Requires-Python" in problem or ">=3.10" in problem for problem in problems),
                problems,
            )

    def test_python_wrong_floor_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            metadata = _build_metadata(requires_python=">=3.11")
            wheel = _make_wheel(tmp_dir, metadata_text=metadata)
            sdist = _make_sdist(tmp_dir)

            problems = check_dist.check(str(wheel), str(sdist), "playback")
            self.assertTrue(
                any("Requires-Python" in problem or ">=3.10" in problem for problem in problems),
                problems,
            )

    def test_unexpected_top_level_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            wheel = _make_wheel(tmp_dir, extra_files={"tests/helper.py": b""})
            sdist = _make_sdist(tmp_dir)

            problems = check_dist.check(str(wheel), str(sdist), "playback")
            self.assertTrue(any("tests" in problem for problem in problems), problems)

    def test_missing_license_or_notice_in_sdist_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            wheel = _make_wheel(tmp_dir)

            no_lic_dir = tmp_dir / "no_lic"
            no_lic_dir.mkdir()
            sdist_no_license = _make_sdist(no_lic_dir, include_license=False)
            problems_lic = check_dist.check(str(wheel), str(sdist_no_license), "playback")
            self.assertTrue(any("LICENSE" in problem for problem in problems_lic), problems_lic)

            no_notice_dir = tmp_dir / "no_notice"
            no_notice_dir.mkdir()
            sdist_no_notice = _make_sdist(no_notice_dir, include_notice=False)
            problems_notice = check_dist.check(str(wheel), str(sdist_no_notice), "playback")
            self.assertTrue(any("NOTICE" in problem for problem in problems_notice), problems_notice)

    def test_wrong_license_expression_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            metadata = _build_metadata(license_expression="MIT")
            wheel = _make_wheel(tmp_dir, metadata_text=metadata)
            sdist = _make_sdist(tmp_dir)

            problems = check_dist.check(str(wheel), str(sdist), "playback")
            self.assertTrue(
                any("License-Expression" in problem or "Apache-2.0" in problem for problem in problems),
                problems,
            )

    def test_file_size_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            at_limit_minus_one = b"a" * (MAX_FILE_BYTES - 1)
            at_limit = b"a" * MAX_FILE_BYTES

            # At limit - 1 (1,048,575 bytes): passes in both wheel and sdist
            ok_dir = tmp_dir / "ok"
            ok_dir.mkdir()
            wheel_ok = _make_wheel(ok_dir, extra_files={"playback/blob.bin": at_limit_minus_one})
            sdist_ok = _make_sdist(ok_dir, extra_files={"playback/blob.bin": at_limit_minus_one})
            self.assertEqual(check_dist.check(str(wheel_ok), str(sdist_ok), "playback"), [])

            # At limit (1,048,576 bytes): fails in wheel
            wheel_fail_dir = tmp_dir / "wheel_fail"
            wheel_fail_dir.mkdir()
            wheel_big = _make_wheel(wheel_fail_dir, extra_files={"playback/big.bin": at_limit})
            sdist_small = _make_sdist(wheel_fail_dir)
            problems_wheel = check_dist.check(str(wheel_big), str(sdist_small), "playback")
            self.assertTrue(any("big.bin" in problem for problem in problems_wheel), problems_wheel)

            # At limit (1,048,576 bytes): fails in sdist
            sdist_fail_dir = tmp_dir / "sdist_fail"
            sdist_fail_dir.mkdir()
            wheel_small = _make_wheel(sdist_fail_dir)
            sdist_big = _make_sdist(sdist_fail_dir, extra_files={"playback/big.bin": at_limit})
            problems_sdist = check_dist.check(str(wheel_small), str(sdist_big), "playback")
            self.assertTrue(any("big.bin" in problem for problem in problems_sdist), problems_sdist)

    def test_cli_twine_skipped_and_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            wheel_ok = _make_wheel(tmp_dir)
            sdist_ok = _make_sdist(tmp_dir)

            with mock.patch("shutil.which", return_value=None):
                stdout_ok = io.StringIO()
                with contextlib.redirect_stdout(stdout_ok):
                    rc_ok = check_dist.main(
                        ["--wheel", str(wheel_ok), "--sdist", str(sdist_ok), "--package", "playback"]
                    )
                output_ok = stdout_ok.getvalue()
                self.assertEqual(rc_ok, 0)
                self.assertIn("twine check skipped", output_ok)
                self.assertIn("OK", output_ok)

                bad_dir = tmp_dir / "bad"
                bad_dir.mkdir()
                wheel_bad = _make_wheel(bad_dir, extra_files={"playback/.env": b"SECRET=1\n"})
                sdist_bad = _make_sdist(bad_dir)
                stdout_bad = io.StringIO()
                with contextlib.redirect_stdout(stdout_bad):
                    rc_bad = check_dist.main(
                        ["--wheel", str(wheel_bad), "--sdist", str(sdist_bad), "--package", "playback"]
                    )
                self.assertEqual(rc_bad, 1)
                self.assertIn(".env", stdout_bad.getvalue())


if __name__ == "__main__":
    unittest.main()
