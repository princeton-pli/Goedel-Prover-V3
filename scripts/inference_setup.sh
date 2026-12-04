# Sourced by scripts/run_local.sh: the one inference setup of every evaluation run. Every value can
# be overridden through the environment.
#
# Model loop (fixed): forced close + drop-forced thinking + summary compaction at 180k tokens
# (mini_lean/local_model_compaction.py SummaryModel).
# Scoring: the statement guard (mini_lean/guard.py) on every attempt, then Comparator
# (mini_lean/comparator.py) on candidates the guard passed, with the binaries in COMPARATOR
# (default .cache/comparator/bin, from scripts/setup_comparator.sh; COMPARATOR= skips it).
# Budgets: 32,768 tokens per reply, temperature 0.7, 300 s per Lean command (mini_lean/pool.py
# raises it for tasks that compile slowly) and 900 s for the final check. Per attempt:
# TOKEN_BUDGET=2000000 completion tokens (every request counts, cut-off reasoning and summaries
# included), no step limit, and a 40 h wall clock as a safety net.
#
# Check feedback: FEEDBACK=1 lets the agent go on after a submission the statement guard rejects,
# with the guard's reasons as the submit command's output, until a submission passes or the budget
# ends (mini_lean/run.py --check-feedback unlimited). Off by default: an attempt ends at its first
# submission.
#
# Sets SETUP_SUFFIX, the run-name suffix: -feedback with FEEDBACK=1, then -budget<B> with a token
# budget (e.g. -budget2m).

TOKEN_BUDGET="${TOKEN_BUDGET:-2000000}"  # 0: no limit
STEPS="${STEPS:-0}"  # 0: no limit
SECONDS_PER_TASK="${SECONDS_PER_TASK:-144000}"  # as mini_lean/continue_runs.py SECONDS
MIN_SECONDS="${MIN_SECONDS:-3600}"
MAX_TOKENS="${MAX_TOKENS:-32768}"
TEMPERATURE="${TEMPERATURE-0.7}"  # empty: the server's default
COMMAND_TIMEOUT="${COMMAND_TIMEOUT:-300}"
VERIFY_TIMEOUT="${VERIFY_TIMEOUT:-900}"
COMMAND_MEMORY="${COMMAND_MEMORY:-0}"  # MB per process a command starts; 0: no cap
COMPARATOR="${COMPARATOR-$PWD/.cache/comparator/bin}"

SETUP_SUFFIX=""
case "${FEEDBACK:-0}" in
    0) CHECK_FEEDBACK=0 ;;
    1) CHECK_FEEDBACK=unlimited SETUP_SUFFIX+="-feedback" ;;
    *) echo "FAIL: FEEDBACK must be 0 or 1" >&2; exit 1 ;;
esac
if (( TOKEN_BUDGET > 0 )); then
    if (( TOKEN_BUDGET % 1000000 == 0 )); then SETUP_SUFFIX+="-budget$(( TOKEN_BUDGET / 1000000 ))m"
    elif (( TOKEN_BUDGET % 1000 == 0 )); then SETUP_SUFFIX+="-budget$(( TOKEN_BUDGET / 1000 ))k"
    else SETUP_SUFFIX+="-budget$TOKEN_BUDGET"; fi
fi
