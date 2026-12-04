#!/usr/bin/env bash
# Serve the model on this machine's GPUs and run the tasks of a manifest with the inference setup
# of scripts/inference_setup.sh. Run from the repository root:
#
#   MODEL_PATH=<model dir> MANIFEST=<run>/manifest.json bash scripts/run_local.sh
#   MODEL_PATH=<model dir> PROBE_ONLY=1 bash scripts/run_local.sh     # start, probe, stop
#
# Manifests come from scripts/prepare_tasks.py (your own statements) or eval/*/prepare.py manifest
# (benchmarks). Results go to OUT (default: the manifest's folder): OUT/<row>/, each attempt with
# its result.json, trajectory and candidate. Starting the same command again picks up the
# rows that are not done, including the ones an earlier run left unfinished; OUT keeps the setup
# it was started with (OUT/setup.txt), and a run with another setup is refused.
#
# Servers: GPUS (default: every visible GPU) split into servers of TP_SIZE GPUs (default 4: four
# 80 GB GPUs keep the contexts of 16 agents in the KV cache at the full 262k context), each with
# its own pool of WORKERS agents (default 16). Each agent also needs about 2 CPUs and 16 GB of RAM while it
# compiles. HOURS (optional) stops the run after that many hours: no task starts that could not
# finish in time, and attempts cut short are continued by mini_lean/continue_runs.py.
#
# A model already served elsewhere: API_BASE=<url ending in /v1> and SERVED_NAME=<model name>
# use that server instead of starting one (no GPUs needed here).
#
# The setup (scripts/inference_setup.sh): FEEDBACK=1 for unlimited check feedback; any of its
# variables can be overridden.
set -euo pipefail
cd "$(dirname "$0")/.."

source scripts/inference_setup.sh
fail() { echo "FAIL: $*" >&2; exit 1; }
PROBE_ONLY="${PROBE_ONLY:-0}"
MANIFEST="${MANIFEST:-}"
[[ "$PROBE_ONLY" == 1 || -f "$MANIFEST" ]] || fail "set MANIFEST to a manifest file (got '${MANIFEST}')"
WORKERS="${WORKERS:-16}"
[[ -x .venv/bin/python ]] || fail "controller environment missing; run bash scripts/setup_mini_lean.sh"
[[ -f .cache/lean-agent.sif ]] || fail "Lean image missing; run bash scripts/build_image.sh"

STAMP="$(date +%Y%m%d-%H%M%S)"
if [[ -n "$MANIFEST" ]]; then
    MANIFEST="$(realpath "$MANIFEST")"
    OUT="$(realpath -m "${OUT:-$(dirname "$MANIFEST")}")"
else
    OUT="$(realpath -m "${OUT:-.cache/mini-lean/probe}")"
fi
mkdir -p "$OUT"
SETUP="model=${SERVED_NAME:-Goedel-Prover-v3} check_feedback=$CHECK_FEEDBACK"
SETUP+=" token_budget=$TOKEN_BUDGET steps=$STEPS seconds=$SECONDS_PER_TASK max_tokens=$MAX_TOKENS"
SETUP+=" temperature=$TEMPERATURE command_timeout=$COMMAND_TIMEOUT verify_timeout=$VERIFY_TIMEOUT"
SETUP+=" comparator=$([[ -n "$COMPARATOR" ]] && echo on || echo off)"
if [[ "$PROBE_ONLY" != 1 ]]; then
    if [[ -f "$OUT/setup.txt" ]]; then
        [[ "$(cat "$OUT/setup.txt")" == "$SETUP" ]] || fail "$OUT was started with another setup:
  $(cat "$OUT/setup.txt")
now:
  $SETUP"
    else
        echo "$SETUP" > "$OUT/setup.txt"
    fi
fi
DEADLINE=()
if [[ -n "${HOURS:-}" ]]; then
    DEADLINE=(--deadline "$(( $(date +%s) + ${HOURS%.*} * 3600 - 120 ))")
fi
echo "out=$OUT workers=$WORKERS/server hours=${HOURS:-none}"
echo "setup: $SETUP"

BASES=() VLLM_PIDS=()
if [[ -n "${API_BASE:-}" ]]; then
    SERVED_NAME="${SERVED_NAME:?API_BASE needs SERVED_NAME, the served model name}"
    code="$(curl -s -o /dev/null -w '%{http_code}' "$API_BASE/models" || true)"
    [[ "$code" != 000 ]] || fail "no server answers at $API_BASE"
    BASES=("$API_BASE")
    export MSWEA_SILENT_STARTUP=1 MSWEA_GLOBAL_CONFIG_DIR="$PWD/.cache/mini-lean/config"
    COMPILE_CACHE=""
else
    if [[ -z "${GPUS:-}" ]]; then
        GPUS="${CUDA_VISIBLE_DEVICES:-$(nvidia-smi --query-gpu=index --format=csv,noheader | paste -sd,)}"
    fi
    IFS=, read -ra ALL_GPUS <<< "$GPUS"
    TP_SIZE="${TP_SIZE:-4}"
    (( ${#ALL_GPUS[@]} >= TP_SIZE && ${#ALL_GPUS[@]} % TP_SIZE == 0 )) \
        || fail "${#ALL_GPUS[@]} GPUs ($GPUS) do not split into servers of TP_SIZE=$TP_SIZE"
    SERVERS=$(( ${#ALL_GPUS[@]} / TP_SIZE ))
    SERVER_DIR="$OUT/servers/$STAMP"
    source scripts/vllm_server.sh
fi

stop_servers() {
    local pid
    for pid in "${VLLM_PIDS[@]}"; do kill "$pid" 2>/dev/null || true; done
    for pid in "${VLLM_PIDS[@]}"; do
        for _ in $(seq 1 60); do kill -0 "$pid" 2>/dev/null || break; sleep 1; done
    done
    [[ -z "$COMPILE_CACHE" ]] || rm -rf "$COMPILE_CACHE"
}
trap stop_servers EXIT

if [[ -z "${API_BASE:-}" ]]; then
    # Each server runs start_vllm in its own subshell (its GPUs, log and compile caches) and
    # leaves "<base> <pid>" in SERVER_DIR/s<i>/server; the servers load in parallel.
    starters=()
    for (( i = 0; i < SERVERS; i++ )); do
        dir="$SERVER_DIR/s$i" cache="$COMPILE_CACHE/s$i"
        mkdir -p "$dir" "$cache/vllm" "$cache/triton"
        gpus="$(IFS=,; echo "${ALL_GPUS[*]:$(( i * TP_SIZE )):$TP_SIZE}")"
        (
            export CUDA_VISIBLE_DEVICES="$gpus" VLLM_CACHE_ROOT="$cache/vllm" TRITON_CACHE_DIR="$cache/triton"
            SERVER_DIR="$dir"
            start_vllm
            echo "$BASE $VLLM_PID" > "$dir/server"
        ) > "$dir/start.log" 2>&1 &
        starters+=($!)
        echo "server $i: GPUs $gpus, log $dir/vllm.log"
        sleep 15  # distinct free ports, and the first weight reads start apart
    done
    for (( i = 0; i < SERVERS; i++ )); do
        if wait "${starters[$i]}"; then
            read -r base pid < "$SERVER_DIR/s$i/server"
            BASES+=("$base") VLLM_PIDS+=("$pid")
            echo "server $i up: $base"
        else
            tail -20 "$SERVER_DIR/s$i/start.log" >&2
            fail "server $i did not start"
        fi
    done
    for BASE in "${BASES[@]}"; do probe_vllm; done
fi
[[ "$PROBE_ONLY" == 1 ]] && { echo "PROBE_ONLY=1: done"; exit 0; }

pools=()
for (( i = 0; i < ${#BASES[@]}; i++ )); do
    (
        .venv/bin/python -m mini_lean.pool \
            --manifest "$MANIFEST" --out "$OUT" --reclaim \
            --api-base "${BASES[$i]}" --model "$SERVED_NAME" \
            --workers "$WORKERS" "${DEADLINE[@]}" \
            --seconds "$SECONDS_PER_TASK" --min-seconds "$MIN_SECONDS" \
            --steps "$STEPS" --token-budget "$TOKEN_BUDGET" --max-tokens "$MAX_TOKENS" \
            --check-feedback "$CHECK_FEEDBACK" \
            --command-timeout "$COMMAND_TIMEOUT" --command-memory "$COMMAND_MEMORY" \
            --verify-timeout "$VERIFY_TIMEOUT" ${TEMPERATURE:+--temperature "$TEMPERATURE"} \
            ${COMPARATOR:+--comparator "$COMPARATOR"} 2>&1 || echo "pool exited with $?"
    ) | sed -u "s/^/[s$i] /" &
    pools+=($!)
    sleep 5  # pools started together would all reclaim at once
done
for pid in "${pools[@]}"; do wait "$pid" || true; done
