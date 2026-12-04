#!/usr/bin/env bash
# Build the binaries mini_lean/comparator.py runs into .cache/comparator/bin (needs network):
# Comparator and lean4export at the tag of the task toolchain (default v4.34.0, the lean_server
# toolchain), built with that toolchain, and landrun from its main branch, as Comparator's README
# requires, built with a Go toolchain downloaded into the cache. Comparator is built with
# scripts/comparator-module-names.patch: the challenge and the solution are different modules, and
# Lean puts the module name into private and hygienic names and into `panic!` messages, so without
# it the same private helper, auxiliary proof or `panic!` differs between the two. Then run
# Comparator's own tests with the real landrun (the nanoda cases fail without nanoda).
#
#   bash scripts/setup_comparator.sh
#   LEAN_VERSION=4.34.0 GO_VERSION=1.24.9 bash scripts/setup_comparator.sh
set -euo pipefail
cd "$(dirname "$0")/.."

LEAN_VERSION="${LEAN_VERSION:-4.34.0}"
GO_VERSION="${GO_VERSION:-1.24.9}"
SRC="$PWD/.cache/comparator-src"
BIN="$PWD/.cache/comparator/bin"
PATCH="$PWD/scripts/comparator-module-names.patch"
LEAN_BIN="$PWD/lean_server/.elan/toolchains/leanprover--lean4---v$LEAN_VERSION/bin"
[[ -x "$LEAN_BIN/lake" ]] || { echo "FAIL: no Lean $LEAN_VERSION toolchain at $LEAN_BIN; run bash scripts/build_lean.sh" >&2; exit 1; }
mkdir -p "$SRC" "$BIN"

fetch() {  # fetch REPO REV: clone or update .cache/comparator-src/<name>, check out REV
    local name; name="$(basename "$1")"
    [[ -d "$SRC/$name" ]] || git clone -q "https://github.com/$1.git" "$SRC/$name"
    git -C "$SRC/$name" fetch -q --tags origin
    git -C "$SRC/$name" checkout -q "$2"
    echo "$name: $(git -C "$SRC/$name" rev-parse --short HEAD) ($2)"
}

# landrun, from main.
fetch Zouuup/landrun origin/main
if [[ ! -x "$SRC/go/bin/go" ]]; then
    GO_ARCH=amd64
    [[ "$(uname -m)" == aarch64 ]] && GO_ARCH=arm64
    curl -fsSL "https://go.dev/dl/go$GO_VERSION.linux-$GO_ARCH.tar.gz" | tar xz -C "$SRC"
fi
(
    cd "$SRC/landrun"
    GOPATH="$SRC/gopath" GOCACHE="$SRC/gocache" GOTOOLCHAIN=local \
        "$SRC/go/bin/go" build -o "$BIN/landrun" ./cmd/landrun
)

# Comparator and the lean4export it pins, at the toolchain's tag.
fetch leanprover/comparator "v$LEAN_VERSION"
(
    cd "$SRC/comparator"
    git checkout -q -- . && git apply "$PATCH"
    PATH="$LEAN_BIN:$PATH" lake build lean4export comparator
    cp .lake/build/bin/comparator .lake/packages/lean4export/.lake/build/bin/lean4export "$BIN/"
)
echo "binaries in $BIN: $(ls "$BIN" | tr '\n' ' ')"

cd "$SRC/comparator"
PATH="$LEAN_BIN:$PATH" COMPARATOR_LANDRUN="$BIN/landrun" COMPARATOR_LEAN4EXPORT="$BIN/lean4export" \
    lean --run runtests.lean | tail -25 || true
