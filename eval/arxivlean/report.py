"""Score an ArXivLean run: problems resolved (proved or disproved), pass@k, per-problem verdicts
next to MathArena's leaderboard.

  .venv/bin/python eval/arxivlean/report.py .cache/arxivlean/runs/<model>/<split>
  .venv/bin/python eval/arxivlean/report.py .cache/arxivlean-0626/runs/<model>/<split>

Episodes are scored as in eval/putnambench/report.py (guard and Comparator in result.json, the
forbidden-token rule re-applied to the saved candidate); an episode resolves its problem in the
direction of the branch the guard checked (a proof-only theorem is a proof). Groups: the split,
and the problems some leaderboard model resolved (`resolved`) or none did (`unresolved`). Writes
RUN/report/{summary.json,episodes.csv,README.md} and prints the summary.
"""

import argparse
import csv
import importlib.util
import json
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location(
    "putnambench_report", HERE.parent / "putnambench/report.py"
)
scoring = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scoring)
DIRECTION = {"arxivlean_proof": "proof", "arxivlean_disproof": "disproof"}


def episode(run, index, row):
    out = scoring.episode(run, index, row)
    result = Path(out["run_dir"]) / "result.json" if out["run_dir"] else None
    guard = json.loads(result.read_text()).get("guard") or {} if result else {}
    out["verdict"] = DIRECTION.get(guard.get("declaration"), "proof") if out["proved"] else ""
    return out


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("run", type=Path, help="the run's output root (holds manifest.json)")
    p.add_argument(
        "--matharena", type=Path, help="default: matharena.json next to the run's runtime.json"
    )
    args = p.parse_args()
    manifest = json.loads((args.run / "manifest.json").read_text())
    args.matharena = args.matharena or Path(manifest["runtime"]).parent / "matharena.json"
    rows = [episode(args.run, i, row) for i, row in enumerate(manifest["tasks"])]
    samples = manifest.get("samples", 1)
    ks = sorted({1, *(k for k in (2, 4, 8, 16, 32) if k <= samples), samples})
    groups = {manifest["split"]: rows}
    if manifest["split"] == "all":
        groups |= {t: [r for r in rows if r["tier"] == t] for t in ("resolved", "unresolved")}
    summary = {name: scoring.summarise(group, ks) for name, group in groups.items() if group}
    verdicts = defaultdict(set)
    for r in rows:
        if r["verdict"]:
            verdicts[r["problem_id"]].add(r["verdict"])
    board = {}
    if args.matharena.is_file():
        for problem in json.loads(args.matharena.read_text()):
            solved = [m for m, v in problem["models"].items() if v["correct"]]
            board[problem["problem_id"]] = solved
    for name, group in groups.items():
        if name in summary:
            ids = {r["problem_id"] for r in group}
            summary[name]["disproved_problems"] = sum("disproof" in verdicts[p] for p in ids)

    out = args.run / "report"
    out.mkdir(exist_ok=True)
    data = {"split": manifest["split"], "samples": samples, "groups": summary,
            "verdicts": {p: sorted(v) for p, v in sorted(verdicts.items())}}  # fmt: skip
    (out / "summary.json").write_text(json.dumps(data, indent=2) + "\n")
    with (out / "episodes.csv").open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    header = ["group", "resolved", "of which disproved", "finished",
              *[f"pass@{k}" for k in ks], "episodes done"]  # fmt: skip
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    for name, s in summary.items():
        cells = [name, str(s["proved_problems"]), str(s["disproved_problems"]),
                 f"{s['finished_problems']}/{s['problems']}"]  # fmt: skip
        cells += [f"{100 * s[f'pass@{k}']:.1f}%" if f"pass@{k}" in s else "-" for k in ks]
        cells.append(f"{s['finished_episodes']}/{s['episodes']}")
        lines.append("| " + " | ".join(cells) + " |")
    lines += ["", "Exit statuses: " + json.dumps(summary[manifest["split"]]["exit_status"])]
    if verdicts:
        lines += ["", "| problem | ours | MathArena models that resolved it |", "|---|---|---|"]
        for pid, found in sorted(verdicts.items()):
            lines.append(
                f"| {pid} | {', '.join(sorted(found))} | {', '.join(board.get(pid, [])) or '-'} |"
            )
    (out / "README.md").write_text(f"# {args.run.name}\n\n" + "\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
