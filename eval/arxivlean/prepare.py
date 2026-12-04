"""Build ArXivLean (MathArena) mini-lean tasks, gate them on Lean 4.34, replay MathArena's graded
submissions through our scoring, and write run manifests.

`EDITION` (environment) selects the edition: `0926` (September 2026, the default, written to
.cache/arxivlean), `0626` (June 2026, written to .cache/arxivlean-0626) or `0326` (March 2026,
written to .cache/arxivlean-0326).

September 2026 is prove-or-disprove. Each problem is a frozen Mathlib-only definition
`arxivleanConjecture : Prop` (with its helper definitions), and a solution ends in exactly one of
`theorem arxivlean_proof : arxivleanConjecture` or `theorem arxivlean_disproof : Not
arxivleanConjecture`. A task's Main.lean is the neutral template MathArena gives its agents (the
proof branch, ending in `sorry`); Disproof.lean holds the other branch and never reaches the
agent. The guard and Comparator check a candidate against the branch it declares
(mini_lean/guard.py, mini_lean/run.py), and task.json carries the prove-or-disprove instruction.

June and March 2026 are proof-only: each problem is one theorem (with any `open` lines) ending in
`sorry`. Main.lean is that statement with the informal statement as its docstring; the agent gets
the default instruction, and the guard and Comparator check the theorem as for PutnamBench.

`build` (network): downloads the dataset and MathArena's published outputs at pinned
revisions, checks their SHA-256, and writes one task per problem. A file in
`overrides/<problem>.lean` replaces the dataset's formal statement (for statements rewritten to
compile on 4.34; one listed in MANUAL_REWRITES changes more than the Lean version needs and is
recorded as a "manual rewrite"). `matharena.json` records which leaderboard models resolved each problem, and
in which direction.

`check`: the gate of mini_lean/tasks.py on both branches of every task (compiles with
`-DautoImplicit=false` in the agent's image and runtime). A task passes when both compile, each
branch's only `sorry` is its target, and the two fingerprints agree on every other declaration;
both fingerprints then go into task.json. A branch that fails only without autoImplicit is
reported as such. Failures are listed in `checks.md`.

`validate` (after `check`): scores every MathArena submission with the guard and, where
the guard passes, Comparator, on our Lean 4.34.0 stack, and lists where the verdict differs from
MathArena's grade (`validate.md`). A proof-only submission is first assembled as MathArena's
grader does: the helpers its run added with `add_to_file`, then its last Lean block with the
theorem header replaced by the formal statement.

`manifest`: a `mini_lean.pool` manifest for `all`, `resolved` (problems some leaderboard model
proved or disproved) or `unresolved`, optionally only `--problems`, each problem repeated
`--samples` times in a row.
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))

from mini_lean.tasks import (  # noqa: E402
    IMAGE,
    TOOLCHAIN,
    checked_runtime,
    gate,
    write_runtime,  # noqa: E402
)

PARQUET = "data/train-00000-of-00001.parquet"
EDITIONS = {
    "0926": {
        "protocol": "prove_or_disprove",
        "out": ".cache/arxivlean",
        "dataset": {
            "repository": "MathArena/arxivlean-0926",
            "revision": "e346a992a3da17797bc2ea616f5fca0e7d61570b",  # 2026-10-16
            "file": PARQUET,
            "sha256": "2b4e322b38e416af477668a1cb9b02ab40dffaa2daedf8cd844b398c7c6fc746",
        },
        "outputs": {
            "repository": "MathArena/arxivlean-0926_outputs",
            "revision": "1f0871bd4e193ccdc98bb5206be33f35ce84849e",  # 2026-10-16
            "file": PARQUET,
            "sha256": "29abdcf4ca7a430efa6de4f0eae7431925a27f4e129837630bae9743f3b0a15c",
        },
    },
    "0626": {
        "protocol": "prove",
        "out": ".cache/arxivlean-0626",
        "dataset": {
            "repository": "MathArena/arxivlean-0626",
            "revision": "1ced46a1d45d57c6de242d51c0baf574b96022ea",  # 2026-09-11
            "file": PARQUET,
            "sha256": "0bc14398faf9fe0f108effbafecdca589793fc0db56fe359c3b7b26b14860c9a",
        },
        "outputs": {
            "repository": "MathArena/arxivlean-0626_outputs",
            "revision": "ca0359c1b3e40a096492861fa456b3a0edb37b8f",  # 2026-10-14
            "file": PARQUET,
            "sha256": "c047cfaad45232b550452f56bedb623ace044705fd849ae9ab1264c490960d30",
        },
    },
    "0326": {
        "protocol": "prove",
        "out": ".cache/arxivlean-0326",
        "dataset": {
            "repository": "MathArena/arxivlean-0326",
            "revision": "91c29253c8cc3fcb08392ae93210e3b094134639",  # 2026-05-15
            "file": PARQUET,
            "sha256": "77776aa34e5e8b8b1b787f75237e276d45d544277f500dcbd5c165d55eeed518",
        },
        "outputs": {
            "repository": "MathArena/arxivlean-0326_outputs",
            "revision": "47c34bc76c06596e0010c5c15a93c23ca9f082ed",  # 2026-09-11
            "file": PARQUET,
            "sha256": "8b860f55a6c9e26961e51eac66cf79ec756ee2462b5dae89a4350c98579b750a",
        },
    },
}
EDITION = os.environ.get("EDITION") or "0926"
if EDITION not in EDITIONS:
    raise SystemExit(f"unknown EDITION={EDITION}; one of {', '.join(EDITIONS)}")
PROTOCOL = EDITIONS[EDITION]["protocol"]
DATASET, OUTPUTS = EDITIONS[EDITION]["dataset"], EDITIONS[EDITION]["outputs"]
OUT = ROOT / EDITIONS[EDITION]["out"]
SPLITS = ("all", "resolved", "unresolved")
CONJECTURE = "arxivleanConjecture"
# Branch theorem -> (its statement, the file holding it in the task directory).
BRANCHES = {
    "arxivlean_proof": (CONJECTURE, "Main.lean"),
    "arxivlean_disproof": (f"Not {CONJECTURE}", "Disproof.lean"),
}
HEAD = "import Mathlib\nimport Aesop\nset_option maxHeartbeats 0\n"
# Data-segment limit (MB) per Lean process in `check` and `validate`, so one runaway proof is
# killed instead of using up the machine's memory. `import Mathlib` alone exceeds 8 GB of it,
# although a compile's resident memory is about 2 GB.
COMMAND_MEMORY = 16384
# MathArena's prove-or-disprove instruction, adapted to the mini-lean workspace.
INSTRUCTION = """Prove or disprove the conjecture arxivleanConjecture in Main.lean.
The frozen definition arxivleanConjecture is the original conjecture P; its docstring states it
informally. Do not infer from the task or from the initial theorem in Main.lean whether P is true
or false.

Keep every supplied definition unchanged, add any helper lemmas you need, and end Main.lean with
EXACTLY ONE of these theorems:
  theorem arxivlean_proof : arxivleanConjecture := by
    <proof of P>
OR
  theorem arxivlean_disproof : Not arxivleanConjecture := by
    <proof of the negation of the entire P>

The theorem name is your verdict. A proof of the disjunction Or P (Not P) does not resolve P.
No sorry, admit, new axioms, native_decide, metaprogramming commands (macro, syntax, elab, ...),
changed definitions or extra hypotheses."""


def sha256(data):
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode()).hexdigest()


def write_json(path, data):
    """Write JSON atomically: another process gating the same task never reads half a file."""
    temporary = path.with_name(f".{path.name}.{os.getpid()}")
    temporary.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    os.replace(temporary, path)


def problem_id(index):
    return f"arxivlean_{EDITION}_{index:02}"


def download(spec, directory):
    """The pinned Hugging Face file `spec`, downloaded once into `directory` and hash-checked."""
    path = directory / spec["repository"].replace("/", "--") / spec["file"]
    if not path.is_file() or sha256(path.read_bytes()) != spec["sha256"]:
        path.parent.mkdir(parents=True, exist_ok=True)
        url = "https://huggingface.co/datasets/{repository}/resolve/{revision}/{file}".format(
            **spec
        )
        subprocess.run(["curl", "-fsSL", "--retry", "2", "-o", str(path), url], check=True)
        if sha256(path.read_bytes()) != spec["sha256"]:
            raise SystemExit(f"{spec['repository']}@{spec['revision'][:7]} changed; review it")
    return path


def read_parquet(path, columns=None):
    import pyarrow.parquet as pq

    return pq.read_table(path, columns=columns).to_pylist()


def realign(rows, outputs):
    """The dataset rows, each with the source paper MathArena's outputs give its problem and the
    dataset's title for that paper (None if it lists none): in the March 2026 dataset, the source,
    title and authors columns are not aligned with the problems."""
    source = {int(r["problem_idx"]): r["source"] for r in outputs}
    titles = {r["source"]: r["title"] for r in rows}
    for row in rows:
        paper = source.get(row["problem_idx"], row["source"])
        if paper != row["source"]:
            row.pop("arxiv_id", None)
            row |= {"source": paper, "title": titles.get(paper)}
    return rows


def submission_code(text):
    """The Lean code of a MathArena answer: its one ```lean block (MathArena's own rule)."""
    blocks = re.findall(r"```lean\s*\n(.*?)```", text, re.DOTALL | re.IGNORECASE)
    if "```" in text and len(blocks) != 1:
        return None
    return blocks[0] if blocks else text


def verdict(code):
    """The branch a Lean file declares (MathArena's rule), or None unless exactly one."""
    from mini_lean.guard import code as lean_code

    found = [
        n for n in BRANCHES for _ in re.finditer(rf"(?m)^\s*theorem\s+{n}\s*:", lean_code(code))
    ]
    return found[0] if len(found) == 1 else None


def branches(formal, problem):
    """{branch: file}: the frozen definitions under our header, the informal statement as the
    docstring of arxivleanConjecture, and the branch theorem ending in `sorry`."""
    lines = formal.strip("\n").splitlines()
    imports = [line for line in lines if line.startswith("import ")]
    if imports != ["import Mathlib"]:
        raise ValueError(f"unexpected imports {imports}")
    body = "\n".join(line for line in lines if not line.startswith("import ")).strip("\n")
    header = f"def {CONJECTURE} : Prop :="
    if body.count(header) != 1 or re.search(r"-/\s*\n" + re.escape(header), body):
        raise ValueError(f"expected one undocumented `{header}`")
    if "/-" in problem or "-/" in problem:
        raise ValueError("the informal statement contains a comment delimiter")
    if re.search(r"\bsorry\b", body):
        raise ValueError("the frozen definitions contain sorry")
    body = body.replace(header, f"/--\n{problem.strip()}\n-/\n{header}")
    return {
        name: f"{HEAD}\n{body}\n\ntheorem {name} : {target} := by\n  sorry\n"
        for name, (target, _) in BRANCHES.items()
    }


def proof_file(formal, problem):
    """(theorem, Main.lean) of a proof-only problem: the statement under our header, with the
    informal statement as the theorem's docstring."""
    lines = formal.strip("\n").splitlines()
    imports = [line for line in lines if line.startswith("import ")]
    if imports not in ([], ["import Mathlib"]):
        raise ValueError(f"unexpected imports {imports}")
    body = "\n".join(line for line in lines if not line.startswith("import ")).strip("\n")
    theorems = list(re.finditer(r"(?m)^theorem\s+([^\s(){}\[\]:]+)", body))
    if len(theorems) != 1:
        raise ValueError(f"expected one theorem, found {[t[1] for t in theorems]}")
    if len(re.findall(r"\bsorry\b", body)) != 1 or not re.search(r":=\s*by\s+sorry\s*$", body):
        raise ValueError("expected the theorem to end in `:= by sorry`, its only sorry")
    if "/-" in body or "/-" in problem or "-/" in problem:
        raise ValueError("unexpected comment delimiter")
    start = theorems[0].start()
    body = f"{body[:start]}/--\n{problem.strip()}\n-/\n{body[start:]}"
    return theorems[0][1], f"{HEAD}\n{body}\n"


def task_branches(metadata):
    """{theorem: (its statement, the file holding it)}: both branches of a prove-or-disprove
    task, else the task's one theorem in Main.lean."""
    if metadata.get("protocol") == "prove_or_disprove":
        return BRANCHES
    return {metadata["declaration"]: (None, "Main.lean")}


# Overrides that go beyond a Lean or Mathlib version change, with what was rewritten.
MANUAL_REWRITES = {
    "arxivlean_0326_12": "`=O[atTop]` -> `=O[Filter.atTop]`: the statement uses `atTop` without `open Filter`",
}


def statement(row):
    """(formal statement, overridden) of a dataset row: `overrides/<problem>.lean` if present."""
    override = HERE / "overrides" / f"{problem_id(row['problem_idx'])}.lean"
    return (override.read_text(), True) if override.is_file() else (row["formal_statement"], False)


# MathArena's proof-only grading (src/matharena/tools/lean_execution.py in eth-sri/matharena).
LEAN_BLOCK = re.compile(r"```(?:lean)?\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)
BY = re.compile(r":=\s*by\b")
DECLARED = re.compile(
    r"(?m)^\s*(?:theorem|lemma|def|definition|abbrev|opaque|instance)\s+([A-Za-z_][\w.']*)"
)


def added_helpers(messages):
    """The code of every `add_to_file` call the tool accepted, in order."""
    calls, blocks = {}, []
    for m in messages:
        if m.get("tool_name") != "add_to_file":
            continue
        if m.get("role") == "assistant" and m.get("type") == "tool_call":
            arguments = m.get("arguments") or {}
            if isinstance(arguments, str):
                arguments = json.loads(arguments)
            calls[m.get("tool_call_id")] = arguments.get("code", "").strip()
        elif m.get("role") == "tool_response":
            if str(m.get("content") or "").splitlines()[:2] == ["### Added To File ###", "True"]:
                blocks.append(calls.pop(m.get("tool_call_id"), ""))
    return "\n\n".join(b for b in blocks if b)


def latest_blocks(blocks):
    """The blocks without any that a later block redeclares (MathArena's deduplication)."""
    seen, kept = set(), []
    for block in reversed([b for b in blocks if b.strip()]):
        names = {
            n for n in DECLARED.findall(block) if re.search(rf"\b{re.escape(n)}\b[\s\S]*:=", block)
        }
        if names & seen:
            continue
        seen |= names
        kept.append(block.strip())
    return kept[::-1]


def matharena_proof(answer, formal, messages):
    """A proof-only answer as MathArena's grader compiles it, without imports: the accepted
    `add_to_file` helpers, then the last Lean block with its final theorem's header replaced by
    the formal statement's. None without a theorem to align."""
    blocks = LEAN_BLOCK.findall(answer)
    text = blocks[-1].strip() if blocks else answer
    start = text.rfind("\ntheorem")
    if start == -1 and text.lstrip().startswith("theorem"):
        start = text.find("theorem")
    if start == -1:
        return None
    prefix, theorem = text[:start].strip(), text[start:].strip()
    proof, header = BY.search(theorem), BY.search(formal)
    if proof is None or header is None:
        return None
    theorem = formal[: header.start()].rstrip() + "\n" + theorem[proof.start() :]
    submitted = "\n\n".join(b for b in (prefix, theorem) if b)
    code = "\n\n".join(latest_blocks([added_helpers(messages), submitted]))
    return "\n".join(line for line in code.splitlines() if not line.lstrip().startswith("import "))


def leaderboard(outputs):
    """{problem_idx: {model: {"correct", "verdict"}}} from MathArena's graded outputs."""
    board = {}
    for row in outputs:
        if PROTOCOL == "prove":
            found = "proof" if row["answer"] else None
        else:
            found = verdict(submission_code(row["answer"] or "") or "")
        board.setdefault(int(row["problem_idx"]), {})[row["model_name"]] = {
            "correct": bool(row["correct"]),
            "verdict": found,
        }
    return board


def build(args):
    out = Path(args.out).resolve()
    outputs = read_parquet(
        download(OUTPUTS, out / "hf"), ["problem_idx", "model_name", "answer", "correct", "source"]
    )
    rows = realign(read_parquet(download(DATASET, out / "hf")), outputs)
    board = leaderboard(outputs)
    tasks, prepared, summary = out / "tasks", [], []
    for row in sorted(rows, key=lambda r: r["problem_idx"]):
        pid = problem_id(row["problem_idx"])
        formal, overridden = statement(row)
        if PROTOCOL == "prove":
            declaration, text = proof_file(formal, row["problem"])
            files = {declaration: text}
        else:
            declaration, files = CONJECTURE, branches(formal, row["problem"])
        models = board.get(row["problem_idx"], {})
        resolved = sorted({m["verdict"] for m in models.values() if m["correct"]})
        meta = {
            "declaration": declaration,
            "problem_id": pid,
            "problem_idx": row["problem_idx"],
            "arxiv_id": row.get("arxiv_id") or row["source"],
            "title": row["title"],
            "tier": "resolved" if resolved else "unresolved",
            "matharena_verdicts": resolved,
            "protocol": PROTOCOL,
            **({"instruction": INSTRUCTION} if PROTOCOL == "prove_or_disprove" else {}),
            "source": f"{DATASET['repository']}@{DATASET['revision'][:7]} problem {row['problem_idx']}",
            "normalisation": (["override"] if overridden else [])
            + (["manual rewrite"] if overridden and pid in MANUAL_REWRITES else []),
            **({"manual_rewrite": MANUAL_REWRITES[pid]} if overridden and pid in MANUAL_REWRITES else {}),
            "compile_toolchain": TOOLCHAIN,
            "task_sha256": sha256("".join(files.values())),
        }  # fmt: skip
        task = tasks / pid
        task.mkdir(parents=True, exist_ok=True)
        for name, (_, filename) in task_branches(meta).items():
            (task / filename).write_text(files[name])
        (task / "lean-toolchain").write_text(TOOLCHAIN + "\n")
        old = task / "task.json"
        if old.is_file():  # keep a gate result only while the files it checked are unchanged
            previous = json.loads(old.read_text())
            if previous.get("task_sha256") == meta["task_sha256"]:
                keep = ("guard", "alternatives", "compile_seconds")
                meta |= {k: previous[k] for k in keep if k in previous}
        write_json(old, meta)
        prepared.append(meta)
        summary.append({"problem_id": pid, "arxiv_id": meta["arxiv_id"], "models": models})
    write_runtime(out)
    (out / "prepared.json").write_text(json.dumps(prepared, indent=2, ensure_ascii=False) + "\n")
    (out / "matharena.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps({
        "tasks": len(prepared),
        "resolved": sum(m["tier"] == "resolved" for m in prepared),
        "disproved": sum("arxivlean_disproof" in m["matharena_verdicts"] for m in prepared),
        "overrides": sum("override" in m["normalisation"] for m in prepared),
        "manual_rewrites": sum("manual rewrite" in m["normalisation"] for m in prepared),
        "gated": sum("guard" in m for m in prepared),
        "out": str(out),
    }))  # fmt: skip


def gate_branch(environment, text, name, timeout):
    """(reasons, listing, output) for one branch file: the gate of mini_lean/tasks.py, and a
    prove-or-disprove branch must also define the conjecture."""
    reasons, listing, output = gate(environment, text, name, timeout)
    if listing is not None and name in BRANCHES:
        if (listing.get(CONJECTURE) or {}).get("kind") != "def":
            reasons.append(f"{CONJECTURE} is not a definition of the file")
    return reasons, listing, output


def check_one(task, runtime, image, timeout):
    from mini_lean.apptainer import ApptainerEnvironment
    from mini_lean.guard import fingerprint

    metadata = json.loads((task / "task.json").read_text())
    pid, branches = metadata["problem_id"], task_branches(metadata)
    reasons, prints, outputs, start = [], {}, [], time.monotonic()
    for name, (_, filename) in branches.items():
        staging = task.parent.parent / "checks" / pid / filename.removesuffix(".lean")
        staging.mkdir(parents=True, exist_ok=True)
        environment = ApptainerEnvironment(
            staging, image, runtime=runtime, timeout=timeout, memory_mb=COMMAND_MEMORY
        )
        failed, listing, output = gate_branch(
            environment, (task / filename).read_text(), name, timeout
        )
        reasons += [f"{filename}: {r}" for r in failed]
        outputs.append(f"== {filename}\n{output[-3000:]}")
        if listing is not None:
            prints[name] = fingerprint(listing, name)
    if len(prints) == len(branches):
        shared = [
            {k: v for k, v in p["declarations"].items() if k not in branches}
            for p in prints.values()
        ]
        if any(s != shared[0] for s in shared):
            reasons.append("the branches elaborate the frozen definitions differently")
    seconds = round(time.monotonic() - start, 1)
    report = {"problem_id": pid, "ok": not reasons, "seconds": seconds, "reasons": reasons}
    for key in ("guard", "alternatives", "compile_seconds"):
        metadata.pop(key, None)
    if reasons:
        report["output"] = "\n".join(outputs)
    else:
        first, *others = branches.items()
        metadata["guard"] = prints[first[0]]
        metadata["alternatives"] = [{"challenge": f, "guard": prints[n]} for n, (_, f) in others]
        metadata["compile_seconds"] = round(seconds / len(branches), 1)
    write_json(task / "task.json", metadata)
    print(json.dumps({k: v for k, v in report.items() if k != "output"}), flush=True)
    return report


def lean_version(out, image):
    return checked_runtime(out / "runtime.json", image)


def tasks_to_check(out, only=None, skip_gated=False):
    tasks = sorted(p.parent for p in (out / "tasks").glob("*/task.json"))
    if only:
        tasks = [t for t in tasks if t.name in set(only)]
    if skip_gated:
        tasks = [t for t in tasks if "guard" not in json.loads((t / "task.json").read_text())]
    return tasks


def check(args):
    out = Path(args.out).resolve()
    tasks = tasks_to_check(out, args.only, args.skip_gated)
    if not tasks:
        print(json.dumps({"checked": 0, "reason": "nothing left to gate"}))
        return
    runtime = lean_version(out, args.image)
    with ThreadPoolExecutor(args.workers) as pool:
        reports = list(pool.map(lambda t: check_one(t, runtime, args.image, args.timeout), tasks))
    report = out / f"{args.report}.json"
    if args.only and report.is_file():  # merge a partial recheck
        merged = {r["problem_id"]: r for r in json.loads(report.read_text())}
        reports = sorted((merged | {r["problem_id"]: r for r in reports}).values(),
                         key=lambda r: r["problem_id"])  # fmt: skip
    write_json(report, reports)
    failed = [r for r in reports if not r["ok"]]
    lines = [
        f"# ArXivLean {EDITION} on Lean 4.34: {len(reports) - len(failed)}/{len(reports)} compile",
        "",
        f"Checked {time.strftime('%Y-%m-%d %H:%M')}, "
        f"{'both branches' if PROTOCOL == 'prove_or_disprove' else 'the theorem'}, "
        "with `-DautoImplicit=false`.",
        "",
    ]
    for r in failed:
        lines += [f"## {r['problem_id']}", "", *[f"- {x}" for x in r["reasons"]], ""]
        lines += ["```", r["output"].strip()[-6000:], "```", ""]
    (out / f"{args.report}.md").write_text("\n".join(lines))
    print(json.dumps({"passed": len(reports) - len(failed), "of": len(reports),
                      "failed": [r["problem_id"] for r in failed]}))  # fmt: skip


def score(code, task, staging, runtime, args):
    """{ok, guard, reason, ...}: the guard, then Comparator on what the guard passed, against the
    branch of `task` that `code` declares (as mini_lean/run.py scores an episode)."""
    from mini_lean import comparator
    from mini_lean.apptainer import ApptainerEnvironment
    from mini_lean.guard import check as guard_check

    metadata = json.loads((task / "task.json").read_text())
    if "guard" not in metadata:
        return {"ok": False, "reason": "task not gated"}
    staging.mkdir(parents=True, exist_ok=True)
    (staging / "Main.lean").write_text(code)
    environment = ApptainerEnvironment(
        staging, args.image, runtime=runtime, timeout=args.timeout, memory_mb=COMMAND_MEMORY
    )
    alternatives = [a["guard"] for a in metadata["alternatives"]]
    guard = guard_check(
        environment, code, metadata["guard"], timeout=args.timeout, alternatives=alternatives
    )
    report = {"ok": guard["ok"], "guard": guard["ok"], "declaration": guard["declaration"]}
    report["reason"] = "; ".join(guard["reasons"])[:300]
    if guard["ok"] and args.comparator:
        declaration = guard["declaration"]
        challenge = (task / task_branches(metadata)[declaration][1]).read_text()
        result = comparator.check(
            args.comparator, runtime, challenge, code, declaration,
            (task / "lean-toolchain").read_text(), timeout=2 * args.timeout,
        )  # fmt: skip
        report |= {"comparator": result["ok"], "ok": result["ok"]}
        if not result["ok"]:
            report["reason"] = f"Comparator: {result['reason']}"
    return report


def validate_one(row, out, runtime, args):
    """Our verdict on one MathArena submission."""
    pid = problem_id(int(row["problem_idx"]))
    model = re.sub(r"[^A-Za-z0-9.]+", "-", row["model_name"]).strip("-")
    report = {"problem_id": pid, "model": row["model_name"], "matharena": bool(row["correct"])}
    if PROTOCOL == "prove":
        messages = json.loads(row["all_messages"] or "[]")
        code = matharena_proof(row["answer"] or "", row["formal_statement"], messages)
        report["verdict"] = "proof" if code else None
        code = code and f"{HEAD}\n{code}\n"
    else:
        code = submission_code(row["answer"] or "")
        report["verdict"] = verdict(code) if code else None
    if not code:
        reason = "no theorem to align" if PROTOCOL == "prove" else "no single Lean block"
        report |= {"ok": False, "reason": reason}
    else:
        scored = score(code, out / "tasks" / pid, out / "validate" / pid / model, runtime, args)
        report |= {k: v for k, v in scored.items() if k != "declaration"}
    print(json.dumps(report), flush=True)
    return report


def validate(args):
    out = Path(args.out).resolve()
    runtime = lean_version(out, args.image)
    columns = ["problem_idx", "model_name", "answer", "correct"]
    if PROTOCOL == "prove":
        columns.append("all_messages")  # for the run's `add_to_file` helpers
    rows = read_parquet(download(OUTPUTS, out / "hf"), columns)
    if PROTOCOL == "prove":  # the header goes back to the task's statement (an override if any)
        dataset = read_parquet(download(DATASET, out / "hf"))
        formal = {r["problem_idx"]: statement(r)[0] for r in dataset}
        for row in rows:
            row["formal_statement"] = formal[int(row["problem_idx"])]
    if args.only:
        rows = [r for r in rows if problem_id(int(r["problem_idx"])) in set(args.only)]
    with ThreadPoolExecutor(args.workers) as pool:
        reports = list(pool.map(lambda r: validate_one(r, out, runtime, args), rows))
    reports.sort(key=lambda r: (r["problem_id"], r["model"]))
    (out / "validate.json").write_text(json.dumps(reports, indent=2) + "\n")
    agree = sum(r["ok"] == r["matharena"] for r in reports)
    accepted = [r for r in reports if r["matharena"]]
    lines = [
        f"# MathArena's ArXivLean {EDITION} submissions, scored on Lean 4.34.0",
        "",
        f"{agree}/{len(reports)} verdicts agree with MathArena's grade. MathArena accepted "
        f"{len(accepted)}; we accept {sum(r['ok'] for r in accepted)} of them "
        f"(Comparator {'on' if args.comparator else 'off'}).",
        "",
        "| problem | model | MathArena | ours | branch | reason |",
        "|---|---|---|---|---|---|",
    ]
    for r in reports:
        if r["ok"] != r["matharena"]:
            cells = [r["problem_id"], r["model"], str(r["matharena"]), str(r["ok"]),
                     str(r.get("verdict")), r.get("reason", "").replace("|", "/")]  # fmt: skip
            lines.append("| " + " | ".join(cells) + " |")
    (out / "validate.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines[:3]))


def manifest(args):
    out = Path(args.out_root).resolve()
    metadata = [json.loads(p.read_text()) for p in sorted((out / "tasks").glob("*/task.json"))]
    # Unresolved problems first, so the longest episodes do not form the tail.
    metadata.sort(key=lambda m: (m["tier"] == "resolved", m["problem_id"]))
    if args.split != "all":
        metadata = [m for m in metadata if m["tier"] == args.split]
    if args.problems:
        unknown = set(args.problems) - {m["problem_id"] for m in metadata}
        if unknown:
            raise SystemExit(f"not in split {args.split}: {sorted(unknown)}")
        metadata = [m for m in metadata if m["problem_id"] in set(args.problems)]
    ungated = [m["problem_id"] for m in metadata if "guard" not in m]
    if ungated and not args.allow_ungated:
        raise SystemExit(f"{len(ungated)} problems have not passed `check`: {ungated[:10]} ...")
    rows = [
        {
            "task": str(out / "tasks" / m["problem_id"]),
            "problem_id": m["problem_id"],
            "tier": m["tier"],
            "compile_seconds": m["compile_seconds"],
            "copy": copy,
        }
        for m in metadata
        if m["problem_id"] not in ungated
        for copy in range(1, args.samples + 1)
    ]
    data = {
        "runtime": str(out / "runtime.json"),
        "split": args.split,
        "problems": args.problems or None,
        "samples": args.samples,
        "dataset": f"{DATASET['repository']}@{DATASET['revision']}",
        "excluded_ungated": ungated,
        "tasks": rows,
    }
    destination = Path(args.out)
    destination.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, indent=2) + "\n"
    if destination.is_file() and destination.read_text() != text:
        raise SystemExit(f"{destination} exists with different content; use a new run folder")
    temporary = destination.with_name(f".{destination.name}.{os.getpid()}")
    temporary.write_text(text)
    os.replace(temporary, destination)
    print(json.dumps({"split": args.split, "problems": len(metadata) - len(ungated),
                      "rows": len(rows), "out": str(destination)}))  # fmt: skip


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build")
    b.add_argument("--out", default=str(OUT))
    for name in ("check", "validate"):
        c = sub.add_parser(name)
        c.add_argument("--out", default=str(OUT))
        c.add_argument("--image", default=str(IMAGE))
        c.add_argument("--workers", type=int, default=16, help="parallel compiles")
        c.add_argument("--timeout", type=int, default=900 if name == "check" else 1800)
        c.add_argument("--only", nargs="*", help="problem IDs to (re)check")
    sub.choices["validate"].add_argument(
        "--comparator", default=str(ROOT / ".cache/comparator/bin"),
        help="Comparator binaries (scripts/setup_comparator.sh); empty: guard only",
    )  # fmt: skip
    sub.choices["check"].add_argument(
        "--skip-gated", action="store_true", help="only tasks without a fingerprint yet"
    )
    sub.choices["check"].add_argument(
        "--report", default="checks", help="report name: OUT/<report>.json and .md"
    )
    m = sub.add_parser("manifest")
    m.add_argument("--split", choices=SPLITS, required=True)
    m.add_argument("--samples", type=int, default=1)
    m.add_argument("--problems", nargs="*", help="only these problem IDs (a study subset)")
    m.add_argument("--out-root", default=str(OUT), help="where `build` wrote the tasks")
    m.add_argument("--out", required=True, help="manifest path")
    m.add_argument("--allow-ungated", action="store_true", help="drop problems that failed `check`")
    args = p.parse_args()
    commands = {
        "build": build,
        "check": check,
        "validate": validate,
        "manifest": manifest,
    }
    commands[args.command](args)


if __name__ == "__main__":
    main()
