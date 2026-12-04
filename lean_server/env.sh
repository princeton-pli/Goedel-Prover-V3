# Source this before using this project's Lean 4.34 / Mathlib build: `source lean_server/env.sh`
# Keeps elan's toolchains and the Mathlib cache inside lean_server/.
LEAN_SERVER_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export LEAN_SERVER_DIR
export ELAN_HOME="$LEAN_SERVER_DIR/.elan"
export MATHLIB_CACHE_DIR="$LEAN_SERVER_DIR/.cache/mathlib"
export XDG_CACHE_HOME="$LEAN_SERVER_DIR/.cache"
export PATH="$ELAN_HOME/bin:$PATH"
