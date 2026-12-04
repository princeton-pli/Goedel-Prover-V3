# Sourced by scripts/run_local.sh (bash, set -euo pipefail, cwd = repository root).
# Sets the environment, checks the stack, and defines start_vllm / probe_vllm / stop_vllm.
# Callers set SERVER_DIR (logs) before sourcing; compile caches go to a temporary directory.
#
#   MODEL_PATH   the model directory (e.g. a download of PrincetonPLI/Goedel-Prover-V3)
#   SERVED_NAME  the name requests use and trajectories record (default Goedel-Prover-V3)
#   VLLM_VENV    the vLLM environment (default .cache/venv-vllm)
#   CUDA_HOME    the CUDA toolkit vLLM's kernels are compiled with (required)
#   TP_SIZE      GPUs per server (tensor parallel)

ROOT="$PWD"
MODEL_PATH="${MODEL_PATH:?set MODEL_PATH to the model directory}"
SERVED_NAME="${SERVED_NAME:-Goedel-Prover-V3}"
VLLM_VENV="${VLLM_VENV:-$ROOT/.cache/venv-vllm}"
TP_SIZE="${TP_SIZE:-4}"
# One 262k-token stream needs ~16 GiB of KV cache beside the 51 GiB of bf16 weights.
MAX_MODEL_LEN="${MAX_MODEL_LEN:-262144}"
GPU_MEM_UTIL="${GPU_MEM_UTIL:-0.93}"
# Splits <think> into the response's `reasoning` field; the client sends it back, so the chat
# template keeps past thinking.
REASONING_PARSER="${REASONING_PARSER:-qwen3}"
# Agent turns resend the whole conversation. vLLM 0.19 marks prefix caching for the hybrid (Gated
# DeltaNet) layers experimental ('align' mode); warm and cold greedy outputs were identical, at
# 2.8x the throughput with 32 agents.
PREFIX_CACHING="${PREFIX_CACHING:-1}"
: "${SERVER_DIR:?SERVER_DIR must be set before sourcing vllm_server.sh}"
: "${CUDA_HOME:?set CUDA_HOME to the CUDA 12.8 toolkit}"

fail() { echo "FAIL: $*" >&2; exit 1; }

export XDG_CACHE_HOME="$ROOT/.cache/xdg" HF_HOME="$ROOT/.cache/hf"
export FLASHINFER_WORKSPACE_BASE="$ROOT/.cache/flashinfer"
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 PYTHONUNBUFFERED=1
export PATH="$CUDA_HOME/bin:$PATH"
# FlashInfer's JIT runs `ninja` from PATH; without it TP allreduce-norm fusion is disabled.
export PATH="$VLLM_VENV/bin:$PATH"
export LD_LIBRARY_PATH="$CUDA_HOME/lib64:${LD_LIBRARY_PATH:-}"
export LIBRARY_PATH="$CUDA_HOME/lib64:${LIBRARY_PATH:-}"  # flashinfer JIT links -lcudart
export TRITON_PTXAS_PATH="$CUDA_HOME/bin/ptxas"
# Triton builds a C launcher against Python.h once CUDA graphs are on.
export CPATH="$("$VLLM_VENV/bin/python" -c 'import sysconfig;print(sysconfig.get_paths()["include"])')${CPATH:+:$CPATH}"
export VLLM_ALLOW_LONG_MAX_MODEL_LEN=1 OMP_NUM_THREADS=8
export MSWEA_MODEL_RETRY_STOP_AFTER_ATTEMPT=3 MSWEA_SILENT_STARTUP=1
export MSWEA_GLOBAL_CONFIG_DIR="$ROOT/.cache/mini-lean/config"
mkdir -p "$SERVER_DIR" "$XDG_CACHE_HOME" "$HF_HOME" "$FLASHINFER_WORKSPACE_BASE"

[[ -f "$MODEL_PATH/config.json" ]] || fail "model missing: $MODEL_PATH"
[[ -x "$VLLM_VENV/bin/vllm" ]] || fail "vLLM environment missing: $VLLM_VENV"
[[ -x .venv/bin/python ]] || fail "controller environment missing; run bash scripts/setup_mini_lean.sh"
[[ -f .cache/lean-agent.sif ]] || fail "Lean image missing: .cache/lean-agent.sif; run bash scripts/build_image.sh"
command -v apptainer >/dev/null || fail "apptainer not on PATH"
[[ -f "$CUDA_HOME/lib64/libcudart.so" ]] || fail "libcudart.so missing under $CUDA_HOME"
[[ "$(command -v nvcc)" == "$CUDA_HOME/bin/nvcc" ]] || fail "nvcc is $(command -v nvcc)"
.venv/bin/python -c "import minileanagent" || fail "mini-lean-agent missing; run bash scripts/setup_mini_lean.sh"
nvidia-smi --query-gpu=index,name,memory.total --format=csv,noheader

# vLLM and Triton compile caches: per launch (never load a stale AOT cache) and on local disk.
# stop_vllm removes them; callers that set their own EXIT trap remove COMPILE_CACHE there.
COMPILE_CACHE="$(mktemp -d "${TMPDIR:-/tmp}/vllm-compile.XXXXXX")"
export VLLM_CACHE_ROOT="$COMPILE_CACHE/vllm" TRITON_CACHE_DIR="$COMPILE_CACHE/triton"
mkdir -p "$VLLM_CACHE_ROOT" "$TRITON_CACHE_DIR"
trap 'rm -rf "$COMPILE_CACHE"' EXIT  # until the caller sets its own

start_vllm() {  # extra `vllm serve` flags...; sets BASE and VLLM_PID
    local port
    port="$(.venv/bin/python -c 'import socket;s=socket.socket();s.bind(("",0));print(s.getsockname()[1])')"
    BASE="http://127.0.0.1:$port/v1"
    echo "model=$MODEL_PATH tp=$TP_SIZE max_model_len=$MAX_MODEL_LEN prefix_caching=$PREFIX_CACHING $*"
    local caching=()
    [[ "$PREFIX_CACHING" == "1" ]] && caching=(--enable-prefix-caching)
    "$VLLM_VENV/bin/vllm" serve "$MODEL_PATH" \
        --served-model-name "$SERVED_NAME" \
        --host 127.0.0.1 --port "$port" \
        --tensor-parallel-size "$TP_SIZE" \
        --gpu-memory-utilization "$GPU_MEM_UTIL" \
        --max-model-len "$MAX_MODEL_LEN" \
        --gdn-prefill-backend triton \
        --enable-auto-tool-choice --tool-call-parser qwen3_coder \
        ${REASONING_PARSER:+--reasoning-parser "$REASONING_PARSER"} \
        "${caching[@]}" "$@" \
        > "$SERVER_DIR/vllm.log" 2>&1 &
    VLLM_PID=$!
    local i
    for i in $(seq 1 180); do
        kill -0 "$VLLM_PID" 2>/dev/null || { tail -40 "$SERVER_DIR/vllm.log"; fail "vLLM died"; }
        curl -sf "${BASE%/v1}/health" >/dev/null && break
        [[ $i -eq 180 ]] && { tail -40 "$SERVER_DIR/vllm.log"; fail "vLLM /health timeout"; }
        sleep 10
    done
    echo "vLLM up after $((i * 10)) s"
    grep -h "GPU KV cache size\|Maximum concurrency\|Mamba cache mode\|Prefix caching" \
        "$SERVER_DIR/vllm.log" | sed 's/^.*\] //' || true
}

stop_vllm() {
    if [[ -n "${VLLM_PID:-}" ]]; then
        kill "$VLLM_PID" 2>/dev/null || true
        wait "$VLLM_PID" 2>/dev/null || true
        VLLM_PID=""
    fi
    rm -rf "$COMPILE_CACHE"
}

probe_vllm() {  # the agent needs native tool_calls; the trajectory format needs `reasoning`
    .venv/bin/python - "$BASE" "$SERVED_NAME" <<'PROBE' || fail "tool-call probe"
import sys
from minisweagent.models.utils.actions_toolcall import BASH_TOOL
import requests
base, model = sys.argv[1:]
reply = requests.post(f"{base}/chat/completions", timeout=900, json={
    "model": model, "max_tokens": 8192, "tools": [BASH_TOOL],
    "messages": [{"role": "user", "content": "Use the bash tool to run `echo hi`."}],
}).json()
message = reply["choices"][0]["message"]
print("probe finish_reason:", reply["choices"][0]["finish_reason"], "usage:", reply.get("usage"))
print("probe reasoning chars:", len(message.get("reasoning") or ""))
print("probe tool_calls:", message.get("tool_calls"))
sys.exit(0 if message.get("tool_calls") else 1)
PROBE
}
