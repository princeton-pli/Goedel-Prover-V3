#!/usr/bin/env bash
# Install Lean 4.34.0 (through elan), Mathlib v4.34.0 and the Lean REPL into lean_server/ (needs
# network; about 11 GB). Everything stays inside lean_server/: elan and its toolchains in .elan/,
# the packages in .lake/packages/ (git checkouts at the commits pinned in lake-manifest.json), and
# Mathlib's precompiled files from its cache, so nothing is compiled from scratch but the REPL.
#
#   bash scripts/build_lean.sh
#   JOBS=8 bash scripts/build_lean.sh      # Lean threads for the build (default: all CPUs)
set -euo pipefail
cd "$(dirname "$0")/.."
ELAN_VERSION="${ELAN_VERSION:-v4.2.4}"
source lean_server/env.sh

if [[ ! -x "$ELAN_HOME/bin/elan" ]]; then
    tmp="$(mktemp -d)"
    trap 'rm -rf "$tmp"' EXIT
    curl -fsSL "https://github.com/leanprover/elan/releases/download/$ELAN_VERSION/elan-$(uname -m)-unknown-linux-gnu.tar.gz" \
        | tar xz -C "$tmp"
    "$tmp/elan-init" -y --no-modify-path --default-toolchain none
fi
cd lean_server
export LEAN_NUM_THREADS="${JOBS:-$(nproc)}"
lake exe cache get                            # clones the pinned packages, then Mathlib's cache
lake build @mathlib/+Mathlib @REPL/repl       # nothing left to compile in Mathlib; builds the REPL
lean --version
echo "Lean, Mathlib and the REPL are ready in lean_server/."
