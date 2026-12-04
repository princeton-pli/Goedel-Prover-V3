"""Run many mini-lean tasks against one model server, claiming them from a shared queue.

Every worker runs `python -m mini_lean.run` for one task at a time. A task is claimed by
creating `OUT/claims/NNNN` (mkdir is atomic), so several pools (one per model server) can share
one manifest and output root; a `done` file marks a finished claim, and `owner.json` names the
pool's host, process and its start time. With `--deadline` (epoch seconds), workers stop
claiming when less than `--min-seconds` would remain for a task. A task whose checked compile
time (`compile_seconds` in the manifest) is long gets a longer Lean command limit, which also
bounds its preflight and final compile.

A pool that was stopped leaves claims without `done`. `--reclaim` releases those whose pool
process on this host is gone, so starting the same run again picks up the interrupted tasks;
`--reclaim-all` releases every claim without `done`, for when no pool of the run is running on any
host. A row with `continue_from` continues that unfinished attempt with the same model
(mini_lean/continuation.py; its `replay_seconds` is added to the time the task may take before
the agent starts, for rebuilding /work), and a row's `token_budget` (else `--token-budget`) caps
the completion tokens of the attempt, counted from its start. A row's `check_feedback` (a number
or "unlimited"; else `--check-feedback`) is its mini_lean/run.py --check-feedback. Every task must
carry a guard fingerprint (`guard` in its task.json, mini_lean/guard.py), so every attempt is
scored the same way; with `--comparator`, candidates that pass the guard are also checked by
Comparator (mini_lean/comparator.py), given twice the final-check limit.

Agents always run on a packed runtime (mini_lean/sandbox.py): a manifest whose runtime has no
archive runs with the matching pack, and the pool exits if there is none.
"""

import argparse
import json
import math
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from mini_lean import sandbox

GRACE = 300  # seconds after the agent's wall limit for the final compile and result
# The check compiled one task per CPU; a pool runs more agents than the machine has CPUs, so a
# compile can take several times as long as it did in the check.
COMPILE_FACTOR = 3


def claim(claims, index, owner):
    path = claims / f"{index:04}"
    try:
        path.mkdir()
    except FileExistsError:
        return None
    (path / "owner.json").write_text(json.dumps(owner) + "\n")
    return path


def attempt_proved(out):
    """Whether the attempt in `out` proved its task, by its latest result.json."""
    results = sorted(out.glob("*/result.json"), key=lambda p: p.stat().st_mtime)
    try:
        return bool(results and json.loads(results[-1].read_text()).get("proved"))
    except (OSError, ValueError):
        return False


def process_start(pid):
    """The start time of process `pid` on this host (clock ticks since boot), or None if it does
    not run; with the pid, it tells a pool process from a later process with the same pid."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    fields = stat.rsplit(")", 1)[1].split()
    return None if fields[0] in ("Z", "X") else fields[19]


def owner_alive(owner, host=None):
    """Whether the pool process that wrote `owner` still runs; None if it ran on another host."""
    if owner.get("host") != (host or socket.gethostname()):
        return None
    start = process_start(owner.get("pid"))
    return start is not None and start == owner.get("start")


def claim_dirs(claims):
    """Claim folders in row order (names are row indices padded to at least 4 digits)."""
    return sorted((p for p in claims.iterdir() if p.name.isdigit()), key=lambda p: int(p.name))


def reclaim(claims, everything=False):
    """Release claims without `done` whose pool process on this host is gone (with `everything`,
    every claim without `done`: no pool of the run may be running)."""
    released = []
    for path in claim_dirs(claims):
        if (path / "done").exists():
            continue
        try:
            owner = json.loads((path / "owner.json").read_text())
        except (OSError, ValueError):
            continue  # being written right now
        if not everything and owner_alive(owner) is not False:
            continue
        try:  # rename is atomic: one of several racing pools wins
            stale = f"{path.name}.stale-{int(time.time())}-{os.getpid()}-{secrets.token_hex(2)}"
            path.rename(path.with_name(stale))
            released.append(int(path.name))
        except OSError:
            pass
    return released


def task_seconds(deadline, limit, minimum, now=None, overhead=0):
    """Agent wall limit for a task started now; `overhead` is its preflight and final compile.
    Without a deadline, the full limit."""
    if deadline is None:
        return limit
    left = deadline - (now or time.time()) - GRACE - overhead
    return min(limit, int(left)) if left >= minimum else None


def lean_timeouts(task, args):
    """(command, preflight, final check, Comparator) limits in seconds for one manifest row; the
    preflight also covers rebuilding a continued attempt's /work."""
    command = max(args.command_timeout, math.ceil(COMPILE_FACTOR * task.get("compile_seconds", 0)))
    preflight = max(args.preflight_timeout, command) + task.get("replay_seconds", 0)
    verify = max(args.verify_timeout or 0, command)
    return command, preflight, verify, 2 * verify if getattr(args, "comparator", None) else 0


def run_task(args, index, task, claim_path, runtime, seconds):
    out = Path(args.out) / f"{index:04}"
    out.mkdir(parents=True, exist_ok=True)
    timeout, preflight, verify, compare = lean_timeouts(task, args)
    request = args.request_timeout or seconds
    command = [
        sys.executable, "-m", "mini_lean.run",
        "--api-base", args.api_base, "--model", args.model,
        "--task", task["task"], "--output-root", str(out), "--runtime", runtime,
        "--steps", str(args.steps), "--seconds", str(seconds),
        "--command-timeout", str(timeout), "--preflight-timeout", str(preflight),
        "--verify-timeout", str(verify), "--max-tokens", str(args.max_tokens),
        "--command-memory", str(args.command_memory),
        # A reply cannot outlive the attempt
        "--request-timeout", str(min(seconds, request)),
    ]  # fmt: skip
    if args.temperature is not None:
        command += ["--temperature", str(args.temperature)]
    if args.comparator:
        command += ["--comparator", str(args.comparator), "--comparator-timeout", str(compare)]
    if task.get("continue_from"):
        command += ["--continue-from", task["continue_from"]]
    if budget := task.get("token_budget", args.token_budget):
        command += ["--token-budget", str(budget)]
    command += ["--check-feedback", str(task.get("check_feedback", args.check_feedback))]
    start = time.time()
    with (out / "controller.log").open("w") as log:
        try:
            returncode = subprocess.run(
                command,
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=preflight + seconds + verify + compare + GRACE,
            ).returncode
        except subprocess.TimeoutExpired:
            returncode = "timeout"
    done = {
        "returncode": returncode,
        "proved": attempt_proved(out),
        "seconds": round(time.time() - start, 1),
        "limit": seconds,
        "command_timeout": timeout,
        "verify_timeout": verify,
    }
    (claim_path / "done").write_text(json.dumps(done) + "\n")
    return done


def worker(args, tasks, runtime, owner, lock, counts):
    claims = Path(args.out) / "claims"
    for index, task in enumerate(tasks):
        seconds = task_seconds(
            args.deadline,
            args.seconds,
            args.min_seconds,
            overhead=sum(lean_timeouts(task, args)[1:]),
        )
        if seconds is None:
            continue  # a task with shorter compiles may still fit
        path = claim(claims, index, owner)
        if path is None:
            continue
        print(f"claimed {index:04} {Path(task['task']).name} for {seconds} s", flush=True)
        with lock:
            counts["running"] = counts.get("running", 0) + 1
        try:
            done = run_task(args, index, task, path, runtime, seconds)
        finally:
            with lock:
                counts["running"] -= 1
        print(f"done {index:04} {json.dumps(done)}", flush=True)
        with lock:
            counts["done"] += 1


def unguarded(tasks):
    """Task directories of `tasks` whose task.json has no guard fingerprint."""
    missing = set()
    for task in {t["task"] for t in tasks}:
        metadata = Path(task) / "task.json"
        if not metadata.is_file() or "guard" not in json.loads(metadata.read_text()):
            missing.add(task)
    return sorted(missing)


def feedback_limit(value):
    """--check-feedback: a non-negative number of submissions, or `unlimited`."""
    if value.strip() == "unlimited":
        return value.strip()
    if int(value) < 0:
        raise ValueError(value)
    return int(value)


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--manifest", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True, help="shared root for claims and results")
    p.add_argument("--api-base", required=True, help="OpenAI-compatible server ending in /v1")
    p.add_argument("--model", required=True, help="the served model name")
    p.add_argument("--workers", type=int, default=16, help="concurrent agents on this server")
    p.add_argument(
        "--deadline",
        type=float,
        help="epoch seconds after which no attempt may still run; default: none",
    )
    p.add_argument("--seconds", type=int, default=3600, help="agent wall limit per task")
    p.add_argument(
        "--min-seconds", type=int, default=900, help="with --deadline: do not start a shorter task"
    )
    reclaim_group = p.add_mutually_exclusive_group()
    reclaim_group.add_argument(
        "--reclaim", action="store_true", help="release claims of pools on this host that are gone"
    )
    reclaim_group.add_argument(
        "--reclaim-all",
        action="store_true",
        help="release every claim without `done` (no pool of the run may be running)",
    )
    p.add_argument("--steps", type=int, default=200)
    p.add_argument("--command-timeout", type=int, default=120, help="minimum Lean command limit")
    p.add_argument("--preflight-timeout", type=int, default=600, help="minimum preflight limit")
    p.add_argument(
        "--verify-timeout", type=int, help="minimum final-check limit; default: the command limit"
    )
    p.add_argument(
        "--command-memory", type=int, default=0, help="per-process memory cap in MB; 0: none"
    )
    p.add_argument("--max-tokens", type=int, default=32768)
    p.add_argument(
        "--request-timeout", type=int, help="seconds per model request; default: the wall limit"
    )
    p.add_argument("--temperature", type=float)
    p.add_argument(
        "--token-budget",
        type=int,
        default=0,
        help="completion tokens per attempt for rows without `token_budget`; 0: no limit",
    )
    p.add_argument(
        "--check-feedback",
        type=feedback_limit,
        default=0,
        help="mini_lean/run.py --check-feedback for rows without `check_feedback`",
    )
    p.add_argument(
        "--comparator",
        type=Path,
        help="Comparator binaries directory (scripts/setup_comparator.sh)",
    )
    p.add_argument("--stagger", type=float, default=2.0, help="seconds between worker starts")
    return p


def main():
    args = parser().parse_args()
    manifest = json.loads(args.manifest.read_text())
    tasks, runtime = manifest["tasks"], str(sandbox.packed_runtime(manifest["runtime"]))
    if args.comparator:
        from mini_lean.comparator import BINARIES

        if missing := [b for b in BINARIES if not os.access(args.comparator / b, os.X_OK)]:
            raise SystemExit(f"{args.comparator} lacks {missing}; run scripts/setup_comparator.sh")
    if ungated := unguarded(tasks):
        raise SystemExit(
            f"{len(ungated)} tasks have no guard fingerprint, e.g. {ungated[0]}; "
            "prepare them with scripts/prepare_tasks.py or eval/*/prepare.py"
        )
    claims = args.out / "claims"
    claims.mkdir(parents=True, exist_ok=True)
    pid = os.getpid()
    owner = {"host": socket.gethostname(), "pid": pid, "start": process_start(pid)}
    owner["time"] = time.time()
    if args.reclaim or args.reclaim_all:
        released = reclaim(claims, everything=args.reclaim_all)
        print(f"released stale claims: {released}", flush=True)
    lock, counts, threads = threading.Lock(), {"done": 0}, []
    for _ in range(args.workers):
        thread = threading.Thread(target=worker, args=(args, tasks, runtime, owner, lock, counts))
        thread.start()
        threads.append(thread)
        time.sleep(args.stagger)  # spread the first prefills and Lean startups
    for thread in threads:
        thread.join()
    sandbox.prune()  # local copies no attempt still uses (mini_lean/sandbox.py)
    finished = sum((claims / f"{i:04}" / "done").exists() for i in range(len(tasks)))
    print(f"pool finished: {counts['done']} here, {finished}/{len(tasks)} done overall", flush=True)


if __name__ == "__main__":
    main()
