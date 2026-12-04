"""Build PutnamBench (wsolution) mini-lean tasks, gate them on Lean 4.34, and write run manifests.

`build` (network): clones trishullab/PutnamBench at the pinned commit, substitutes the answers
with PutnamBench's own `lean4/scripts/rewrite_solutions.py`, normalises each file so the agent sees
the same file, and writes one task per problem. A file in `overrides/<problem>.lean` takes the
place of the normalised upstream file (for statements rewritten to compile on 4.34).

`check`: the gate of mini_lean/tasks.py on every task (compiles with `-DautoImplicit=false`, the
upstream lakefile's option, in the agent's image and runtime; the theorem's proof is the only
`sorry`). A passing task's declaration fingerprint (mini_lean/guard.py) goes into `task.json`,
which is what makes runs of it scored. Failures are listed in `checks.md`.

`manifest`: a `mini_lean.pool` manifest of every problem (or `--problems`), each repeated
`--samples` times in a row (adjacent copies share the server's prefix cache).
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))

from mini_lean.tasks import (  # noqa: E402  # noqa: E402
    IMAGE,
    TOOLCHAIN,
    check_task,
    checked_runtime,
    write_checks,
    write_runtime,
)

REPOSITORY = "https://github.com/trishullab/PutnamBench.git"
COMMIT = "a635813f5edf297d928f9bd5ef8324a26bdde09c"  # main, 2026-10-06, Mathlib v4.33.1
OUT = ROOT / ".cache/putnambench"

# Answer-free normalisation: see the Source section of README.md.
BIGOP_IN = re.compile(r"([∑∏][^\n,]*?)\s+in\s+")
FINAL_SORRY = re.compile(r":=\s*(?:by\s+)?sorry\s*$")


def sha256(text):
    return hashlib.sha256(text.encode()).hexdigest()


def normalise(text):
    """(file, applied steps): Mathlib's import, the training preamble, PutnamBench's opens,
    helper definitions, docstring and theorem, ending in `:= by sorry`."""
    applied = []
    lines = text.splitlines()
    imports = [line for line in lines if line.startswith("import ")]
    if imports != ["import Mathlib"]:
        raise ValueError(f"unexpected imports {imports}")
    opens = [line for line in lines if line.startswith("open ")]
    rest = [line for line in lines if not line.startswith(("import ", "open ", "--"))]
    body = "\n".join(rest).strip("\n")
    start, end = body.find("/--"), body.rfind("-/")
    if 0 <= start < end:
        pre, doc, post = body[:start], body[start : end + 2], body[end + 2 :]
        fixed = BIGOP_IN.sub(r"\1 ∈ ", pre) + doc + BIGOP_IN.sub(r"\1 ∈ ", post)
    else:
        fixed = BIGOP_IN.sub(r"\1 ∈ ", body)
    if fixed != body:
        applied.append("bigop_in_to_mem")
        body = fixed
    fixed = FINAL_SORRY.sub(":= by sorry", body)
    if not fixed.endswith(":= by sorry"):
        raise ValueError("theorem does not end in sorry")
    if fixed != body:
        applied.append("sorry_to_by_sorry")
        body = fixed
    head = "import Mathlib\nimport Aesop\nset_option maxHeartbeats 0\n"
    return head + "".join(line + "\n" for line in opens) + "\n" + body + "\n", applied


def git(src, *args):
    return subprocess.run(
        ["git", "-C", str(src), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def fetch(src, commit):
    if not src.exists():
        subprocess.run(["git", "clone", "-q", REPOSITORY, str(src)], check=True)
    if git(src, "rev-parse", "HEAD") != commit:
        git(src, "fetch", "-q", "origin")
        git(src, "checkout", "-q", commit)
    if git(src, "status", "--porcelain", "--untracked-files=no"):
        raise SystemExit(f"{src} has local changes; remove it and build again")
    lean4 = src / "lean4"
    solutions = lean4 / "solutions_replaced_new"
    if not solutions.is_dir() or len(list(solutions.glob("*.lean"))) != len(
        list((lean4 / "src").glob("*.lean"))
    ):
        # Upstream's own answer substitution, run as is (it resolves paths from its location).
        subprocess.run(
            [sys.executable, "-I", str(lean4 / "scripts/rewrite_solutions.py")],
            cwd=lean4,
            check=True,
        )
    return lean4


def build(args):
    out = Path(args.out).resolve()
    lean4 = fetch(Path(args.src).resolve(), args.commit)
    tasks, rows = out / "tasks", []
    for path in sorted((lean4 / "src").glob("*.lean")):
        pid = path.stem
        raw = path.read_text()
        override = HERE / "overrides" / f"{pid}.lean"
        if override.is_file():
            text, applied = override.read_text(), ["override"]
        else:
            text, applied = normalise(
                (lean4 / "solutions_replaced_new" / f"{pid}_sol.lean").read_text()
            )
        if len(re.findall(r"\bsorry\b", text)) != 1:
            raise SystemExit(f"{pid}: expected exactly one sorry")
        row = {
            "declaration": pid,
            "problem_id": pid,
            "year": int(pid.split("_")[1]),
            "protocol": "wsolution",
            "answer_substituted": bool(re.search(r"^\s*(noncomputable )?abbrev ", raw, re.M)),
            "source": f"trishullab/PutnamBench@{args.commit[:7]} lean4/src/{pid}.lean"
            + ("" if override.is_file() else " via lean4/scripts/rewrite_solutions.py"),
            "normalisation": applied,
            "compile_toolchain": TOOLCHAIN,
            "task_sha256": sha256(text),
        }  # fmt: skip
        task = tasks / pid
        task.mkdir(parents=True, exist_ok=True)
        (task / "Main.lean").write_text(text)
        (task / "lean-toolchain").write_text(TOOLCHAIN + "\n")
        old = task / "task.json"
        if old.is_file():  # keep a gate result only while the file it checked is unchanged
            previous = json.loads(old.read_text())
            if previous.get("task_sha256") == row["task_sha256"]:
                row |= {k: previous[k] for k in ("guard", "compile_seconds") if k in previous}
        old.write_text(json.dumps(row, indent=2) + "\n")
        rows.append(row)
    write_runtime(out)
    (out / "prepared.json").write_text(json.dumps(rows, indent=2) + "\n")
    print(json.dumps({
        "tasks": len(rows),
        "answer_substituted": sum(r["answer_substituted"] for r in rows),
        "overrides": sum("override" in r["normalisation"] for r in rows),
        "gated": sum("guard" in r for r in rows),
        "out": str(out),
    }))  # fmt: skip


def check(args):
    out = Path(args.out).resolve()
    runtime = checked_runtime(out / "runtime.json", args.image)
    tasks = sorted(p.parent for p in (out / "tasks").glob("*/task.json"))
    if args.only:
        tasks = [t for t in tasks if t.name in set(args.only)]
    with ThreadPoolExecutor(args.workers) as pool:
        reports = list(pool.map(lambda t: check_task(t, runtime, args.image, args.timeout), tasks))
    write_checks(out, reports, "PutnamBench", merge=bool(args.only))


def manifest(args):
    out = Path(args.out_root).resolve()
    metadata = {
        p.parent.name: json.loads(p.read_text())
        for p in sorted((out / "tasks").glob("*/task.json"))
    }
    ids = args.problems or list(metadata)
    if unknown := [p for p in ids if p not in metadata]:
        raise SystemExit(f"not PutnamBench problems: {unknown}")
    ungated = [p for p in ids if "guard" not in metadata.get(p, {})]
    if ungated and not args.allow_ungated:
        raise SystemExit(f"{len(ungated)} problems have not passed `check`: {ungated[:10]} ...")
    rows = [
        {
            "task": str(out / "tasks" / pid),
            "problem_id": pid,
            "tier": None,
            "compile_seconds": metadata[pid]["compile_seconds"],
            "copy": copy,
        }
        for pid in ids
        if pid not in ungated
        for copy in range(1, args.samples + 1)
    ]
    data = {
        "runtime": str(out / "runtime.json"),
        "split": "selected" if args.problems else "full",
        "samples": args.samples,
        "putnambench_commit": COMMIT,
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
    print(json.dumps({"problems": len(ids) - len(ungated),
                      "rows": len(rows), "out": str(destination)}))  # fmt: skip


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build")
    b.add_argument("--src", default=str(OUT / "src"), help="PutnamBench clone")
    b.add_argument("--commit", default=COMMIT)
    b.add_argument("--out", default=str(OUT))
    c = sub.add_parser("check")
    c.add_argument("--out", default=str(OUT))
    c.add_argument("--image", default=str(IMAGE))
    c.add_argument("--workers", type=int, default=16, help="parallel compiles (~4 GB RAM each)")
    c.add_argument("--timeout", type=int, default=900)
    c.add_argument("--only", nargs="*", help="problem IDs to (re)check")
    m = sub.add_parser("manifest")
    m.add_argument("--problems", nargs="+", help="problem IDs; default: all")
    m.add_argument("--samples", type=int, default=1)
    m.add_argument("--out-root", default=str(OUT), help="where `build` wrote the tasks")
    m.add_argument("--out", required=True, help="manifest path")
    m.add_argument("--allow-ungated", action="store_true", help="drop problems that failed `check`")
    args = p.parse_args()
    {"build": build, "check": check, "manifest": manifest}[args.command](args)


if __name__ == "__main__":
    main()
