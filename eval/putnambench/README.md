# PutnamBench evaluation

[PutnamBench](https://github.com/trishullab/PutnamBench) (Lean 4, **wsolution**: the answer is
substituted into the statement): 672 Putnam problems, run with mini-lean-agent on this
repository's Lean / Mathlib **v4.34.0** stack.

## Source and Lean version

No PutnamBench release targets v4.34. Upstream `main` at
[`a635813`](https://github.com/trishullab/PutnamBench/tree/a635813f5edf297d928f9bd5ef8324a26bdde09c)
(2026-10-06) pins Mathlib **v4.33.1**.

Each task is upstream's file after PutnamBench's own `rewrite_solutions.py`, normalised as
follows:

1. Keep Mathlib's import, upstream's `open`s and its helper definitions.
2. Add `import Aesop` and `set_option maxHeartbeats 0`.
3. Drop the `--` answer comments.
4. Write the proof as `:= by sorry`.

The docstring (the informal statement) stays. The informal solution is never shown to the agent.

Six problems were rewritten by hand to compile on 4.34; see [`overrides/`](overrides/).
`prepare.py build` uses `overrides/<problem>.lean` in place of the upstream file and records
`"override"` in its `task.json`.

## Running it

Prerequisites: the [setup](../../README.md#setup) of the top-level README, with the model
downloaded.

```bash
# 1. Clone the pinned commit and write .cache/putnambench/tasks/* (needs network)
.venv/bin/python eval/putnambench/prepare.py build

# 2. Compile gate + statement fingerprints (-DautoImplicit=false, as in upstream's lakefile);
#    about 1 minute and 4 GB of RAM per problem and worker
.venv/bin/python eval/putnambench/prepare.py check --workers 16
#    -> .cache/putnambench/checks.md lists every failure with its Lean errors

# 3. The run: pass@1 at a 2M-token budget per attempt
RUN=.cache/putnambench/runs/goedel-prover-v3/full-budget2m
.venv/bin/python eval/putnambench/prepare.py manifest --out $RUN/manifest.json
MODEL_PATH=<model dir> MANIFEST=$RUN/manifest.json bash scripts/run_local.sh

# 4. Score (works mid-run too: unfinished episodes are "pending")
.venv/bin/python eval/putnambench/report.py $RUN
```

With check feedback (the "+ resume" setting: an attempt goes on after a submission the guard
rejects, with the reasons as feedback, until a submission passes or the budget runs out):

```bash
RUN=.cache/putnambench/runs/goedel-prover-v3/full-feedback-budget2m
.venv/bin/python eval/putnambench/prepare.py manifest --out $RUN/manifest.json
FEEDBACK=1 MODEL_PATH=<model dir> MANIFEST=$RUN/manifest.json bash scripts/run_local.sh
```

`manifest --samples k` repeats each problem k times in a row (the copies share the server's
prefix cache), and the report then gives pass@1 through pass@k with the unbiased estimator.
`manifest --problems <id> ...` runs only those problems. Starting the same command again picks up
the problems that are not done; a run folder keeps the setup it was started with
(`scripts/run_local.sh` refuses another one).

Outputs follow the mini-lean layout. `RUN/NNNN/<problem>-*/` holds `trajectory.traj.json`,
`result.json`, `candidate/Main.lean` and `candidate/Check.lean` (what the guard compiled).
`RUN/report/` holds `summary.json`, `episodes.csv` and `README.md`, and `RUN/servers/` the vLLM
logs.

## Budgets

The model loop and the scoring are the inference setup of `scripts/inference_setup.sh`
([README](../../README.md#inference-setup)): forced close, drop-forced thinking and summary
compaction at 180k tokens, 32,768 tokens per reply, temperature 0.7. Each attempt gets 2,000,000
completion tokens (`TOKEN_BUDGET`; every request counts, cut-off reasoning and summaries
included), no step limit, and a 40 h wall clock as a safety net. The agent is never told its
budget.

On 4 H100-80GB GPUs per bf16 server (262,144-token context), we ran 16 attempts per server
(`WORKERS=16`): they keep their contexts inside the server's KV cache, so the prefix cache holds
and an attempt's speed does not depend on the load. An attempt that uses its whole budget takes
about 12 h at that load (about 48 completion tokens/s per attempt); proved ones end much sooner.

### Runs with a deadline

`HOURS=<h>` stops a run after h hours: no problem starts that could not finish in time, and an
attempt still running at the deadline is stopped below its token budget. Such attempts are
continued by a continuation run `RUN-continue<k>`, which picks each one up where it stopped, with
the same model and settings (`mini_lean/continuation.py`: the conversation, the model's
compaction state and token count, and `/work`, rebuilt by rerunning the commands of a step that
was cut):

```bash
.venv/bin/python -m mini_lean.continue_runs $RUN --apply      # -> $RUN-continue1/manifest.json
MODEL_PATH=<same model> MANIFEST=$RUN-continue1/manifest.json bash scripts/run_local.sh
```

Repeat until nothing is left to continue. `report.py RUN` scores each row by its latest attempt
and counts an attempt still waiting for its continuation as pending.

## Scoring: the statement guard and Comparator

Compiling a file proves nothing about the original statement, so every task carries a
fingerprint and `mini_lean/run.py` scores it with `mini_lean/guard.py`, then runs Comparator on
the candidates the guard passed. An episode is **proved** (`result.json: "proved": true`) when
all of the following hold in a fresh container and Comparator accepts:

1. The candidate compiles.
2. Every declaration of the original file (the theorem and any helper `def`/`abbrev`) exists
   with the same kind and the same elaborated type. Definitions must also keep the same value.
3. No declaration in the file depends on `sorryAx`.
4. The theorem uses no axiom beyond `propext`, `Classical.choice` and `Quot.sound`. This rules
   out `native_decide` and new `axiom`s.
5. The candidate's code (outside comments and strings) has none of `sorry`, `admit`,
   `sorryAx`, `axiom`, `native_decide`, `unsafe`, `implemented_by`, `extern`, `run_cmd`,
   `run_elab`, `run_meta`, `elab`, `elab_rules`, `macro`, `macro_rules`, `syntax`. Helper
   lemmas before the theorem are allowed.

The fingerprint comes from the gate, in the same check file. The guard appends a Lean command
that writes the declaration listing to a file named by a fresh random marker, so a candidate
cannot print a passing listing of its own. Rule 5 closes what the fingerprint cannot see, a file
that redefines Lean's own commands; `report.py` applies it again to every saved
`candidate/Main.lean` and lists the rows it rejected.

**Comparator** (`mini_lean/comparator.py`) is the trusted second check. Lean FRO's checker builds
the challenge and the candidate with Lake in a landrun sandbox, exports the theorem's dependency
closure from each with lean4export, compares the statement and every declaration it uses,
checks the axioms, and replays the candidate into the Lean kernel. It reads nothing the
candidate's own elaboration could forge. It runs on the host with the toolchain and libraries of
the task's runtime (the same build the container mounts), from the binaries that
`bash scripts/setup_comparator.sh` builds into `.cache/comparator/bin` (`COMPARATOR=` skips it).
A check takes about 3–5 minutes.

The agent's exit status is reported next to the verdict. A `Submitted` episode can still fail
the guard; the report counts these as `guard_failures_after_submit`. Attempts stopped by the wall
clock (`RunDeadline`) or the context window (`ContextExceeded`) still get the final check.

## Files

| file | role |
|---|---|
| `prepare.py` | `build` / `check` / `manifest` |
| `report.py` | proved counts, pass@k, exit statuses, per-episode CSV (also scores FATE runs) |
| `overrides/` | the six problems rewritten for 4.34 |
| `../../mini_lean/guard.py` | the statement guard, used by `mini_lean/run.py` for any task with `"guard"` in its `task.json` |
| `../../mini_lean/tasks.py` | the compile gate shared with the other benchmarks and `scripts/prepare_tasks.py` |

Generated data lives in `.cache/putnambench/` (gitignored): the clone, `tasks/`, `runtime.json`
(read-only mounts of `lean_server/`; episodes use its pack), `checks.json` and `checks.md`.
