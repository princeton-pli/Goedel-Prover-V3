#!/usr/bin/env bash
# Build the Apptainer image every agent command runs in, .cache/lean-agent.sif (about 900 MB):
# Debian with bash, git, curl, g++, ripgrep and Lean 4.34.0 in /opt/lean (runs mount this
# project's Lean and Mathlib build from lean_server/ over it). Needs network and Apptainer with
# fakeroot (or run as root). Then checks the image with the agent's mount flags on an example task.
#
#   bash scripts/build_image.sh
set -euo pipefail
cd "$(dirname "$0")/.."
export APPTAINER_CACHEDIR="$PWD/.cache/apptainer/cache" APPTAINER_TMPDIR="$PWD/.cache/apptainer/tmp"
mkdir -p "$APPTAINER_CACHEDIR" "$APPTAINER_TMPDIR" .cache/apptainer/downloads
if [[ -e .cache/lean-agent.sif ]]; then
    echo ".cache/lean-agent.sif exists; remove it to build it again" >&2
    exit 1
fi
# The Lean release, checked against the SHA-256 GitHub publishes for it.
if [[ "$(uname -m)" == aarch64 ]]; then
    asset=lean-4.34.0-linux_aarch64.tar.zst
    sha256=40b04fdb7fb849d3c80e10c3bbeebc7b7354b6d3f07450b9168c2149b40d2a82
else
    asset=lean-4.34.0-linux.tar.zst
    sha256=caaa98356098c85dc0fcbbd28e1ec66f39eb6551829972b752ff20e1286b646b
fi
archive=.cache/apptainer/downloads/lean-4.34.0.tar.zst
if [[ ! -f "$archive" ]]; then
    curl -fL --retry 3 --connect-timeout 15 \
        "https://github.com/leanprover/lean4/releases/download/v4.34.0/$asset" -o "$archive.partial"
    mv "$archive.partial" "$archive"
fi
printf '%s  %s\n' "$sha256" "$archive" | sha256sum --check
fakeroot=(--fakeroot)
[[ "$(id -u)" == 0 ]] && fakeroot=()
apptainer build "${fakeroot[@]}" .cache/lean-agent.sif apptainer/lean-agent.def
# The agent's mount flags and isolation, with the image's own Lean.
task=.cache/mini-lean/preflight-task
mkdir -p "$task"
printf 'theorem two : 1 + 1 = 2 := by\n  sorry\n' > "$task/Main.lean"
echo leanprover/lean4:v4.34.0 > "$task/lean-toolchain"
.venv/bin/python -m mini_lean.run --preflight-only --task "$task" --output-root .cache/mini-lean/preflight
