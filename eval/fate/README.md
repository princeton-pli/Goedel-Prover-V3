# FATE-H and FATE-X evaluation

[FATE](https://github.com/frenzymath/FATE) (Formal Algebra Theorem Evaluation, MIT): abstract and
commutative algebra problems formalized in Lean, each one theorem ending in `sorry`.

| split | problems | level | upstream |
|---|---|---|---|
| `h` (FATE-H) | 100 | graduate exams | [`frenzymath/FATE-H@17967b3`](https://github.com/frenzymath/FATE-H/tree/17967b3118082adfba7c5a5fc03b5f4a53717b59) |
| `x` (FATE-X) | 100 | PhD qualifying exams and beyond | [`frenzymath/FATE-X@a6fb49e`](https://github.com/frenzymath/FATE-X/tree/a6fb49ee85fd05bb8ce9fc66e1c66797b5a0592d) |

FATE-H statements use Mathlib only. Each FATE-X problem sits in `namespace ProblemN` with the
definitions its statement needs. Task IDs are `fate_h_001` … `fate_x_100`, and the task's
declaration is the theorem's full name (e.g. `Problem51.adicCompletion_faithfullyFlat_iff`). Upstream
recommends against combining the two benchmarks, so they are separate splits.

## Source and Lean version

Both pins are upstream's latest release (1.2.0), written for Lean and Mathlib **v4.28.0**. Each
task is upstream's file with `import Aesop` and `set_option maxHeartbeats 0` added after
`import Mathlib`. The docstring (the informal statement) stays.

Seven statements were rewritten to compile on our **v4.34.0** stack (`overrides/`), each without
changing its meaning:

| problem | change |
|---|---|
| `fate_h_051` | `Finset.toSet` (removed) → the `Finset`-to-`Set` coercion |
| `fate_h_089`, `fate_h_098` | `Ideal.primeHeight` (now private) → `Ideal.height`, equal for prime ideals |
| `fate_h_093` | `sorry` indented under `by` |
| `fate_x_009` | `Subgroup.normalizer` now takes a `Set` |
| `fate_x_038` | `R[X] ⧸ Ideal.span {p}` → `AdjoinRoot p` (the same quotient, whose instance no longer resolves for `DualNumber k`); its module structure is `AdjoinRoot`'s own, which is the one the dropped instance defined |
| `fate_x_041` | `noncomputable` on a definition that uses `MvPolynomial.X` |

`prepare.py check` compiles every task with `-DautoImplicit=false` and requires the target to be
the only declaration using `sorry`; all 200 pass. Compiling one task takes about 1 minute and
3.3 GB.

Scoring is the statement guard (mini_lean/guard.py), whose fingerprint also freezes FATE-X's
definitions, then Comparator. Upstream's evaluation (FATE-Eval) only compiles the proof against
the statement, so our scores are at most theirs.

## Overlap with training data

Six problems are posed in the Nemotron AoPS training tasks (`fate_h_013`, `fate_h_025` part 1,
`fate_h_061`, `fate_h_082`, `fate_h_083` over hand-rolled `My*` classes, and the contrapositive of
`fate_x_014`); no main theorem is identical. None of these tasks is in our SFT data.
Training statements that prove only the main step of a problem, such as the Palomar declaration
behind `fate_h_083`, do not count as contamination.

## Usage

```bash
.venv/bin/python eval/fate/prepare.py build      # clone the pins, write .cache/fate/tasks (network)
.venv/bin/python eval/fate/prepare.py check --workers 16   # compile gate + fingerprints
RUN=.cache/fate/runs/goedel-prover-v3/h-budget2m
.venv/bin/python eval/fate/prepare.py manifest --split h --out $RUN/manifest.json
MODEL_PATH=<model dir> MANIFEST=$RUN/manifest.json bash scripts/run_local.sh
.venv/bin/python eval/putnambench/report.py $RUN
```

`--split x` runs FATE-X. `manifest --problems <id> ...` restricts a split to those problems and
`--samples k` repeats each k times. Runs use the inference setup and budget of PutnamBench
(2M completion tokens per attempt; `FEEDBACK=1` for check feedback; [budgets](../putnambench/README.md#budgets)),
and attempts that a run's deadline cut off are continued the same way
([runs with a deadline](../putnambench/README.md#runs-with-a-deadline)).
