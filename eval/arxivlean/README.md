# ArXivLean evaluation

[ArXivLean September 2026](https://huggingface.co/datasets/MathArena/arxivlean-0926)
(MathArena, CC BY-SA 4.0): 53 conjectures from September 2026 arXiv papers, each a frozen
Mathlib-only definition `arxivleanConjecture : Prop` with its helper definitions. The task is
**prove or disprove**: a solution keeps the definitions unchanged and ends in exactly one of

```lean
theorem arxivlean_proof : arxivleanConjecture := by ...
theorem arxivlean_disproof : Not arxivleanConjecture := by ...
```

The runs use mini-lean-agent with the inference setup shared with PutnamBench, on this
repository's Lean / Mathlib **v4.34.0** stack. There are three splits:

| split | problems | |
|---|---|---|
| `all` | 53 | every problem of the dataset at revision `e346a99` |
| `resolved` | 29 | problems some MathArena leaderboard model proved (23) or disproved (6) |
| `unresolved` | 24 | problems no leaderboard model resolved |

The [June 2026 edition](#june-2026-edition) is easier and proof-only. `EDITION=0626` selects it
for `prepare.py` (and `EDITION=0326` the March 2026 edition, 41 problems, also proof-only);
September (`0926`) is the default.

## Source and Lean version

`prepare.py build` downloads the dataset and MathArena's graded outputs
([arxivlean-0926_outputs](https://huggingface.co/datasets/MathArena/arxivlean-0926_outputs),
five models, one attempt each) at pinned revisions and checks their SHA-256.

MathArena grades on Lean **4.34.1** with Mathlib `d13f23b`. That commit is Mathlib `v4.34.0`
(ours) plus one commit that only bumps `lean-toolchain`, so the library is the same. Lean
4.34.1 adds `BitVec.ofNatClamp` and its lemmas, fixes a `bv_decide` simproc and fixes runtime
reference counting; none of it changes how the statements elaborate. `prepare.py validate`
replays MathArena's graded submissions through our scoring on 4.34.0 to confirm that the two
stacks agree.

Each task directory holds:

| file | content | seen by the agent |
|---|---|---|
| `Main.lean` | the definitions, then `theorem arxivlean_proof : arxivleanConjecture := by sorry` (MathArena's neutral template) | yes |
| `Disproof.lean` | the same file ending in `theorem arxivlean_disproof : Not arxivleanConjecture := by sorry` | no |
| `task.json` | provenance, MathArena's verdicts, the instruction, and both fingerprints after `check` | no |

Both files are the dataset's formal statement with:

1. `import Mathlib`, then `import Aesop` and `set_option maxHeartbeats 0` (the PutnamBench header);
2. the informal statement as the docstring of `arxivleanConjecture`;
3. the branch theorem, ending in `sorry`.

A file in `overrides/<problem>.lean` takes the place of the dataset's formal statement (for
statements rewritten to compile on 4.34) and is recorded as `"override"` in `task.json`.

## Protocol and scoring

The agent gets MathArena's prove-or-disprove instruction (`INSTRUCTION` in `prepare.py`, stored in
`task.json` and sent by `mini_lean/run.py` in place of the default "Replace the sorry"): keep the
definitions, choose exactly one of the two theorems, and a proof of `P ∨ ¬P` does not count. It
also names the guard's ban on metaprogramming commands, which MathArena does not have. The
protected declaration named in the prompt is `arxivleanConjecture`. The informal statement is
the docstring; the initial theorem does not reveal which branch is true.

Scoring is the shared guard and Comparator ([PutnamBench
rules](../putnambench/README.md#scoring-the-statement-guard-and-comparator)) with one change: the
task has a fingerprint per branch (`guard` and `alternatives` in `task.json`). The guard picks the
branch whose theorem the candidate declares, fails a candidate that declares both or neither, and
checks it against that branch's fingerprint; Comparator then checks it against that branch's file
(`Main.lean` or `Disproof.lean`). A problem is resolved when either branch is accepted; `report.py`
records the direction.

A disproof can rest on a slip in the formalization rather than refute the paper; it is scored as
the leaderboard scores it.

## MathArena reference

One attempt per model, $100 per attempt and no time limit (our runs: 2M completion tokens per
attempt):

| model | resolved |
|---|---|
| Claude-Opus-5.5 (high) | 25 |
| GPT-6 Astra (max) | 20 |
| GPT-6.1 Sol (max) | 19 |
| DeepSeek-V4.1-Flash (Max) | 3 |
| Qwen3.8-2.4T-A95B | 1 |

Together they resolve 29 problems; the six disproofs are problems 4, 11, 17, 27, 28 and 48.
`build` writes each model's verdict per problem to `.cache/arxivlean/matharena.json`, and the
`report` lists it next to ours.

## Overlap with training data

The problems come from arXiv papers of 2026. We checked our training statements and SFT sets
against them and found no exact duplicate or direct variant of any of them.

## June 2026 edition

[ArXivLean June 2026](https://huggingface.co/datasets/MathArena/arxivlean-0626) (revision
`1ced46a`; graded outputs
[arxivlean-0626_outputs](https://huggingface.co/datasets/MathArena/arxivlean-0626_outputs) at
`ca0359c`, 14 models, one attempt each): 46 theorems from June 2026 arXiv papers. It is
**proof-only**: each problem is one theorem ending in `sorry` (two also open namespaces), and
only a proof counts. A task holds `Main.lean` (our header, the problem's `open` lines, the
informal statement as the theorem's docstring, then the theorem) and `task.json`, as for
PutnamBench: no `Disproof.lean`, mini-lean's default instruction, and the guard and Comparator
check the theorem. Problem IDs are `arxivlean_0626_<nn>`, and everything is written to
`.cache/arxivlean-0626/` in the layout below.

MathArena graded it on Lean / Mathlib **v4.31.0** (Aristotle on 4.28.0), three releases before
ours. A statement that no longer elaborates on 4.34 gets a faithful rewrite in
`overrides/<problem>.lean`. One does: problem 30 writes the coefficient `MvPolynomial.coeff m p`
as `p.coeff m`, since `AddMonoidAlgebra` (and so `MvPolynomial`) became a structure whose
`coeff` field replaced the old function. `validate` assembles each submission as MathArena's grader did (the
helpers its run added with `add_to_file`, then its last Lean block with the theorem header
replaced by the formal statement) and scores it on 4.34. An accepted proof can fail there from
Mathlib renames alone, so `validate.md` is read for statement problems, not proof drift.

| split | problems | |
|---|---|---|
| `all` | 46 | every problem of the dataset at revision `1ced46a` |
| `resolved` | 40 | problems some MathArena leaderboard model proved |
| `unresolved` | 6 | problems 11, 15, 17, 23, 29 and 38 |

| model | proved | model | proved |
|---|---|---|---|
| AlephProver | 40 | Claude-Opus-4.8 (max) | 11 |
| GPT-6 Astra (max) | 30 | Gemini 3.7 Flash | 10 |
| Qwen3.8-Max | 21 | Gemini 3.8 Flash | 9 |
| GPT-5.6-Sol (max, via Codex) | 18 | Claude-Fable-5 (max) | 7 |
| Claude-Opus-5 (max) | 15 | Gemini 3.1 Pro Preview | 5 |
| Muse Spark 1.3 | 13 | GLM 5.2 | 4 |
| Aristotle | 12 | Step 3.7 Flash | 0 |

Ten problems (1, 6, 7, 10, 13, 16, 21, 39, 40 and 43) were proved by at least 9 of the 14
models; GLM 5.2 proved 1, 7, 21 and 43. GPT-6 Astra, the one model on both leaderboards, proved
30 of 46 here and resolved 20 of 53 in September.

## Running it

Prerequisites: the [setup](../../README.md#setup) of the top-level README, with the model
downloaded. `build` writes the same `runtime.json` as PutnamBench, so attempts use the same
packed runtime.

```bash
# 1. Download the dataset and MathArena's outputs, write .cache/arxivlean/tasks/* (needs network)
.venv/bin/python eval/arxivlean/prepare.py build

# 2. Compile gate of both branches (-DautoImplicit=false), then MathArena's submissions through
#    the guard and Comparator
.venv/bin/python eval/arxivlean/prepare.py check --workers 16      # -> checks.md
.venv/bin/python eval/arxivlean/prepare.py validate --workers 16   # -> validate.md

# 3. The run (pass@1; --samples 4 for pass@1 to pass@4)
RUN=.cache/arxivlean/runs/goedel-prover-v3/all-budget2m
.venv/bin/python eval/arxivlean/prepare.py manifest --split all --out $RUN/manifest.json
MODEL_PATH=<model dir> MANIFEST=$RUN/manifest.json bash scripts/run_local.sh

# 4. Score (works mid-run too: unfinished episodes are "pending")
.venv/bin/python eval/arxivlean/report.py $RUN
```

For June 2026, put `EDITION=0626` in front of the `prepare.py` commands (everything goes to
`.cache/arxivlean-0626/`); `validate` scores 644 submissions there:

```bash
EDITION=0626 .venv/bin/python eval/arxivlean/prepare.py build
EDITION=0626 .venv/bin/python eval/arxivlean/prepare.py check --workers 16
RUN=.cache/arxivlean-0626/runs/goedel-prover-v3/all-budget2m
EDITION=0626 .venv/bin/python eval/arxivlean/prepare.py manifest --split all --out $RUN/manifest.json
MODEL_PATH=<model dir> MANIFEST=$RUN/manifest.json bash scripts/run_local.sh
.venv/bin/python eval/arxivlean/report.py $RUN
```

`check` passes a task when each branch compiles, each branch's only `sorry` is its own theorem,
and the two fingerprints of a prove-or-disprove task agree on every other declaration; a branch
that compiles only with `autoImplicit` is reported as such (an unknown name became a bound
variable). `manifest` refuses problems that have not passed, and puts the unresolved problems
first so the longest episodes do not form the tail. Budgets, check feedback (`FEEDBACK=1`) and
continuation after a deadline are as for PutnamBench
([budgets](../putnambench/README.md#budgets)).

## Files

| file | role |
|---|---|
| `prepare.py` | `build` / `check` / `validate` / `manifest` |
| `report.py` | resolved counts by direction, pass@k, per-problem verdicts next to MathArena's |
| `overrides/` | statements rewritten for 4.34 |

Generated data lives in `.cache/arxivlean/` for September and `.cache/arxivlean-0626/` for June
(gitignored): `hf/` (the pinned downloads), `tasks/`, `runtime.json`, `prepared.json`,
`matharena.json`, `checks.json`/`checks.md`, `validate.json`/`validate.md` and `runs/`.
