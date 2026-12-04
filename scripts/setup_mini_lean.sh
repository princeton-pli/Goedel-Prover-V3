#!/usr/bin/env bash
# The controller's Python environment (.venv): the locked dependencies with the mini-lean extra,
# which pins mini-lean-agent to a commit (pyproject.toml). Caches stay under .cache/.
set -euo pipefail
cd "$(dirname "$0")/.."
export UV_CACHE_DIR="${UV_CACHE_DIR:-$PWD/.cache/uv}"
export UV_PYTHON_INSTALL_DIR="${UV_PYTHON_INSTALL_DIR:-$PWD/.cache/python}"
uv sync --locked --extra mini-lean
.venv/bin/python -c "import minileanagent"
echo 'Python setup complete.'
