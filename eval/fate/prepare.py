"""Build FATE-H and FATE-X (frenzymath, abstract and commutative algebra) mini-lean tasks, gate them
on Lean 4.34, and write run manifests.

Each FATE problem is one Lean file: `import Mathlib`, `open`s, for FATE-X a `namespace ProblemN`
with the definitions the statement needs, a docstring with the informal statement, and one
theorem ending in `sorry`. The theorem (with its namespace) is the task's declaration.

`build` (network): clones each benchmark at its pinned commit and writes one task per
problem. The file is upstream's, with `import Aesop` and `set_option maxHeartbeats 0` added after
`import Mathlib` as for every other task. A file in `overrides/<problem>.lean` replaces it (for
statements rewritten to compile on 4.34).

`check`: the gate of mini_lean/tasks.py on every task (compiles with `-DautoImplicit=false` in the
agent's image and runtime; the target theorem's proof is the only `sorry`). A passing task's
declaration fingerprint (mini_lean/guard.py) goes into `task.json`. Failures are listed in
`checks.md`.

`manifest`: a `mini_lean.pool` manifest for `h` or `x`, optionally only `--problems`, each problem
repeated `--samples` times in a row.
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

# Upstream main as of 2026-02-23 (release 1.2.0), Lean and Mathlib v4.28.0.
BENCHMARKS = {
    "h": ("FATE-H", "https://github.com/frenzymath/FATE-H", "17967b3118082adfba7c5a5fc03b5f4a53717b59"),
    "x": ("FATE-X", "https://github.com/frenzymath/FATE-X", "a6fb49ee85fd05bb8ce9fc66e1c66797b5a0592d"),
}  # fmt: skip
OUT = ROOT / ".cache/fate"
HEAD = "import Mathlib\nimport Aesop\nset_option maxHeartbeats 0\n"
THEOREM = re.compile(r"^theorem\s+(\S+)", re.M)
NAMESPACE = re.compile(r"^namespace\s+(\S+)", re.M)


def sha256(text):
    return hashlib.sha256(text.encode()).hexdigest()


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def problem_id(split, index):
    return f"fate_{split}_{index:03d}"


def git(src, *args):
    return subprocess.run(
        ["git", "-C", str(src), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def fetch(src, repository, commit):
    if not src.exists():
        subprocess.run(["git", "clone", "-q", repository, str(src)], check=True)
    if git(src, "rev-parse", "HEAD") != commit:
        git(src, "fetch", "-q", "origin")
        git(src, "checkout", "-q", commit)
    if git(src, "status", "--porcelain", "--untracked-files=no"):
        raise SystemExit(f"{src} has local changes; remove it and build again")
    return src


def normalise(text):
    """(file, declaration): upstream's file with our preamble, and the target's full name."""
    if not text.startswith("import Mathlib\n") or "\nimport " in text:
        raise ValueError("expected `import Mathlib` as the only import")
    if len(re.findall(r"\bsorry\b", text)) != 1:
        raise ValueError("expected exactly one sorry")
    names = THEOREM.findall(text)
    if len(names) != 1:
        raise ValueError(f"expected one theorem, found {names}")
    namespaces = NAMESPACE.findall(text)
    if len(namespaces) > 1:
        raise ValueError(f"expected at most one namespace, found {namespaces}")
    declaration = ".".join([*namespaces, names[0]])
    return HEAD + text.removeprefix("import Mathlib\n").rstrip("\n") + "\n", declaration


def build(args):
    out = Path(args.out).resolve()
    tasks, rows = out / "tasks", []
    for split, (name, repository, commit) in BENCHMARKS.items():
        src = fetch(out / "src" / name, repository, commit)
        items = json.loads((src / f"{name}.json").read_text())
        for item in sorted(items, key=lambda x: x["id"]):
            pid = problem_id(split, item["id"])
            path = src / name.replace("-", "") / f"{item['id']}.lean"
            if path.read_text().strip() != item["formal_statement"].strip():
                raise SystemExit(f"{pid}: {path.name} differs from {name}.json")
            override = HERE / "overrides" / f"{pid}.lean"
            upstream, declaration = normalise(item["formal_statement"])
            text = override.read_text() if override.is_file() else upstream
            if override.is_file() and normalise_override(text) != declaration:
                raise SystemExit(f"{pid}: the override renames the target")
            row = {
                "declaration": declaration,
                "problem_id": pid,
                "benchmark": name,
                "fate_id": item["id"],
                "tags": item.get("tag") or [],
                "new_declarations": item.get("declaration") or [],
                "upstream_lean": item["version"],
                "protocol": "fixed_statement",
                "source": f"{repository.removeprefix('https://github.com/')}@{commit[:7]} "
                f"{path.relative_to(src)}",
                "normalisation": ["override"] if override.is_file() else ["preamble"],
                "compile_toolchain": TOOLCHAIN,
                "task_sha256": sha256(text),
            }
            task = tasks / pid
            task.mkdir(parents=True, exist_ok=True)
            (task / "Main.lean").write_text(text)
            (task / "lean-toolchain").write_text(TOOLCHAIN + "\n")
            old = task / "task.json"
            if old.is_file():  # keep a gate result only while the file it checked is unchanged
                previous = json.loads(old.read_text())
                if previous.get("task_sha256") == row["task_sha256"]:
                    row |= {k: previous[k] for k in ("guard", "compile_seconds") if k in previous}
            write_json(old, row)
            rows.append(row | {"informal_statement": item["informal_statement"]})
    write_runtime(out)
    write_json(out / "prepared.json", rows)
    print(json.dumps({
        "tasks": len(rows),
        **{n: sum(r["benchmark"] == n for r in rows) for n, _, _ in BENCHMARKS.values()},
        "overrides": sum("override" in r["normalisation"] for r in rows),
        "gated": sum("guard" in r for r in rows),
        "out": str(out),
    }))  # fmt: skip


def normalise_override(text):
    names = THEOREM.findall(text)
    return ".".join([*NAMESPACE.findall(text), *names[-1:]])


def check(args):
    out = Path(args.out).resolve()
    runtime = checked_runtime(out / "runtime.json", args.image)
    tasks = sorted(p.parent for p in (out / "tasks").glob("*/task.json"))
    if args.only:
        tasks = [t for t in tasks if t.name in set(args.only)]
    with ThreadPoolExecutor(args.workers) as pool:
        reports = list(pool.map(lambda t: check_task(t, runtime, args.image, args.timeout), tasks))
    write_checks(out, reports, "FATE-H and FATE-X", merge=bool(args.only))


def manifest(args):
    out = Path(args.out_root).resolve()
    metadata = {
        p.parent.name: json.loads(p.read_text())
        for p in sorted((out / "tasks").glob(f"fate_{args.split}_*/task.json"))
    }
    ids = list(metadata)
    if args.problems:
        unknown = sorted(set(args.problems) - set(ids))
        if unknown:
            raise SystemExit(f"not in FATE-{args.split.upper()}: {unknown}")
        ids = [p for p in ids if p in set(args.problems)]
    ungated = [p for p in ids if "guard" not in metadata[p]]
    if ungated and not args.allow_ungated:
        raise SystemExit(f"{len(ungated)} problems have not passed `check`: {ungated[:10]} ...")
    rows = [
        {
            "task": str(out / "tasks" / pid),
            "problem_id": pid,
            "tier": metadata[pid]["benchmark"],
            "compile_seconds": metadata[pid]["compile_seconds"],
            "copy": copy,
        }
        for pid in ids
        if pid not in ungated
        for copy in range(1, args.samples + 1)
    ]
    name, _, commit = BENCHMARKS[args.split]
    data = {
        "runtime": str(out / "runtime.json"),
        "split": args.split,
        "samples": args.samples,
        "source": f"{name}@{commit}",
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
    print(json.dumps({"split": args.split, "problems": len(ids) - len(ungated),
                      "rows": len(rows), "out": str(destination)}))  # fmt: skip


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build")
    b.add_argument("--out", default=str(OUT))
    c = sub.add_parser("check")
    c.add_argument("--out", default=str(OUT))
    c.add_argument("--image", default=str(IMAGE))
    c.add_argument("--workers", type=int, default=16, help="parallel compiles (~4 GB RAM each)")
    c.add_argument("--timeout", type=int, default=900)
    c.add_argument("--only", nargs="*", help="problem IDs to (re)check")
    m = sub.add_parser("manifest")
    m.add_argument("--split", choices=sorted(BENCHMARKS), required=True)
    m.add_argument("--problems", nargs="*", help="only these problem IDs")
    m.add_argument("--samples", type=int, default=1)
    m.add_argument("--out-root", default=str(OUT), help="where `build` wrote the tasks")
    m.add_argument("--out", required=True, help="manifest path")
    m.add_argument("--allow-ungated", action="store_true", help="drop problems that failed `check`")
    args = p.parse_args()
    {"build": build, "check": check, "manifest": manifest}[args.command](args)


if __name__ == "__main__":
    main()
