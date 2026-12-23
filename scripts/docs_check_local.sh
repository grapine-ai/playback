#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PYTHON="${PYTHON:-python}"

if ! command -v "$PYTHON" >/dev/null 2>&1; then
  echo "docs_check_local: python interpreter not found: $PYTHON" >&2
  exit 2
fi

if ! "$PYTHON" -c "import mkdocs" >/dev/null 2>&1; then
  echo "docs_check_local: $PYTHON cannot import mkdocs; activate the docs environment, install requirements-docs.txt, or set PYTHON" >&2
  exit 2
fi

run() {
  echo "+ $*"
  "$@"
}

run "$PYTHON" scripts/check_docstrings.py
run "$PYTHON" scripts/gen_cli_docs.py --check
run "$PYTHON" scripts/check_env_docs.py
run "$PYTHON" scripts/gen_llms_txt.py --check
run "$PYTHON" scripts/run_transcripts.py
run "$PYTHON" scripts/check_contrast.py
run "$PYTHON" scripts/check_kit_copies.py
run "$PYTHON" -m mkdocs build --strict
run "$PYTHON" scripts/check_pages.py --require-site

if command -v lychee >/dev/null 2>&1; then
  run lychee --offline --no-progress 'site/**/*.html'
else
  echo "docs_check_local: lychee not installed; skipping offline link check"
fi

if command -v codespell >/dev/null 2>&1; then
  run codespell docs-site mkdocs.yml
else
  echo "docs_check_local: codespell not installed; skipping spelling check"
fi

run "$PYTHON" scripts/a11y_check.py

echo "docs_check_local: OK"
