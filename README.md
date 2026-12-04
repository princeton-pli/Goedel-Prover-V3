# Goedel-Prover-V3


<p align="center">
    <a href="https://princeton-pli.github.io/Goedel-Prover-V3" target="_blank" rel="noopener noreferrer">
        <img alt="website" src="https://img.shields.io/badge/website-website?logo=safari&logoColor=%23006CFF&labelColor=white&color=%23006CFF">
    </a>
</p>

Goedel-Prover-V3 is a Lean 4 theorem-proving agent. The model, fine-tuned from Qwen3.8-27B, works
like a coding agent: in a sandbox with only the statement file and a shell, it writes the proof,
compiles it with Lean, reads the errors and tries again, until it submits a proof. This repository
holds everything around the model:

- the agent harness ([mini-lean-agent](https://github.com/TomasOrtega/mini-lean-agent) with our
  model loop: forced close of cut-off thinking and summary compaction of long conversations);
- the scoring every attempt gets: a statement guard and
  [Comparator](https://github.com/leanprover/comparator), so a proof counts only for the
  original statement and the standard axioms;
- the evaluations we report (PutnamBench, FATE-H/FATE-X, ArXivLean), and a script to run the
  model on your own statements.

Coming soon: the data pipeline that produced our SFT data (statement preprocessing and
decontamination, the task store, and the student and teacher runs), and the training code

Models: [`PrincetonPLI/Goedel-Prover-V3`](https://huggingface.co/PrincetonPLI/Goedel-Prover-V3)
(bf16) and [`PrincetonPLI/Goedel-Prover-V3-FP8`](https://huggingface.co/PrincetonPLI/Goedel-Prover-V3-FP8).

Data: [`PrincetonPLI/Goedel-Prover-V3-train`](https://huggingface.co/datasets/PrincetonPLI/Goedel-Prover-V3-train)

## Repository map

| Path | What it holds |
|---|---|
| `mini_lean/` | the agent controller: the model client (`local_model*.py`), the Apptainer sandbox, the batch pool, the statement guard, Comparator, the task gate, continuation of stopped attempts |
| `scripts/` | setup scripts, the vLLM server and run launcher (`run_local.sh`), the shared inference setup, and `prepare_tasks.py` for your own statements |
| `lean_server/` | the Lake project pinned to Lean / Mathlib / REPL `v4.34.0`; every compile uses its build |
| `apptainer/` | the definition of the image every agent command runs in |
| `examples/` | three statements for a first run |
| `eval/` | PutnamBench, FATE and ArXivLean: task preparation, overrides for Lean 4.34, scoring ([putnambench](eval/putnambench/README.md), [fate](eval/fate/README.md), [arxivlean](eval/arxivlean/README.md)) |
| `tests/` | offline unit tests |
| `website/` | the project page, deployed to GitHub Pages from `main` by `.github/workflows/pages.yml` |

## Setup

You need Linux (x86-64 or aarch64) with NVIDIA GPUs and the CUDA 12.8 toolkit,
[Apptainer](https://apptainer.org) with fakeroot (or root), [uv](https://docs.astral.sh/uv/),
`git` and `curl`, and about 120 GB of disk for the Lean build, the image, the packed runtime and
one model. Run everything from the repository root, in order; every step needs network.

```bash
# 1. The controller's Python environment (.venv), with mini-lean-agent pinned to a commit
bash scripts/setup_mini_lean.sh

# 2. Lean 4.34.0, Mathlib v4.34.0 and the REPL, built in lean_server/ (~11 GB)
bash scripts/build_lean.sh

# 3. The agent image, .cache/lean-agent.sif, checked with the agent's mount flags
bash scripts/build_image.sh

# 4. Comparator, lean4export and landrun, built into .cache/comparator/bin
bash scripts/setup_comparator.sh

# 5. The packed Lean runtime the agents mount (~11 GB): lean_server/'s toolchain and libraries
#    without git metadata, build logs or any file naming a local path
.venv/bin/python -m mini_lean.tasks runtime --out .cache/runtime
.venv/bin/python -m mini_lean.sandbox pack .cache/runtime/runtime.json --out .cache/runtime-pack

# 6. vLLM in its own environment
uv venv --python 3.12 .cache/venv-vllm
uv pip install --python .cache/venv-vllm/bin/python --torch-backend cu128 'vllm==0.19.0' \
    'pillow>=13.0.0' 'certifi>=2026.10.19'

# 7. The model
.venv/bin/hf download PrincetonPLI/Goedel-Prover-V3 --local-dir models/Goedel-Prover-V3
```

Then set `CUDA_HOME` to the CUDA 12.8 toolkit (vLLM's kernels are compiled against it). Pack the
runtime again (step 5) after rebuilding `lean_server/`.

- **Sandbox.** Only an attempt's `/work` (the statement's `Main.lean` and `lean-toolchain`) is
  mounted writable, at `/work`; the toolchain and Mathlib are read-only. Commands run with no
  network, a clean environment, the account and groups renamed `user` and `group`, and the host
  named `node`; before an attempt starts, a probe checks that the container shows no account,
  machine or repository name. Each attempt's `/work` lives on local disk while it runs.
- **vLLM.** `scripts/vllm_server.sh` serves the model with Qwen3's reasoning parser, the
  qwen3_coder tool-call parser, prefix caching and a 262,144-token context, and checks the
  model, both environments, the image and mini-lean-agent before it starts. It is tested with
  vLLM 0.19.0 and torch 2.10 (cu128), the versions of our H100 runs.

## Quickstart

```bash
.venv/bin/python scripts/prepare_tasks.py examples/*.lean --out .cache/examples
MODEL_PATH=models/Goedel-Prover-V3 MANIFEST=.cache/examples/run/manifest.json \
    bash scripts/run_local.sh
```

`prepare_tasks.py` turns each statement into a task and gates it; `run_local.sh` starts one vLLM
server per four GPUs (`TP_SIZE`, `GPUS`), probes that the model answers with native tool calls,
and runs the manifest's attempts, 16 per server (`WORKERS`). Each attempt writes
`.cache/examples/run/NNNN/<task>-*/result.json` (`"proved": true` when the guard and Comparator
accept the proof), `candidate/Main.lean` and `trajectory.traj.json`. `PROBE_ONLY=1` only starts
the servers and probes them.

## Your own statements

A statement is a whole Lean file for Lean 4.34.0 and Mathlib v4.34.0, ending in the target
theorem with its proof `sorry`; helper definitions may come before it:

```lean
import Mathlib

/-- The sum of the first `n` odd numbers. -/
def oddSum (n : ℕ) : ℕ := ∑ i ∈ Finset.range n, (2 * i + 1)

theorem oddSum_eq_sq (n : ℕ) : oddSum n = n ^ 2 := by
  sorry
```

```bash
.venv/bin/python scripts/prepare_tasks.py my_statements/ --out .cache/mine --samples 4
MODEL_PATH=models/Goedel-Prover-V3 MANIFEST=.cache/mine/run/manifest.json bash scripts/run_local.sh
```

Inputs are `.lean` files, folders of them, or JSONL files of `{"name", "lean"}` rows (an optional
`"declaration"` names the target; otherwise it is the file's last theorem, with its namespace).

- **The gate.** Each statement must compile in the agent's image without `autoImplicit`, and the
  target must be its only declaration that uses `sorry`. `OUT/checks.md` lists the ones that
  fail, with Lean's errors; they are left out of the manifest. A passing statement's
  declaration fingerprint goes into its `task.json`, which is what makes its attempts scored.
  Statements that do not change keep their gate result; `--recheck` gates them again.
- **What the agent sees.** Only `Main.lean` and `lean-toolchain` under `/work`, with Lean and
  Mathlib and no network. It is told to replace the `sorry` with a complete proof.
- **Scoring.** The statement guard compiles the candidate in a fresh container and requires every
  declaration of the original file to keep its kind, elaborated type and (for definitions) value,
  no `sorry`, no axiom beyond `propext`, `Classical.choice` and `Quot.sound`, and no banned
  command (metaprogramming, `native_decide`, `axiom`, ...). Comparator then checks the candidate
  against the original file with its own export and the Lean kernel
  ([details](eval/putnambench/README.md#scoring-the-statement-guard-and-comparator)).
- **Troubleshooting.** A statement that fails the gate: read its section of `checks.md` (an
  unknown identifier on 4.34, a second `sorry`, a target that is not a theorem). Slow statements:
  the gate's `compile_seconds` raises the attempt's Lean limits. A run that stopped: start the
  same command again; unfinished attempts are picked up.

## Benchmarks

| benchmark | problems | guide |
|---|---|---|
| PutnamBench (wsolution) | 672 | [eval/putnambench](eval/putnambench/README.md) |
| FATE-H, FATE-X | 100 + 100 | [eval/fate](eval/fate/README.md) |
| ArXivLean (September, June and March 2026) | 53, 46, 41 | [eval/arxivlean](eval/arxivlean/README.md) |

Each benchmark's `prepare.py` builds its tasks at pinned upstream commits (with the statements
rewritten for Lean 4.34 in `overrides/`), gates them, and writes manifests for
`scripts/run_local.sh`. Our reported numbers are pass@4 at a budget of 2M completion
tokens per attempt (pass@1, 4M for ArXivLean) with check feedback (`FEEDBACK=1`). To reproduce
them, write the manifest with `--samples 4` (ArXivLean: `--samples 1`) and run
`scripts/run_local.sh` with `FEEDBACK=1` (ArXivLean: also `TOKEN_BUDGET=4000000`).

## Inference setup

Every run sources `scripts/inference_setup.sh`, so a result means the same thing everywhere. Each
value is an environment variable of `scripts/run_local.sh`.

| Setting | Value |
|---|---|
| model loop | forced close + drop-forced thinking + summary compaction at 180k tokens (`mini_lean/local_model_compaction.py` `SummaryModel`): a reply cut off inside its thinking is closed with Qwen3's thinking-budget sentence and finished; that cut thinking is then dropped from later requests; a conversation that reaches 180,000 tokens is replaced by the model's own summary |
| tokens per reply | `MAX_TOKENS=32768` |
| temperature | `TEMPERATURE=0.7` |
| budget per attempt | `TOKEN_BUDGET=2000000` completion tokens (every request counts, cut-off reasoning and summaries included), no step limit, 40 h wall clock as a safety net |
| check feedback | off: an attempt ends at its first submission. `FEEDBACK=1` lets the agent go on after a submission the guard rejects, with the reasons as feedback |
| Lean command limit | `COMMAND_TIMEOUT=300` s (raised for statements that compile slowly) |
| final check limit | `VERIFY_TIMEOUT=900` s (Comparator: twice that) |
| scoring | statement guard (`mini_lean/guard.py`), then Comparator on what the guard passed; `proved` needs both |

`HOURS=<h>` gives a run a deadline: no attempt starts that could not finish, and the attempts it
stops are continued later with `mini_lean/continue_runs.py`
([how](eval/putnambench/README.md#runs-with-a-deadline)). The scripts run on the current machine;
they can be wrapped in any scheduler's job.

## Hardware

- **Model servers.** The bf16 weights take 51 GiB: one server per four 80 GB GPUs (`TP_SIZE=4`)
  at the full 262,144-token context. We ran 16 concurrent attempts per such server at the 2M
  budget, which keeps their contexts inside the KV cache; an attempt that uses its whole budget
  takes about 12 h at that load. The FP8 checkpoint has about half the weight memory. It is
  possible to run inference on 1 GPU.
- **CPU and memory.** Lean compiles dominate: plan on 1–2 CPU cores and about 15 GB of RAM per
  concurrent attempt. `COMMAND_MEMORY=<MB>` caps the memory of each process a command starts.

## Development

```bash
uv run --locked python -m unittest discover -s tests -t . -p 'test_*.py'
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked prek install          # the pre-commit hooks of prek.toml, once per clone
```

Ruff checks common Python errors and import ordering, with a 100-character formatting target.
Commit `pyproject.toml` and `uv.lock` together when changing dependencies. GitHub Actions runs
the same hooks and the offline unit tests.

## Citation

```bibtex
@misc{park2026GoedelProverV3,
    title   = {Goedel-Prover-V3: A Frontier Lean Agent for Research-level Mathematics on a Single GPU},
    author  = {Simon Park and Tomas Ortega and Rodrigo Porto and Jui-Hui Chung and Yoonsang Lee and Yikai Wu and Qishuo Yin and Ayush Khaitan and Alex Kontorovich and Sanjeev Arora and Danqi Chen and Liam Fowl},
    year    = {2026},
    url     = {https://princeton-pli.github.io/Goedel-Prover-V3},
}

@article{ortega2026miniLeanagent,
    title   = {Do Theorem Provers Need Theorem-Proving Agents? mini-Lean-agent: A Coding-Agent Baseline for Lean},
    author  = {Tomas Ortega and Simon Park and Ayush Khaitan and Liam Fowl and Alex Kontorovich and Sanjeev Arora},
    journal = {arXiv preprint arXiv:2610.17331},
    url     = {https://arxiv.org/abs/2610.17331},
}
```

The agent harness is mini-Lean-agent; if you use this repository, please also cite it (Ortega et
al., *Do Theorem Provers Need Theorem-Proving Agents? mini-Lean-agent: A Coding-Agent Baseline for
Lean*, [arXiv:2610.17331](https://arxiv.org/abs/2610.17331); see its
[CITATION.cff](https://github.com/TomasOrtega/mini-lean-agent/blob/7911810e626cff81c0de4cbea697110623e6c010/CITATION.cff))
and mini-SWE-agent.

## License

The code and the models are released under the [Apache License 2.0](LICENSE). Third-party parts
keep their own licenses: see [NOTICE](NOTICE) (mini-lean-agent and mini-SWE-agent: MIT; the
Comparator patch: Apache 2.0; the benchmark statements and our overrides: PutnamBench's Apache
2.0, FATE's MIT, ArXivLean's CC BY-SA 4.0).
