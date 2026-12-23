---
title: Contributing to the docs
---

# Contributing to the docs

Every documentation change is checked before it merges, drafted automatically when code changes on `main`, and published only after the same checks pass again.

## Check locally

Install the pinned documentation toolchain and run the ordered gate runner from the repository root:

```bash
python -m pip install -r requirements-docs.txt
bash scripts/docs_check_local.sh
```

`scripts/docs_check_local.sh` uses the `python` on your `PATH`; set `PYTHON` to point at another interpreter when your documentation environment is not activated. It stops with a clear message when `mkdocs` cannot be imported. Optional external tools are skipped with a visible notice when they are absent: `lychee` for offline link checks, `codespell` for spelling, and `pa11y` for the browser accessibility pass, where the accessibility script falls back to built-in HTML checks.

The gates cover docstrings, generated command-line reference pages, environment-variable documentation, AI reader files, executable transcripts, colour contrast, shared-script copies, a strict MkDocs build, page rules, internal links, spelling and accessibility. `mkdocs build --strict` runs before the page rules so the built site can be scanned for external asset hosts.

Do not edit generated files by hand. The command-line reference pages under `docs-site/reference/cli/` come from the real argument parsers; regenerate them with `python scripts/gen_cli_docs.py` and check them with `python scripts/gen_cli_docs.py --check`. The AI reader files `docs-site/llms.txt` and `docs-site/llms-full.txt` come from `python scripts/gen_llms_txt.py`; `--check` fails when they are stale. The public surface snapshot `docs-site/.surface.json` comes from `python scripts/docs_sync.py snapshot`.

## What runs on a pull request

The `docs-check` workflow runs on every pull request, as a callable workflow and by manual dispatch, with read-only `contents` permission. It checks out the SDK and its sibling repositories, installs the pinned documentation requirements, and runs the deterministic gates in a fixed order: docstring coverage, CLI reference currency, environment-variable documentation, AI reader currency, transcripts, contrast, shared-script copies, a strict MkDocs build, the page and built-site rules, spelling, offline internal links, and accessibility checks over the home page, one command page and one API page.

Pull requests from forks run the same read-only checks without secrets; no workflow uses `pull_request_target`.

## Sync pull requests

A push to `main` runs `docs-sync`. The workflow skips commits whose message contains the `[docs-sync]` marker so the bot's own merge does not loop.

The sync first runs the deterministic generators: CLI reference pages, updated transcripts where expected output changed, and the AI reader files. It then takes a snapshot of the public surface, meaning every exported name with its signature and every command-line flag, and compares it with the committed `docs-site/.surface.json`. When nothing changed, the workflow stops.

When the surface changed, the optional drafting agent can propose documentation edits. It reads only three CI settings: the `DOCS_LLM_URL` and `DOCS_LLM_MODEL` repository variables and the `DOCS_LLM_API_KEY` secret. If any of them is unset, the agent step is skipped and the pull request says that the change needs a person. No gateway provider, URL, model name or key is stored in the repository.

The agent makes a triage call to pick the pages that need work and then an edit call that returns exact-match replacements. A proposed replacement is dropped when its path is outside the allowed locations, the old text is absent or appears more than once, or the replacement changes nothing. The agent never writes repository files itself; `scripts/docs_sync.py` applies accepted edits.

`scripts/check_docs_diff.py --base HEAD` then guards the result. Only changes under `docs-site/`, `mkdocs.yml`, `CHANGELOG.md`, and docstring or comment changes in Python files are allowed; the guard compares the Python syntax tree with docstrings removed and fails on any other change. If a gate still fails, the sync opens its pull request as a draft for review. A person reviews the diff and merges it like any other change.

The workflow prefers a documentation bot GitHub App token so the pull request triggers `docs-check` automatically. When the App is not configured it falls back to `GITHUB_TOKEN`, and the pull request body explains that a person should run `docs-check` by hand or push an empty commit.

## Publishing and releases

A push to `main` and a tag matching `v*` run `docs-deploy`. The deploy job calls `docs-check` first, so nothing is published unless every gate passes again on that exact commit.

On `main`, the site deploys `latest` with Mike and makes `latest` the default version. On a tag `vX.Y.Z`, the site deploys a frozen version `X.Y` and moves the `stable` alias to it. Every deploy then runs `scripts/ensure_cname.py` to keep the `gh-pages` branch root containing a `CNAME` file for `docs.getplayback.dev`.

Each release tag needs an entry in `CHANGELOG.md`, and the release checklist notes that the frozen version is live under its version number. If a deployed site is broken despite passing gates, remove the affected version with `mike delete` or revert the change and let the workflow publish again.

## Shared scripts

The documentation checks are shared with the sibling repositories. `docs-kit.json` lists the SHA-256 hash of `scripts/check_docstrings.py` and `scripts/check_docs_diff.py`. `scripts/check_kit_copies.py` verifies the SDK copies against the manifest and checks the connector repository copies for the same bytes; when the examples repository copies are not present it prints a `NEEDS_EXAMPLES` notice instead of failing.

The connector repository carries copies of the two shared scripts and a docstring gate for its pull requests, and notifies the SDK repository when its `main` branch changes so the sync can run against the updated commit. When the examples repository carries the same copies, the copy check verifies them too.
