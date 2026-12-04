"""Score a PutnamBench or FATE run: proved counts, pass@k, exit statuses, per-episode rows.

  .venv/bin/python eval/putnambench/report.py .cache/putnambench/runs/<model>/<run>

Reads RUN/manifest.json (eval/putnambench/prepare.py or eval/fate/prepare.py manifest) and every
RUN/NNNN/*/result.json. A row continued by the continuation runs RUN-continue<k>
(mini_lean/continue_runs.py) is scored by its latest attempt, and an attempt that the run's
deadline cut off under its token budget is pending until continued. An episode counts as proved
only when the guard passed and Comparator accepted (`proved`) and its candidate has no forbidden
token (mini_lean/guard.py), checked again here. Writes RUN/report/{summary.json,episodes.csv,
README.md} and prints the summary table.
"""

import argparse
import csv
import json
import os
import sys
from collections import Counter, defaultdict
from math import comb
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ.setdefault("MSWEA_SILENT_STARTUP", "1")
from mini_lean import continue_runs  # noqa: E402
from mini_lean.guard import forbidden  # noqa: E402
from mini_lean.local_model import TOTAL  # noqa: E402


def pass_at_k(n, c, k):
    """Unbiased pass@k from n samples with c correct (Chen et al., 2021)."""
    return 1.0 if n - c < k else 1.0 - comb(n - c, k) / comb(n, k)


def exit_status(result):
    if result is None or continue_runs.cut(result):
        return "pending"
    agent = result.get("agent_result") or {}
    status = agent.get("exit_status") or (result.get("error") or "error").split(":")[0]
    return status


def episode(run, index, row):
    """Latest result of manifest row `index`: of its latest continuation if any, and of the
    latest attempt there (a reclaimed task can have several)."""
    chain = continue_runs.chain(run, index)
    folder = chain[-1][0] / f"{chain[-1][1]:04}"
    results = sorted(folder.glob("*/result.json"), key=lambda p: p.stat().st_mtime)
    result = json.loads(results[-1].read_text()) if results else None
    guard = (result or {}).get("guard") or {}
    candidate = results[-1].parent / "candidate/Main.lean" if results else None
    tokens = forbidden(candidate.read_text()) if candidate and candidate.is_file() else []
    proved = bool(result and result.get("proved")) and not tokens
    return {
        "index": index,
        "problem_id": row["problem_id"],
        "tier": row["tier"] or "",
        "copy": row["copy"],
        "proved": proved,
        "exit_status": exit_status(result),
        "guard_reasons": "; ".join(guard.get("reasons", [])),
        "forbidden": ",".join(tokens),
        "model_calls": (result or {}).get("model_calls"),
        "agent_seconds": round((result or {}).get("agent_elapsed_seconds") or 0),
        "wall_limit": (result or {}).get("wall_time_limit_seconds"),
        "completion_tokens": (result or {}).get(TOTAL),
        "token_budget": (result or {}).get("token_budget"),
        "continued": len(chain) - 1,
        "run_dir": str(results[-1].parent) if results else "",
    }


def summarise(rows, ks):
    """Per-problem sample counts -> proved / pass@k over the problems with all samples done."""
    by_problem = defaultdict(list)
    for r in rows:
        by_problem[r["problem_id"]].append(r)
    finished = {
        p: eps for p, eps in by_problem.items() if all(e["exit_status"] != "pending" for e in eps)
    }
    n_samples = min((len(eps) for eps in by_problem.values()), default=0)
    summary = {
        "problems": len(by_problem),
        "finished_problems": len(finished),
        "episodes": len(rows),
        "finished_episodes": sum(r["exit_status"] != "pending" for r in rows),
        "proved_problems": sum(any(e["proved"] for e in eps) for eps in finished.values()),
        "proved_episodes": sum(r["proved"] for r in rows),
        "exit_status": dict(Counter(r["exit_status"] for r in rows).most_common()),
        "guard_failures_after_submit": sum(
            r["exit_status"] == "Submitted" and not r["proved"] for r in rows
        ),
        "rejected_for_forbidden_tokens": [r["index"] for r in rows if r["forbidden"]],
        "token_budgets": sorted({r["token_budget"] for r in rows if r["token_budget"]}),
        "continued_episodes": sum(r["continued"] > 0 for r in rows),
    }
    for k in ks:
        if k <= n_samples and finished:
            summary[f"pass@{k}"] = sum(
                pass_at_k(len(eps), sum(e["proved"] for e in eps), k) for eps in finished.values()
            ) / len(finished)
    return summary  # fmt: skip


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("run", type=Path, help="the run's output root (holds manifest.json)")
    p.add_argument("--manifest", type=Path, help="default: RUN/manifest.json")
    args = p.parse_args()
    manifest = json.loads((args.manifest or args.run / "manifest.json").read_text())
    rows = [episode(args.run, i, row) for i, row in enumerate(manifest["tasks"])]
    samples = manifest.get("samples", 1)
    ks = sorted({1, *(k for k in (2, 4, 8, 16, 32) if k <= samples), samples})
    groups = {manifest["split"]: rows}
    summary = {name: summarise(group, ks) for name, group in groups.items()}

    out = args.run / "report"
    out.mkdir(exist_ok=True)
    data = {"split": manifest["split"], "samples": samples, "groups": summary}
    (out / "summary.json").write_text(json.dumps(data, indent=2) + "\n")
    with (out / "episodes.csv").open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    header = ["group", "proved", "finished", *[f"pass@{k}" for k in ks], "episodes done"]
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    for name, s in summary.items():
        cells = [name, str(s["proved_problems"]), f"{s['finished_problems']}/{s['problems']}"]
        cells += [f"{100 * s[f'pass@{k}']:.1f}%" if f"pass@{k}" in s else "-" for k in ks]
        cells.append(f"{s['finished_episodes']}/{s['episodes']}")
        lines.append("| " + " | ".join(cells) + " |")
    lines += ["", "Exit statuses: " + json.dumps(summary[manifest["split"]]["exit_status"])]
    flagged = summary[manifest["split"]]["rejected_for_forbidden_tokens"]
    if flagged:
        lines.append(f"Candidates with forbidden tokens (not proved): rows {flagged}")
    main_group = summary[manifest["split"]]
    if budgets := main_group["token_budgets"]:
        lines.append(
            f"Token budget: {', '.join(f'{b:,}' for b in budgets)} completion tokens per attempt; "
            f"{main_group['continued_episodes']} episodes continued after the deadline"
        )
    (out / "README.md").write_text(f"# {args.run.name}\n\n" + "\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
