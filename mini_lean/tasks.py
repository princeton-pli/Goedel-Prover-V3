"""Lean tasks for mini_lean runs: the runtime they compile with, and the gate every task passes.

A task is a folder with `Main.lean` (the statement, its proof `sorry`), `lean-toolchain` and
`task.json` (`declaration`: the target theorem, and provenance). Only the first two reach the
agent. The gate compiles the statement in the agent's image and runtime with
`-DautoImplicit=false` (so a misspelled constant cannot become an auto-bound variable); it passes
when the file compiles and the target theorem is its only declaration that uses `sorry`. The
declaration fingerprint of a passing file (mini_lean/guard.py) then goes into `task.json` as
`guard`, which is what makes runs of the task scored, with the gate's compile time as
`compile_seconds` (mini_lean/pool.py gives slow tasks longer Lean limits).

The runtime (`runtime.json`) names the read-only mounts of this project's Lean build:
`lean_root`, the Lean 4.34.0 toolchain in lean_server/.elan, and `libraries`, Mathlib and its
dependencies in lean_server/.lake/packages.

  .venv/bin/python -m mini_lean.tasks runtime --out DIR     # writes DIR/runtime.json

Used by scripts/prepare_tasks.py and eval/*/prepare.py.
"""

import argparse
import json
import time
from pathlib import Path

from mini_lean import ROOT

TOOLCHAIN = "leanprover/lean4:v4.34.0"
VERSION = "4.34.0"
LEAN_SERVER = ROOT / "lean_server"
IMAGE = ROOT / ".cache/lean-agent.sif"


def write_json(path, data):
    Path(path).write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def runtime_config():
    """Read-only mounts of this project's lean_server/ build (mini_lean.apptainer format)."""
    toolchain = TOOLCHAIN.replace("/", "--").replace(":", "---")
    packages = LEAN_SERVER / ".lake/packages"
    if not packages.is_dir():
        raise SystemExit(f"{packages} is missing; run bash scripts/build_lean.sh")
    return {
        "lean_root": str(LEAN_SERVER / ".elan/toolchains" / toolchain),
        "libraries": {
            p.name: str(p) for p in sorted(packages.iterdir()) if p.is_dir() and p.name != "REPL"
        },
    }


def write_runtime(out):
    """Write OUT/runtime.json; its path."""
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    write_json(out / "runtime.json", runtime_config())
    return out / "runtime.json"


def checked_runtime(path, image=IMAGE, staging=None):
    """The runtime at `path`, after checking that it runs Lean 4.34.0 in `image`."""
    from mini_lean.apptainer import ApptainerEnvironment

    path = Path(path)
    runtime = json.loads(path.read_text())
    staging = Path(staging or path.parent / "checks")
    staging.mkdir(parents=True, exist_ok=True)
    environment = ApptainerEnvironment(staging, image, runtime=runtime, timeout=120)
    version = environment.run("lean --version")["output"].strip()
    print(version, flush=True)
    if f"version {VERSION}" not in version:
        raise SystemExit(f"the runtime is not Lean {VERSION}")
    return runtime


def gate(environment, text, name, timeout):
    """(reasons, listing, output) for one statement file: it compiles without autoImplicit, `name`
    is a theorem of the file, and it is the only declaration that uses `sorry`. `listing` is the
    guard's declaration listing (None if there is none); `reasons` is empty when the file passes."""
    from mini_lean.guard import run_listing

    result, listing = run_listing(environment, text, timeout=timeout, flags="-DautoImplicit=false")
    reasons = [line for line in result["output"].splitlines() if ": error" in line][:5]
    if result["returncode"]:
        reasons.append(f"lean exited {result['returncode']}")
        loose, _ = run_listing(environment, text, timeout=timeout)
        if loose["returncode"] == 0:
            reasons.append("compiles only with autoImplicit")
    if listing is None:
        reasons.append("no declaration listing")
        return reasons, None, result["output"]
    if (listing.get(name) or {}).get("kind") != "theorem":
        reasons.append(f"{name} is not a theorem of the file")
    sorried = sorted(n for n, row in listing.items() if "sorryAx" in row["axioms"])
    if sorried != [name]:
        reasons.append(f"declarations using sorry: {sorried}")
    return reasons, listing, result["output"]


def check_task(task, runtime, image=IMAGE, timeout=900, memory_mb=None, key="problem_id"):
    """Gate the task folder `task` (target: its task.json `declaration`), record `guard` and
    `compile_seconds` in task.json when it passes (and remove them when it does not); the report
    {key, ok, seconds, reasons[, output]}, keyed by task.json's `key` (default: the folder name)."""
    from mini_lean.apptainer import ApptainerEnvironment
    from mini_lean.guard import fingerprint

    task = Path(task)
    metadata = json.loads((task / "task.json").read_text())
    name = metadata.get(key, task.name)
    staging = task.parent.parent / "checks" / task.name
    staging.mkdir(parents=True, exist_ok=True)
    environment = ApptainerEnvironment(
        staging, image, runtime=runtime, timeout=timeout, memory_mb=memory_mb
    )
    start = time.monotonic()
    text = (task / "Main.lean").read_text()
    reasons, listing, output = gate(environment, text, metadata["declaration"], timeout)
    seconds = round(time.monotonic() - start, 1)
    report = {key: name, "ok": not reasons, "seconds": seconds, "reasons": reasons}
    metadata.pop("guard", None)
    metadata.pop("compile_seconds", None)
    if reasons:
        report["output"] = output[-6000:]
    else:
        metadata["guard"] = fingerprint(listing, metadata["declaration"])
        metadata["compile_seconds"] = seconds
    write_json(task / "task.json", metadata)
    print(json.dumps({k: v for k, v in report.items() if k != "output"}), flush=True)
    return report


def write_checks(out, reports, title, key="problem_id", merge=False, name="checks"):
    """Write OUT/<name>.json (with `merge`, over the reports already there) and OUT/<name>.md,
    which lists the failures with the end of their Lean output; the merged reports."""
    out = Path(out)
    path = out / f"{name}.json"
    if merge and path.is_file():  # a partial recheck
        merged = {r[key]: r for r in json.loads(path.read_text())}
        reports = sorted((merged | {r[key]: r for r in reports}).values(), key=lambda r: r[key])
    write_json(path, reports)
    failed = [r for r in reports if not r["ok"]]
    lines = [
        f"# {title} on Lean {VERSION}: {len(reports) - len(failed)}/{len(reports)} compile",
        "",
        f"Checked {time.strftime('%Y-%m-%d %H:%M')} with `-DautoImplicit=false`.",
        "",
    ]
    for r in failed:
        lines += [f"## {r[key]}", "", *[f"- {x}" for x in r["reasons"]], ""]
        lines += ["```", r.get("output", "").strip()[-3000:], "```", ""]
    (out / f"{name}.md").write_text("\n".join(lines))
    summary = {"passed": len(reports) - len(failed), "of": len(reports)}
    print(json.dumps(summary | {"failed": [r[key] for r in failed]}), flush=True)
    return reports


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)
    r = sub.add_parser("runtime", help="write OUT/runtime.json for this project's Lean build")
    r.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    print(write_runtime(args.out))


if __name__ == "__main__":
    main()
