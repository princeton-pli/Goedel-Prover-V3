#!/usr/bin/env python3
"""Turn your own Lean statements into gated, scored mini-lean tasks and a run manifest.

  .venv/bin/python scripts/prepare_tasks.py examples/*.lean --out .cache/custom
  .venv/bin/python scripts/prepare_tasks.py statements.jsonl --out .cache/custom --samples 4

Each input is a `.lean` file, a folder of them, or a JSONL file of {"name", "lean"} rows (an
optional "declaration" names the target). A statement is a whole Lean file for Lean 4.34.0 and
Mathlib v4.34.0 (`import Mathlib` ...) whose last theorem is the target, its proof `sorry`; it may
define helpers before it. The target is the file's last `theorem`/`lemma`, with its namespace.

1. OUT/tasks/<name>/ gets Main.lean, lean-toolchain and task.json (the declaration and where the
   statement came from); OUT/runtime.json names this project's Lean build.
2. Each task is gated (mini_lean/tasks.py): it must compile in the agent's image without
   autoImplicit, and the target must be its only declaration that uses `sorry`. A passing task's
   guard fingerprint goes into its task.json, which is what makes its runs scored. A task whose
   file is unchanged keeps its earlier gate result (`--recheck` gates it again).
3. OUT/checks.md lists the failures with Lean's output; OUT/checks.json has every result.
4. The manifest (default OUT/run/manifest.json) has `--samples` rows per passing task; run it with
   MODEL_PATH=<model dir> MANIFEST=<manifest> bash scripts/run_local.sh.
"""

import argparse
import hashlib
import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mini_lean.tasks import (  # noqa: E402  # noqa: E402
    IMAGE,
    TOOLCHAIN,
    check_task,
    checked_runtime,
    write_checks,
    write_json,
    write_runtime,
)

THEOREM = re.compile(
    r"^[ \t]*(?:@\[[^\]\n]*\][ \t\n]*)?(?:(?:private|protected|nonrec)[ \t]+)*"
    r"(?:theorem|lemma)[ \t]+([^\s:({\[]+)",
    re.M,
)
SCOPE = re.compile(r"^[ \t]*(namespace|section|end)\b[ \t]*([^\s-]*)", re.M)
NAME = re.compile(r"[A-Za-z0-9_.-]+")


def sha256(text):
    return hashlib.sha256(text.encode()).hexdigest()


def declaration(text):
    """The full name of the file's last theorem: its name inside the namespaces open there."""
    found = list(THEOREM.finditer(text))
    if not found:
        raise ValueError("no theorem or lemma")
    target = found[-1]
    stack = []  # (kind, name) of the open namespaces and sections
    for scope in SCOPE.finditer(text[: target.start()]):
        kind, name = scope.groups()
        if kind in ("namespace", "section"):
            stack.append((kind, name))
        elif stack:
            stack.pop()
    namespaces = [name for kind, name in stack if kind == "namespace" and name]
    name = target[1].removeprefix("_root_.")
    return name if target[1].startswith("_root_.") else ".".join([*namespaces, name])


def statements(inputs):
    """[(name, text, declaration or None, source)] from .lean files, folders and JSONL files."""
    out = []
    for given in inputs:
        path = Path(given)
        if path.is_dir():
            out += [(p.stem, p.read_text(), None, str(p)) for p in sorted(path.glob("*.lean"))]
        elif path.suffix == ".jsonl":
            for number, line in enumerate(path.read_text().splitlines(), 1):
                if line.strip():
                    row = json.loads(line)
                    source = f"{path}:{number}"
                    out.append((row["name"], row["lean"], row.get("declaration"), source))
        else:
            out.append((path.stem, path.read_text(), None, str(path)))
    names = [name for name, *_ in out]
    if bad := [n for n in names if not NAME.fullmatch(n)]:
        raise SystemExit(f"task names may only use letters, digits, '_', '.', '-': {bad}")
    if len(set(names)) != len(names):
        raise SystemExit("two statements have the same name")
    return out


def build(entries, out):
    """Write the task folders; the ones to gate."""
    todo = []
    for name, text, target, source in entries:
        text = text.rstrip() + "\n"
        try:
            target = target or declaration(text)
        except ValueError as exc:
            raise SystemExit(f"{name}: {exc}") from None
        task = out / "tasks" / name
        task.mkdir(parents=True, exist_ok=True)
        row = {
            "declaration": target,
            "problem_id": name,
            "source": source,
            "compile_toolchain": TOOLCHAIN,
            "task_sha256": sha256(text),
        }
        old = task / "task.json"
        if old.is_file():  # keep a gate result only while the file it checked is unchanged
            previous = json.loads(old.read_text())
            if {k: previous.get(k) for k in ("task_sha256", "declaration")} == {
                "task_sha256": row["task_sha256"],
                "declaration": target,
            }:
                row |= {k: previous[k] for k in ("guard", "compile_seconds") if k in previous}
        (task / "Main.lean").write_text(text)
        (task / "lean-toolchain").write_text(TOOLCHAIN + "\n")
        write_json(task / "task.json", row)
        todo.append(task)
    return todo


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("inputs", nargs="+", help=".lean files, folders of them, or JSONL files")
    p.add_argument("--out", type=Path, required=True, help="folder for the tasks and checks")
    p.add_argument("--samples", type=int, default=1, help="attempts per task in the manifest")
    p.add_argument("--manifest", type=Path, help="default: OUT/run/manifest.json")
    p.add_argument("--recheck", action="store_true", help="gate every task again")
    p.add_argument("--workers", type=int, default=4, help="parallel compiles (~4 GB RAM each)")
    p.add_argument("--timeout", type=int, default=900, help="seconds per compile")
    p.add_argument("--image", type=Path, default=IMAGE)
    args = p.parse_args()
    out = args.out.resolve()
    tasks = build(statements(args.inputs), out)
    runtime_path = write_runtime(out)
    todo = [t for t in tasks if args.recheck or "guard" not in json.loads((t / "task.json").read_text())]  # fmt: skip
    fresh = {}
    if todo:
        runtime = checked_runtime(runtime_path, args.image)
        with ThreadPoolExecutor(args.workers) as pool:
            for report in pool.map(
                lambda t: check_task(t, runtime, args.image, args.timeout), todo
            ):
                fresh[report["problem_id"]] = report
    reports = []
    for task in tasks:
        metadata = json.loads((task / "task.json").read_text())
        kept = {"ok": True, "seconds": metadata.get("compile_seconds"), "reasons": []}
        reports.append(fresh.get(task.name) or {"problem_id": task.name, **kept})
    reports = write_checks(out, reports, "Custom statements")
    passed = {r["problem_id"] for r in reports if r["ok"]}
    rows = [
        {
            "task": str(task),
            "problem_id": task.name,
            "compile_seconds": json.loads((task / "task.json").read_text())["compile_seconds"],
            "copy": copy,
        }
        for task in tasks
        if task.name in passed
        for copy in range(1, args.samples + 1)
    ]
    manifest = (args.manifest or out / "run/manifest.json").resolve()
    manifest.parent.mkdir(parents=True, exist_ok=True)
    data = {"runtime": str(runtime_path), "samples": args.samples, "tasks": rows}
    write_json(manifest, data)
    summary = {"tasks": len(tasks), "passed": len(passed), "rows": len(rows)}
    print(json.dumps(summary | {"manifest": str(manifest)}))


if __name__ == "__main__":
    main()
