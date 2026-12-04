"""Continue the attempts of an evaluation run that its deadline cut off, up to their token budget.

  .venv/bin/python -m mini_lean.continue_runs RUN            # what would be continued
  .venv/bin/python -m mini_lean.continue_runs RUN --apply    # writes RUN-continue<k>/manifest.json

then, with the run's model and setup:

  MANIFEST=RUN-continue<k>/manifest.json MODEL_PATH=<model> bash scripts/run_local.sh

RUN is a mini_lean/pool.py run whose attempts have a token budget (scripts/inference_setup.sh)
and that ran with a deadline (scripts/run_local.sh HOURS). Each row of RUN is followed
through the continuation runs RUN-continue1, RUN-continue2, ... to its latest attempt (`chain`; the
reports score that one). An attempt is cut (`cut`) when it stopped on the wall clock with a limit
shorter than the full per-task one (`--seconds`, as scripts/inference_setup.sh), which only the
run's deadline sets, having used less than its token budget. The next continuation run continues
(mini_lean/continuation.py) every cut latest attempt that can be continued, the ones with the most
tokens left first; one that stopped mid-command gets `replay_seconds` for rebuilding /work.
"""

import argparse
import json
import os
import re
import time
from collections import Counter
from functools import lru_cache
from pathlib import Path

from mini_lean import continuation
from mini_lean.local_model import TOTAL

SECONDS = 144_000  # full per-task wall limit of an evaluation (scripts/inference_setup.sh)
WALL = ("TimeExceeded", "RunDeadline")  # exit statuses of a wall-clock stop
LINK = re.compile(r"-continue(\d+)$")


def runs(run):
    """[RUN, RUN-continue1, RUN-continue2, ...]: the run and its continuation runs, in order."""
    run = Path(run).resolve()
    out, k = [run], 1
    while (run.parent / f"{run.name}-continue{k}" / "manifest.json").is_file():
        out.append(run.parent / f"{run.name}-continue{k}")
        k += 1
    return out


def links(run):
    """{row of RUN: [(run folder, row), ...]}: the row's attempts, the latest last."""
    return _links(tuple(runs(run)))


@lru_cache(maxsize=8)
def _links(chain):
    manifest = json.loads((chain[0] / "manifest.json").read_text())
    out = {i: [(chain[0], i)] for i in range(len(manifest["tasks"]))}
    for folder in chain[1:]:
        for j, row in enumerate(json.loads((folder / "manifest.json").read_text())["tasks"]):
            out[row["origin"]].append((folder, j))
    return out


def chain(run, index):
    """[(run folder, row), ...]: the attempts of RUN's row `index`, the latest last."""
    found = runs(run)
    return _links(tuple(found))[index] if len(found) > 1 else [(found[0], index)]


def state(run, index):
    """(claim state, latest result.json path or None): done, running, not started or skipped."""
    claim = Path(run) / "claims" / f"{index:04}"
    if not (claim / "done").is_file():
        return ("running" if claim.is_dir() else "not started"), None
    if "skipped" in json.loads((claim / "done").read_text()):
        return "skipped", None
    results = sorted((Path(run) / f"{index:04}").glob("*/result.json"), key=os.path.getmtime)
    return "done", (results[-1] if results else None)


def exit_status(result):
    agent = result.get("agent_result") or {}
    return agent.get("exit_status") or (result.get("error") or "error").split(":")[0]


def cut(result, seconds=SECONDS):
    """Whether the attempt of `result` (a result.json) was cut off by its deadline under budget."""
    budget, used = result.get("token_budget"), result.get(TOTAL) or 0
    wall = exit_status(result) in WALL
    limit = result.get("wall_time_limit_seconds") or seconds
    return bool(budget) and wall and limit < seconds and used < budget


def replay_seconds(messages):
    """Time to rebuild /work by rerunning `messages`' commands: half again their recorded time
    plus 10 min."""
    total, issued = 0.0, None
    for message in messages:
        stamp = (message.get("extra") or {}).get("timestamp")
        if message.get("role") == "assistant":
            issued = stamp
        elif message.get("role") == "tool" and stamp and issued:
            total += stamp - issued
            issued = stamp
    return round(1.5 * total + 600)


def candidate(run, index, seconds=SECONDS):
    """(continuation of row `index` of `run` as a manifest-row update, or None; why not)."""
    claim, path = state(run, index)
    if path is None:
        return None, claim if claim != "done" else "no result"
    result = json.loads(path.read_text())
    if not cut(result, seconds):
        status = exit_status(result)
        return None, "wall clock, not cut by the deadline" if status in WALL else f"ended {status}"
    trajectory = path.parent / "trajectory.traj.json"
    if not trajectory.is_file():
        return None, "no trajectory"
    messages = json.loads(trajectory.read_text())["messages"]
    n, reason = continuation.history(messages)
    if n is None:
        return None, f"cannot continue: {reason}"
    row = {
        "continue_from": str(trajectory.resolve()),
        "token_budget": result["token_budget"],
        "source": {
            "run": str(run),
            "row": index,
            "exit_status": exit_status(result),
            TOTAL: result.get(TOTAL) or 0,
        },  # fmt: skip
    }
    if any(m.get("role") == "assistant" for m in messages[n:]):  # stopped mid-command
        start = max((k for k, _ in continuation.snapshots(path.parent) if k <= n), default=2)
        row["replay_seconds"] = replay_seconds(messages[start:n])
    return row, None


def plan(run, seconds=SECONDS):
    """(manifest of the next continuation run, Counter of why the other rows are not continued)."""
    chain = runs(run)
    base = json.loads((chain[0] / "manifest.json").read_text())
    rows, skipped = [], Counter()
    for origin, chain_links in links(run).items():
        folder, index = chain_links[-1]
        update, reason = candidate(folder, index, seconds)
        if update is None:
            skipped[reason] += 1
            continue
        row = {k: v for k, v in base["tasks"][origin].items() if k != "replay_seconds"}
        rows.append(row | update | {"origin": origin})
    rows.sort(key=lambda r: r["source"][TOTAL] - r["token_budget"])
    manifest = {k: v for k, v in base.items() if k != "tasks"}
    manifest["continuation"] = {"of": str(chain[0]), "link": len(chain), "made": time.strftime("%Y-%m-%d %H:%M")}  # fmt: skip
    return manifest | {"tasks": rows}, skipped


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("run", type=Path, help="the run's output root (holds manifest.json)")
    p.add_argument(
        "--seconds", type=int, default=SECONDS, help="the run's full per-task wall limit"
    )
    p.add_argument("--apply", action="store_true", help="write the continuation run's manifest")
    args = p.parse_args()
    if LINK.search(args.run.resolve().name):
        raise SystemExit("give the original run; its continuation runs are followed from it")
    manifest, skipped = plan(args.run, args.seconds)
    rows = manifest["tasks"]
    target = args.run.resolve().parent / f"{args.run.resolve().name}-continue{manifest['continuation']['link']}"  # fmt: skip
    print(f"continue: {len(rows)} attempts; not continued: {dict(skipped.most_common())}")
    if rows:
        left = [r["token_budget"] - r["source"][TOTAL] for r in rows]
        rebuild = [r["replay_seconds"] for r in rows if "replay_seconds" in r]
        print(f"tokens left: {sum(left):,} in all, up to {max(left):,} per attempt")
        if rebuild:
            print(f"/work rebuilt (stopped mid-command): {len(rebuild)} attempts, up to {max(rebuild)} s")  # fmt: skip
    if not args.apply or not rows:
        print(f"dry run: --apply writes {target}/manifest.json" if rows else "nothing to continue")
        return
    target.mkdir(parents=True)
    (target / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"wrote {target}/manifest.json ({len(rows)} rows)")


if __name__ == "__main__":
    main()
