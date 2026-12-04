"""Comparator (Lean FRO's trusted proof checker) as a second check on candidates the guard passed.

Comparator (github.com/leanprover/comparator, the tag matching the task's Lean version) builds
the trusted Challenge.lean and the candidate Solution.lean with Lake inside a landrun (Landlock)
sandbox, exports the target's dependency closure from each with lean4export, checks that every
declaration the target's statement uses is the same in both and that the target's proof uses
no axiom beyond propext, Quot.sound and Classical.choice, and replays the solution's export
into the Lean kernel. Unlike the guard (mini_lean/guard.py), it reads no output that the
candidate's own elaboration could forge.

It runs on the host, not in the Apptainer image, with the toolchain and libraries of the task's
runtime JSON: the same read-only build the agent's container mounts. Each check gets a fresh
Lake project whose `.lake/packages` are symlinks to those libraries, pinned by the manifest of
the workspace that built them, so Lake neither fetches nor rebuilds anything and writes only to
the project's own `.lake`. scripts/setup_comparator.sh builds the binaries (comparator,
lean4export, landrun) into .cache/comparator/bin, with Comparator patched to compare the two
modules' private and hygienic names as one (scripts/comparator-module-names.patch).

Two of upstream's recommendations are not used here: the `systemd-run` restriction on AF_UNIX
sockets (a landrun escape, fixed in Linux 7.1) and the optional second kernel (nanoda).
"""

import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path

PERMITTED_AXIOMS = ["propext", "Quot.sound", "Classical.choice"]
BINARIES = ("comparator", "lean4export", "landrun")


def workspace_manifest(libraries):
    """lake-manifest.json packages for `libraries` ({name: path}), from the workspace that built
    them (the directory holding their common `.lake/packages`)."""
    # Not resolved: a package may be a link into a source cache outside the workspace.
    roots = {Path(os.path.abspath(path)).parents[2] for path in libraries.values()}
    if len(roots) != 1:
        raise ValueError(f"libraries come from several workspaces: {sorted(map(str, roots))}")
    root = roots.pop()
    manifest = json.loads((root / "lake-manifest.json").read_text())
    packages = [p for p in manifest["packages"] if p["name"] in libraries]
    if missing := set(libraries) - {p["name"] for p in packages}:
        raise ValueError(f"{root}/lake-manifest.json does not list {sorted(missing)}")
    # Only Mathlib is required directly; the rest are its dependencies.
    return [{**p, "inherited": p["name"] != "mathlib"} for p in packages]


def check_checkouts(packages, libraries):
    """Refuse libraries that are not git checkouts of their manifest URL at its revision: Lake
    would delete such a package to clone it again, through the link into the shared workspace."""
    for package in packages:
        path = libraries[package["name"]]
        found = [
            subprocess.run(
                ["git", "-c", "safe.directory=*", "-C", str(path), *args],
                capture_output=True,
                text=True,
            ).stdout.strip()
            for args in (("rev-parse", "HEAD"), ("remote", "get-url", "origin"))
        ]
        if found != [package["rev"], package["url"]]:
            raise ValueError(
                f"{path} is not a git checkout of {package['url']} at {package['rev']}"
            )


def project(directory, challenge, solution, toolchain, libraries):
    """Write a Lake project for one check: Challenge.lean, Solution.lean and the libraries."""
    directory = Path(directory)
    (directory / ".lake/packages").mkdir(parents=True)
    (directory / "Challenge.lean").write_text(challenge)
    (directory / "Solution.lean").write_text(solution)
    (directory / "lean-toolchain").write_text(toolchain)
    (directory / "lakefile.toml").write_text(
        'name = "verification"\nversion = "0.1.0"\n\n'
        '[[require]]\nname = "mathlib"\nscope = "leanprover-community"\n\n'
        '[[lean_lib]]\nname = "Challenge"\n\n[[lean_lib]]\nname = "Solution"\n'
    )
    packages = workspace_manifest(libraries)
    check_checkouts(packages, libraries)
    manifest = {
        "version": "1.2.0",
        "packagesDir": ".lake/packages",
        "packages": packages,
        "name": "verification",
        "lakeDir": ".lake",
        "fixedToolchain": False,
    }
    (directory / "lake-manifest.json").write_text(json.dumps(manifest, indent=1) + "\n")
    for name, path in libraries.items():
        (directory / ".lake/packages" / name).symlink_to(Path(path).resolve())
    # Lake reads the libraries' git remotes, and they may belong to another account. HOME is this
    # directory, and the only variable besides PATH that Comparator's sandbox passes to Lake.
    trusted = sorted({str(Path(path).resolve()) for path in libraries.values()})
    (directory / ".gitconfig").write_text(
        "[safe]\n" + "".join(f'\tdirectory = "{path}"\n' for path in trusted)
    )


def check(binaries, runtime, challenge, solution, declaration, toolchain, *, timeout, keep=None):
    """JSON-able report on whether Comparator accepts `solution` for `declaration` (`ok`).

    `binaries` is the directory of scripts/setup_comparator.sh; `runtime` the task's runtime JSON
    (lean_root and libraries). The project is built in `keep` (left for inspection) or in a
    temporary directory.
    """
    binaries = Path(binaries).resolve()
    for name in BINARIES:
        if not os.access(binaries / name, os.X_OK):
            raise ValueError(f"{binaries / name} is missing; run scripts/setup_comparator.sh")
    lean_bin = Path(runtime["lean_root"]).resolve() / "bin"
    git = shutil.which("git")
    if not git:
        raise ValueError("git is not on PATH (Lake needs it)")
    with tempfile.TemporaryDirectory(prefix="comparator-") as scratch:
        directory = Path(keep) if keep else Path(scratch)
        project(directory, challenge, solution, toolchain, runtime["libraries"])
        config = {
            "challenge_module": "Challenge",
            "solution_module": "Solution",
            "theorem_names": [declaration],
            "permitted_axioms": PERMITTED_AXIOMS,
        }
        (directory / "config.json").write_text(json.dumps(config) + "\n")
        env = {
            "PATH": os.pathsep.join([str(lean_bin), str(Path(git).parent), "/usr/bin", "/bin"]),
            "HOME": str(directory),
            "COMPARATOR_LANDRUN": str(binaries / "landrun"),
            "COMPARATOR_LEAN4EXPORT": str(binaries / "lean4export"),
        }
        command = [str(lean_bin / "lake"), "env", str(binaries / "comparator"), "config.json"]
        start = time.monotonic()
        with subprocess.Popen(
            command,
            cwd=directory,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            start_new_session=True,
        ) as process:
            try:
                output, _ = process.communicate(timeout=timeout)
                returncode = process.returncode
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                output, _ = process.communicate()
                returncode = "timeout"
    ok = returncode == 0 and "Your solution is okay!" in output
    return {
        "ok": ok,
        "reason": reason(returncode, output),
        "returncode": returncode,
        "seconds": round(time.monotonic() - start, 1),
        "output": output[-8000:],
    }


def reason(returncode, output):
    """One line saying why Comparator accepted or rejected."""
    if returncode == "timeout":
        return "timed out"
    if returncode == 0:
        return "accepted"
    lines = [line for line in output.splitlines() if line.strip()]
    errors = [line for line in lines if line.startswith(("uncaught exception", "error"))]
    return (errors or lines or [f"exited {returncode}"])[-1][:500]
