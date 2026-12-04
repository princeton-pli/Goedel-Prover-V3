"""Agent-behaviour metrics of mini-lean runs, read from trajectories (no problem content printed).

  .venv/bin/python -m mini_lean.metrics RUN_DIR [RUN_DIR ...]

An attempt is the directory holding an agent's run folders, RUN/<index>/ for mini_lean/pool.py.
Its latest result.json and trajectory give the turns, generated tokens, the largest prompt
(context), the minutes and the kind of each shell command. Each run prints its pass rate and
exit-status mix and these means split by proved / not proved.
"""

import argparse
import json
import re
import statistics
from collections import Counter
from pathlib import Path

KINDS = (  # a command counts once for every kind it contains
    ("lean_search", re.compile(r"\b(exact\?|apply\?|rw\?|simp\?|aesop\?)")),
    (
        "edit_target",
        re.compile(
            r"(>\s*\S*Main\.lean|sed -i\S*\s.*Main\.lean|tee\s+\S*Main\.lean|python3?\b.*Main\.lean)"
        ),
    ),
    ("compile", re.compile(r"(?:^|[\s;&|(])(?:lake env )?lean\s+(?:-\S+\s+)*\S+\.lean\b")),
    ("search", re.compile(r"(?:^|[\s;&|(])(rg|grep|find)\s")),
    ("read", re.compile(r"(?:^|[\s;&|(])(cat|nl|head|tail|less|ls|sed -n)\s")),
)


def kinds_of(command):
    found = [k for k, pat in KINDS if pat.search(command)]
    return found or ["other"]


def attempts(run):
    """{attempt directory: its latest result.json} under `run`."""
    latest = {}
    for path in sorted(run.rglob("result.json"), key=lambda p: p.stat().st_mtime):
        latest[path.parent.parent] = path
    return latest


def episode(result_path):
    result = json.loads(result_path.read_text())
    traj = result_path.parent / "trajectory.traj.json"
    msgs = json.loads(traj.read_text())["messages"] if traj.is_file() else []
    turns = [m for m in msgs if m.get("role") == "assistant"]
    usage = [((m.get("extra") or {}).get("response") or {}).get("usage") or {} for m in turns]
    kinds = Counter()
    for m in turns:
        for call in m.get("tool_calls") or []:
            try:
                command = json.loads(call["function"]["arguments"]).get("command", "")
                kinds.update(kinds_of(command))
            except (ValueError, KeyError, TypeError):
                kinds["unparsed"] += 1
    return {
        "proved": bool(result.get("proved")),
        "exit": result.get("exit_status")
        or (result.get("agent_result") or {}).get("exit_status")
        or (result.get("error") or "").split(":")[0]
        or None,
        "turns": len(turns),
        "gen_tokens": sum(u.get("completion_tokens") or 0 for u in usage),
        "max_context": max((u.get("prompt_tokens") or 0 for u in usage), default=0),
        "seconds": result.get("agent_elapsed_seconds") or 0,
        "kinds": kinds,
    }


def summary(name, eps):
    proved = sum(e["proved"] for e in eps)
    print(f"\n== {name}: {len(eps)} finished episodes, {proved} proved", end="")
    print(f" ({proved / len(eps):.0%})" if eps else "")
    print("exit:", dict(Counter(e["exit"] for e in eps).most_common()))
    for label, group in (
        ("proved", [e for e in eps if e["proved"]]),
        ("not proved", [e for e in eps if not e["proved"]]),
    ):
        if not group:
            continue
        mean = lambda key: round(statistics.mean(e[key] for e in group))  # noqa: E731
        calls = sum((e["kinds"] for e in group), Counter())
        per = {k: round(v / len(group), 1) for k, v in calls.most_common()}
        print(
            f"  {label:10} n={len(group):3} turns={mean('turns')} gen_tok={mean('gen_tokens')} "
            f"max_ctx={mean('max_context')} min={round(mean('seconds') / 60)} calls/ep={per}"
        )


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("runs", nargs="+", type=Path)
    args = ap.parse_args()
    for run in args.runs:
        summary(run.name, [episode(p) for p in attempts(run).values()])


if __name__ == "__main__":
    main()
