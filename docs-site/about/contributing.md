---
title: Contributing
---

# Contributing

This page reproduces the SDK contributing guide and explains how the documentation site is built and updated.

## Contributing guide

--8<-- "CONTRIBUTING.md:3:10"

Questions go to oss@grapine.ai, and security problems go to the [security policy](security.md).

--8<-- "CONTRIBUTING.md:14:33"

See [Replay](../concepts/replay.md) for the current `Replay` API.

--8<-- "CONTRIBUTING.md:42:43"

## Building and updating the documentation

The documentation source lives in `docs-site/`. Install the tooling and work on it from the repository root:

```text
python -m pip install -r requirements-docs.txt
mkdocs serve
mkdocs build --strict
```

`mkdocs build --strict` must pass; it checks links, anchors and snippet paths. The command-line reference pages under `docs-site/reference/cli/` are generated from the real argument parsers. Regenerate them with `python scripts/gen_cli_docs.py` and check for stale pages with `python scripts/gen_cli_docs.py --check`; never edit the generated CLI pages by hand.

Check environment-variable documentation and the written pages with:

```text
python scripts/check_env_docs.py
python -m unittest tests.test_docs_pages
```

Several pages include source files with `pymdownx.snippets` instead of copying them: `CHANGELOG.md`, `LICENSE`, `NOTICE`, `SECURITY.md`, `CONTRIBUTING.md`, and the connector's `DATA_WE_RECEIVE.md` and `SECURITY.md`. Edit those source files, not the included text.

## Review and release

See [Contributing to the docs](../CONTRIBUTING-DOCS.md) for how documentation changes are reviewed and released.
