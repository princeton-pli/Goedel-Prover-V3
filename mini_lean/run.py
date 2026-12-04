"""Run one Lean task with mini-lean-agent against a model on an OpenAI-compatible server.

The agent's commands run in the Apptainer image (mini_lean/apptainer.py). The model loop is
mini_lean/local_model_compaction.py SummaryModel (forced close, drop-forced thinking, summary
compaction). A task with a guard fingerprint in its task.json is scored by the statement guard (mini_lean/guard.py) and, with
--comparator, by Comparator (mini_lean/comparator.py); result.json holds the verdict.
"""

import argparse
import json
import math
import os
import re
import resource
import secrets
import shlex
import shutil
import signal
import sys
import time
from pathlib import Path

from mini_lean import ROOT
from mini_lean.apptainer import ApptainerEnvironment

STUDENT = "mini_lean.local_model_compaction.SummaryModel"
INSTRUCTION = "Replace the sorry in Main.lean with a complete proof."  # task.json can override
# Upstream's declaration pattern plus Lean's subscript identifier characters (e.g. `eval₂`).
_NAME_PART = r"[A-Za-z_][A-Za-z0-9_'₀-₉ₐ-ₜᵢ-ᵪⱼ]*"
DECLARATION_PATTERN = re.compile(rf"{_NAME_PART}(?:\.{_NAME_PART})*\Z")


class RunDeadline(BaseException):
    """Escape HTTP retry handlers when the trajectory's hard deadline expires."""


def feedback_limit(value):
    """--check-feedback: a non-negative number of submissions, or `unlimited` (inf)."""
    if value.strip() == "unlimited":
        return math.inf
    number = int(value)
    if number < 0:
        raise ValueError(value)
    return number


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("--api-base", help="OpenAI-compatible server ending in /v1 (e.g. vLLM)")
    result.add_argument("--model", help="the served model name")
    result.add_argument("--image", type=Path, default=ROOT / ".cache/lean-agent.sif")
    result.add_argument(
        "--task",
        type=Path,
        required=True,
        help="task directory: Main.lean, lean-toolchain and task.json (scripts/prepare_tasks.py)",
    )
    result.add_argument(
        "--runtime", type=Path, help="Trusted JSON with read-only Lean/library mounts"
    )
    result.add_argument("--output-root", type=Path, default=ROOT / ".cache/mini-lean/runs")
    result.add_argument(
        "--steps",
        type=int,
        help="Model calls, a continued attempt's earlier ones included; 0 disables the limit; "
        "default: 10, none with --continue-from",
    )
    result.add_argument("--seconds", type=int, default=300, help="the agent's wall limit")
    result.add_argument("--command-timeout", type=int, default=30)
    result.add_argument(
        "--preflight-timeout",
        type=int,
        help="Seconds for the task's first compile; default: max(60, --command-timeout)",
    )
    result.add_argument(
        "--verify-timeout",
        type=int,
        help="Seconds for the final check of the candidate; default: max(60, --command-timeout)",
    )
    result.add_argument(
        "--command-memory",
        type=int,
        default=0,
        help="Memory cap in MB for each process a command starts (agent and final check); 0: none",
    )
    result.add_argument("--max-tokens", type=int, default=4096)
    result.add_argument(
        "--temperature",
        type=float,
        help="Default: the server's (generation_config for vLLM)",
    )
    result.add_argument("--request-timeout", type=float, default=1800)
    result.add_argument(
        "--preflight-only", action="store_true", help="Check setup without model calls"
    )
    result.add_argument(
        "--check-feedback",
        type=feedback_limit,
        default=0,
        help="Submissions per attempt that the statement guard may turn back, or `unlimited`: the "
        "agent gets the reasons as the submit command's output and goes on (0, the default, ends "
        "the attempt at its first submission; a continued attempt's earlier ones count)",
    )
    result.add_argument(
        "--continue-from",
        type=Path,
        help="A trajectory.traj.json of an attempt with this model and task that the "
        "wall clock or a limit stopped (with --check-feedback, also one whose submission the final "
        "check rejected), to continue as if its budget had been larger (mini_lean/continuation.py)",
    )
    result.add_argument(
        "--token-budget",
        type=int,
        default=0,
        help="Completion tokens of all the attempt's model requests, a continued "
        "attempt's earlier ones included; 0 disables the limit",
    )
    result.add_argument(
        "--comparator",
        type=Path,
        help="Directory with the comparator, lean4export and landrun binaries "
        "(scripts/setup_comparator.sh): also check candidates that pass the guard with "
        "Comparator (mini_lean/comparator.py); needs --runtime",
    )
    result.add_argument(
        "--comparator-timeout",
        type=int,
        help="Seconds for the Comparator check; default: twice the final-check limit",
    )
    return result


def step_limit(args):
    if args.steps is not None:
        return args.steps
    return 0 if args.continue_from else 10


def task_metadata(task):
    metadata = task / "task.json"
    if metadata.is_file():
        return json.loads(metadata.read_text())
    raise ValueError(f"Missing task metadata: {metadata}")


def unique_dir(parent, prefix):
    """A new directory `parent/<prefix><random>`. Unlike tempfile.mkdtemp (always 0700), it gets
    the mode and inherited ACL of a plain mkdir, so users sharing a run can read each other's."""
    while True:
        path = parent / f"{prefix}{secrets.token_hex(4)}"
        try:
            path.mkdir()
            return path
        except FileExistsError:
            continue


def stage(output_root, task):
    output_root.mkdir(parents=True, exist_ok=True)
    run_dir = unique_dir(output_root.resolve(), task.name + "-")
    work = run_dir / "work"
    work.mkdir()
    for name in ("Main.lean", "lean-toolchain"):
        (work / name).write_bytes((task / name).read_bytes())
    verifier = run_dir / "verification"
    verifier.mkdir()
    (verifier / "Challenge.lean").write_bytes((task / "Main.lean").read_bytes())
    (verifier / "lean-toolchain").write_bytes((task / "lean-toolchain").read_bytes())
    (verifier / "lakefile.toml").write_text(
        'name = "verification"\nversion = "0.1.0"\n'
        '[[lean_lib]]\nname = "Challenge"\n[[lean_lib]]\nname = "Solution"\n'
    )
    return run_dir, work, verifier


def preflight(environment, verifier, version="4.34.0", timeout=None, markers=()):
    result = environment.run(
        "lean --version && lean -j1 Main.lean", timeout=timeout or max(60, environment.timeout)
    )
    if result["returncode"] or not re.search(
        rf"\bversion {re.escape(version)}(?=[,) ])", result["output"]
    ):
        raise RuntimeError(f"Lean {version} task preflight failed:\n" + result["output"])
    # Both direct paths and an in-task symlink must fail to expose a trusted file.
    probe = environment.task_dir / "outside-link"
    probe.symlink_to(verifier / "Challenge.lean")
    try:
        command = (
            f"test ! -r {shlex.quote(str(verifier / 'Challenge.lean'))} && "
            "test ! -r /work/outside-link"
        )
        isolation = environment.run(command)
        if isolation["returncode"]:
            raise RuntimeError("Apptainer isolation preflight failed:\n" + isolation["output"])
    finally:
        probe.unlink(missing_ok=True)
    if markers:
        from mini_lean import sandbox

        found, _ = sandbox.check(environment, markers)
        if found:
            raise RuntimeError(f"Apptainer identity preflight failed: the container shows {found}")
    return result


def save_candidate(work, destination):
    # Never follow a candidate symlink into the host or consume a FIFO/device.
    import stat

    fd = os.open(work / "Main.lean", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > 256_000:
            raise ValueError("Candidate must be a regular Lean file of at most 256 KB")
        destination.write_bytes(source.read(256_001))


def submit_check(args, metadata, work, run_dir, runtime, rejected):
    """The statement guard of the final check on a submission (--check-feedback): None accepts
    it, else the guard's reasons for the agent, appended to `rejected`."""
    if len(rejected) >= args.check_feedback:
        return None
    from mini_lean.guard import check, feedback

    verify_timeout = args.verify_timeout or max(60, args.command_timeout)
    directory = unique_dir(run_dir, "submit-check-")
    try:
        save_candidate(work, directory / "Main.lean")
        checker = ApptainerEnvironment(
            directory,
            args.image,
            timeout=verify_timeout,
            runtime=runtime,
            memory_mb=args.command_memory or None,
        )
        alternatives = [a["guard"] for a in metadata.get("alternatives", [])]
        source = (directory / "Main.lean").read_text()
        report = check(
            checker, source, metadata["guard"], timeout=verify_timeout, alternatives=alternatives
        )
    except Exception:  # left to the final check
        return None
    finally:
        shutil.rmtree(directory, ignore_errors=True)
    if report["ok"]:
        return None
    rejected.append(report["reasons"])
    return feedback(report["reasons"], bool(alternatives))


def build_agent(args, work, run_dir, environment):
    from minileanagent.runner import build_agent as upstream_build_agent

    verify = sys.modules.get("minileanagent.verify")  # imported by the runner
    if verify is not None:
        verify._DECLARATION_PATTERN = DECLARATION_PATTERN

    model_kwargs = {"max_tokens": args.max_tokens}
    if args.temperature is not None:
        model_kwargs["temperature"] = args.temperature
    model_config = {
        "api_base": args.api_base,
        "request_timeout": args.request_timeout,
        "model_kwargs": model_kwargs,
    }
    if args.token_budget:
        model_config["token_budget"] = args.token_budget
    agent = upstream_build_agent(
        project=work,
        target="Main.lean",
        declaration=task_metadata(args.task)["declaration"],
        trajectory_path=run_dir / "trajectory.traj.json",
        model_name=args.model,
        model_class=STUDENT,
        model_config=model_config,
        step_limit=step_limit(args),
        cost_limit=0,
        wall_time_limit_seconds=args.seconds,
        command_timeout_seconds=args.command_timeout,
        lean_command="lean -j1 {target}",
    )
    # Upstream constructs LocalEnvironment but does not execute anything in its
    # constructor. Replace it before rendering prompts or running any action.
    agent.env = environment
    agent.extra_template_vars["lean_project"] = "/work"
    # tenacity retries every exception not listed here, BaseException included: the one-shot
    # deadline alarm raised during a request must end the run, not resend the request
    agent.model.abort_exceptions = [*agent.model.abort_exceptions, RunDeadline]
    return agent


def run(args):
    if any(
        value <= 0
        for value in (
            args.seconds,
            args.command_timeout,
            args.max_tokens,
            args.request_timeout,
        )
    ):
        raise ValueError("All limits must be positive")
    if args.check_feedback < 0:
        raise ValueError("--check-feedback must be non-negative")
    if not args.preflight_only and not (args.api_base and args.model):
        raise ValueError("--api-base and --model are required")
    if step_limit(args) < 0:
        raise ValueError("The step limit must be non-negative")
    if args.token_budget < 0:
        raise ValueError("The token budget must be non-negative")
    os.environ["MSWEA_SILENT_STARTUP"] = "1"
    os.environ["MSWEA_GLOBAL_CONFIG_DIR"] = str(ROOT / ".cache/mini-lean/config")
    metadata = {} if args.preflight_only else task_metadata(args.task)
    version = (args.task / "lean-toolchain").read_text().strip().split(":v")[-1]
    runtime = json.loads(args.runtime.read_text()) if args.runtime else None
    if args.comparator and not runtime:
        raise ValueError("--comparator needs --runtime (the toolchain and libraries to check with)")
    if args.continue_from:
        from mini_lean import continuation

        continuation.load(args.continue_from, args.check_feedback > 0)  # refuse before any setup
    run_dir, work, verifier = stage(args.output_root, args.task)
    print(f"Run directory: {run_dir}", flush=True)
    # A packed runtime (mini_lean/sandbox.py) is unpacked on this machine's local disk, and /work
    # moves there too, so no mount shows where the repository lives.
    agent_runtime, local, markers = runtime, None, ()
    if runtime and runtime.get("archive"):
        from mini_lean import sandbox

        agent_runtime = sandbox.local_runtime(runtime)
        local = sandbox.LocalWork(work)
        work = local.path
        sources = [runtime["lean_root"], *runtime.get("libraries", {}).values()]
        markers = sandbox.host_markers([os.path.commonpath(sources), ROOT])
    environment = ApptainerEnvironment(
        work,
        args.image,
        timeout=args.command_timeout,
        runtime=agent_runtime,
        memory_mb=args.command_memory or None,
    )
    preflight_result = preflight(environment, verifier, version, args.preflight_timeout, markers)
    (run_dir / "preflight.json").write_text(json.dumps(preflight_result, indent=2) + "\n")
    if args.preflight_only:
        print(
            f"Preflight passed: Lean {version}, task compilation and mount isolation; no model calls."
        )
        return 0

    from mini_lean.continuation import snapshot
    from mini_lean.local_model import TOTAL

    agent = build_agent(args, work, run_dir, environment)
    rejected = []  # the guard's reasons for each submission it turned back
    continued = None
    if args.continue_from:
        instruction = metadata.get("instruction", INSTRUCTION)
        continued = continuation.start(
            agent,
            args.continue_from,
            work,
            environment,
            run_dir,
            instruction,
            submitted=args.check_feedback > 0,
        )
        # The attempt's earlier rejected submissions count, its last one included
        rejected += continued.pop("rejected_submissions", [])
        print(
            f"Continuing {args.continue_from} after message {continued['messages']} "
            f"({continued['model_calls']} model calls, {continued[TOTAL]:,} completion tokens)",
            flush=True,
        )
        if mismatched := continued.get("replay", {}).get("mismatched"):
            print(f"Rebuilding /work: {len(mismatched)} commands gave other output", flush=True)
    if args.check_feedback and "guard" in metadata:  # after /work is rebuilt
        environment.submit_check = lambda: submit_check(
            args, metadata, work, run_dir, agent_runtime, rejected
        )
    # /work at each compaction, for a later continuation (a continued attempt counts its earlier
    # crossings)
    snapshot(agent, work, run_dir, continued.pop("crossings") if continued else 0)
    report = {
        "model": args.model,
        "model_loop": "student",
        "api_base": args.api_base,
        "reasoning_effort": getattr(agent.model.config, "reasoning_effort", None),
        "max_tokens": args.max_tokens,
        "declaration": metadata["declaration"],
        "task": metadata,
        "lean_version": version,
        "verified": False,
        "step_limit": step_limit(args),
        "wall_time_limit_seconds": args.seconds,
        "request_timeout": args.request_timeout,
        "token_budget": args.token_budget or None,
    }
    if continued:
        report["continuation"] = continued
    if args.check_feedback:
        limit = args.check_feedback
        report["check_feedback"] = limit if math.isfinite(limit) else "unlimited"
        report["rejected_submissions"] = rejected

    def deadline(signum, frame):
        raise RunDeadline("Trajectory wall time limit reached")

    previous = signal.signal(signal.SIGALRM, deadline)
    started = time.monotonic()
    signal.alarm(args.seconds)
    try:
        report["agent_result"] = agent.run(metadata.get("instruction", INSTRUCTION))
    except (Exception, RunDeadline) as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
        report.update(model_calls=agent.n_calls)
        report[TOTAL] = agent.model.completion_tokens
        report["agent_elapsed_seconds"] = time.monotonic() - started

    try:
        candidate_dir = run_dir / "candidate"
        candidate_dir.mkdir()
        save_candidate(work, candidate_dir / "Main.lean")
        verify_timeout = args.verify_timeout or max(60, args.command_timeout)
        checker = ApptainerEnvironment(
            candidate_dir,
            args.image,
            timeout=verify_timeout,
            runtime=agent_runtime,
            memory_mb=args.command_memory or None,
        )
        if "guard" in metadata:
            # Fixed statement and standard axioms, checked in a fresh container
            # (mini_lean/guard.py).
            from mini_lean.guard import check

            source = (candidate_dir / "Main.lean").read_text()
            # A prove-or-disprove task lists its other branches (fingerprint and challenge file).
            alternatives = metadata.get("alternatives", [])
            branches = {metadata["guard"]["declaration"]: "Main.lean"}
            branches |= {a["guard"]["declaration"]: a["challenge"] for a in alternatives}
            report["guard"] = check(
                checker,
                source,
                metadata["guard"],
                timeout=verify_timeout,
                alternatives=[a["guard"] for a in alternatives],
            )
            report["proved"] = report["guard"]["ok"]
            report["verification"] = "guard: fixed statement, standard axioms"
            if args.comparator and report["proved"]:
                # The trusted check, on the host with the same toolchain and libraries. Until it
                # returns, the attempt is unproved: a check that fails to run proves nothing.
                report["proved"] = False
                report["comparator"] = {"ok": False, "error": "the check did not finish"}
                from mini_lean import comparator

                declaration = report["guard"]["declaration"]
                report["comparator"] = comparator.check(
                    args.comparator,
                    runtime,
                    (args.task / branches[declaration]).read_text(),
                    source,
                    declaration,
                    (args.task / "lean-toolchain").read_text(),
                    timeout=args.comparator_timeout or 2 * verify_timeout,
                    keep=run_dir / "comparator",
                )
                report["proved"] = report["comparator"]["ok"]
                report["verification"] = "guard and Comparator"
                if report["proved"]:
                    # The report keeps the verdict; only a rejected project is kept for inspection.
                    shutil.rmtree(run_dir / "comparator", ignore_errors=True)
        else:
            # This is deliberately only a compiler diagnostic in a fresh container.
            # It does not compare the statement or award a proof-success score.
            report["compiler_check"] = checker.run("lean -j1 Main.lean")
            report["verification"] = "not_run: the task has no guard fingerprint"
    except Exception as exc:
        report["verification_error"] = f"{type(exc).__name__}: {exc}"
    finally:
        usage = resource.getrusage(resource.RUSAGE_SELF)
        report["controller_cpu_seconds"] = usage.ru_utime + usage.ru_stime
        report["controller_peak_memory_mb"] = usage.ru_maxrss / 1024
        if local:
            local.close()  # /work back into the run directory
        agent.save(run_dir / "trajectory.traj.json", {"info": {"run": report}})
        (run_dir / "result.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
    if "guard" in metadata:
        return 0 if report.get("proved") else 1
    return (
        0
        if (
            report.get("agent_result", {}).get("exit_status") == "Submitted"
            and report.get("compiler_check", {}).get("returncode") == 0
        )
        else 1
    )


def main():
    args = parser().parse_args()
    try:
        return run(args)
    except (ValueError, RuntimeError) as exc:
        raise SystemExit(str(exc)) from exc


if __name__ == "__main__":
    raise SystemExit(main())
