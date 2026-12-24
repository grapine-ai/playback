"""Keep the CNAME file on the gh-pages branch after a deploy."""
from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

DOMAIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]*$")
BOT_NAME = "grapine-docs-bot"
BOT_EMAIL = "oss@grapine.ai"
# GitHub Pages serves the root 404.html for any missing path. Pages live under a version folder, so links without one
# (as in the README on PyPI) are sent to the latest version.
ROOT_404 = """<!doctype html>
<html lang="en">
<meta charset="utf-8">
<title>Page not found</title>
<script>
var path = location.pathname;
if (!/^\\/(latest|stable|\\d+\\.\\d+)(\\/|$)/.test(path)) location.replace("/latest" + path + location.search + location.hash);
</script>
<p>Page not found. <a href="/latest/">Go to the documentation</a>.</p>
</html>
"""


class CnameError(Exception):
    """Setup or git failure with a specific exit code."""

    def __init__(self, message: str, code: int) -> None:
        super().__init__(message)
        self.code = code


def _find_git() -> str | None:
    found = shutil.which("git")
    if found:
        return found
    for candidate in (
        r"C:\Program Files\Git\bin\git.exe",
        r"C:\Program Files\Git\cmd\git.exe",
    ):
        if Path(candidate).is_file():
            return candidate
    return None


def _git(git: str, cwd: Path, args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [git, "-C", str(cwd), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=120,
    )


def _validate_domain(domain: str) -> str:
    value = domain.strip()
    if not value or not DOMAIN_RE.fullmatch(value):
        raise CnameError(f"invalid domain: {domain!r}", 2)
    return value


def _resolve_start_ref(git: str, repo: Path, branch: str, remote: str) -> str:
    local = f"refs/heads/{branch}"
    if _git(git, repo, ["rev-parse", "--verify", "--quiet", local]).returncode == 0:
        return local
    remote_ref = f"refs/remotes/{remote}/{branch}"
    if _git(git, repo, ["rev-parse", "--verify", "--quiet", remote_ref]).returncode == 0:
        return remote_ref
    if _git(git, repo, ["remote", "get-url", remote]).returncode == 0:
        fetched = _git(git, repo, ["fetch", remote, branch])
        if fetched.returncode == 0:
            if _git(git, repo, ["rev-parse", "--verify", "--quiet", "FETCH_HEAD"]).returncode == 0:
                return "FETCH_HEAD"
    raise CnameError(f"error: branch '{branch}' not found", 1)


def _commit_cname(git: str, worktree: Path, domain: str) -> str:
    (worktree / "CNAME").write_bytes((domain + "\n").encode("utf-8"))
    (worktree / "404.html").write_bytes(ROOT_404.encode("utf-8"))
    added = _git(git, worktree, ["add", "CNAME", "404.html"])
    if added.returncode != 0:
        raise CnameError(added.stderr.decode("utf-8", errors="replace").strip() or "git add failed", 1)
    message = f"docs: keep CNAME for {domain}"
    committed = _git(
        git,
        worktree,
        [
            "-c",
            f"user.name={BOT_NAME}",
            "-c",
            f"user.email={BOT_EMAIL}",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-m",
            message,
        ],
    )
    if committed.returncode != 0:
        raise CnameError(
            committed.stderr.decode("utf-8", errors="replace").strip() or "git commit failed", 1
        )
    rev = _git(git, worktree, ["rev-parse", "HEAD"])
    if rev.returncode != 0:
        raise CnameError("cannot resolve new commit", 1)
    return rev.stdout.decode("utf-8").strip()


def _remove_worktree(git: str, repo: Path, parent: Path, worktree: Path) -> None:
    _git(git, repo, ["worktree", "remove", "--force", str(worktree)])
    shutil.rmtree(parent, ignore_errors=True)
    _git(git, repo, ["worktree", "prune"])


def ensure_cname(
    git: str, repo: Path, domain: str, branch: str, remote: str, push: bool
) -> int:
    if _git(git, repo, ["rev-parse", "--git-dir"]).returncode != 0:
        raise CnameError(f"not a git repository: {repo}", 2)
    start_ref = _resolve_start_ref(git, repo, branch, remote)
    parent = Path(tempfile.mkdtemp(prefix="cname-"))
    worktree = parent / "wt"
    new_sha: str | None = None
    try:
        added = _git(git, repo, ["worktree", "add", "--detach", str(worktree), start_ref])
        if added.returncode != 0:
            raise CnameError(
                added.stderr.decode("utf-8", errors="replace").strip() or "git worktree add failed",
                1,
            )
        cname_path = worktree / "CNAME"
        if cname_path.is_file():
            existing = cname_path.read_text(encoding="utf-8", errors="replace").strip()
            page = worktree / "404.html"
            if existing == domain and page.is_file() and page.read_bytes() == ROOT_404.encode("utf-8"):
                print(f"CNAME already set to {domain}")
                return 0
        new_sha = _commit_cname(git, worktree, domain)
        updated = _git(git, repo, ["update-ref", f"refs/heads/{branch}", new_sha])
        if updated.returncode != 0:
            raise CnameError(
                updated.stderr.decode("utf-8", errors="replace").strip() or "cannot update branch",
                1,
            )
    finally:
        _remove_worktree(git, repo, parent, worktree)
    if push and _git(git, repo, ["remote", "get-url", remote]).returncode == 0:
        pushed = _git(git, repo, ["push", remote, f"{new_sha}:refs/heads/{branch}"])
        if pushed.returncode != 0:
            print(pushed.stderr.decode("utf-8", errors="replace").strip(), file=sys.stderr)
            return 1
    print(f"CNAME set to {domain}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ensure CNAME exists on the gh-pages branch.")
    parser.add_argument("domain", nargs="?", help="custom domain")
    parser.add_argument("--domain", dest="domain_option")
    parser.add_argument("--branch", default="gh-pages")
    parser.add_argument("--remote", default="origin")
    parser.add_argument("--repo", default=str(Path.cwd()))
    parser.add_argument("--no-push", action="store_true")
    args = parser.parse_args(argv)
    if bool(args.domain) == bool(args.domain_option):
        parser.error("provide the domain either positionally or with --domain")
    for label, value in (("branch", args.branch), ("remote", args.remote)):
        if not value or value.startswith("-"):
            print(f"ensure_cname: invalid {label}: {value!r}", file=sys.stderr)
            return 2
    try:
        domain = _validate_domain(args.domain_option or args.domain)
        git = _find_git()
        if not git:
            raise CnameError("git executable not found", 2)
        return ensure_cname(
            git,
            Path(args.repo).resolve(),
            domain,
            args.branch,
            args.remote,
            not args.no_push,
        )
    except CnameError as error:
        print(f"ensure_cname: {error}", file=sys.stderr)
        return error.code
    except subprocess.TimeoutExpired:
        print("ensure_cname: git command timed out", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
