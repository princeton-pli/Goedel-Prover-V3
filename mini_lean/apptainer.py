"""mini-SWE-agent environment that executes every action inside Apptainer.

The container has no network, host name `node`, and a clean environment. With a runtime from
mini_lean/sandbox.py `local_runtime` (one with "identity"), the account is `user`, its groups
`group`, and every mount comes from node-local disk.
"""

import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
from pathlib import Path

from mini_lean import sandbox


class ApptainerEnvironment:
    def __init__(self, task_dir, image, *, timeout=30, runtime=None, memory_mb=None):
        self.task_dir = Path(task_dir).resolve()
        self.image = Path(image).resolve()
        self.timeout = timeout
        self.memory_mb = memory_mb
        # Called on a submission: None accepts it, else its text is the command's output.
        self.submit_check = None
        self.runtime = runtime or {}
        self.library_paths = {}
        for name, path in self.runtime.get("libraries", {}).items():
            if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
                raise ValueError(f"Invalid library name: {name}")
            self.library_paths[name] = Path(path).resolve(strict=True)
        self.lean_root = (
            Path(self.runtime["lean_root"]).resolve(strict=True)
            if self.runtime.get("lean_root")
            else None
        )
        self.identity = (
            Path(self.runtime["identity"]).resolve(strict=True)
            if self.runtime.get("identity")
            else None
        )
        for path in [*self.library_paths.values(), *([self.lean_root] if self.lean_root else [])]:
            if any(char in str(path) for char in (":", ",", "\n")) or not path.is_dir():
                raise ValueError(f"Invalid runtime directory: {path}")
        self.apptainer = shutil.which("apptainer")
        if not self.apptainer:
            raise ValueError("apptainer is not on PATH")
        if not self.image.is_file():
            raise ValueError(f"Image missing: {self.image}; run bash scripts/build_image.sh")

    def command(self):
        runtime_args = []
        if self.identity:
            for name in ("passwd", "group"):
                runtime_args.extend(["--bind", f"{self.identity / name}:/etc/{name}:ro"])
        if self.lean_root:
            runtime_args.extend(["--bind", f"{self.lean_root}:/opt/lean:ro"])
        for name, path in self.library_paths.items():
            runtime_args.extend(["--bind", f"{path}:/deps/{name}:ro"])
        # The shell starts from this environment alone: Apptainer's own variables name the image
        # path, and the host's name its home.
        shell_env = [
            "PATH=/opt/lean/bin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "HOME=/work",
            f"USER={sandbox.USER}",
            f"LOGNAME={sandbox.USER}",
            "LANG=C.UTF-8",
            "LEAN_NUM_THREADS=1",
        ]
        if self.library_paths:
            lean_path = ":".join(
                f"/deps/{name}/.lake/build/lib/lean" for name in self.library_paths
            )
            shell_env.append(f"LEAN_PATH={lean_path}")
        return [
            self.apptainer,
            "--silent",
            "exec",
            "--containall",
            # The shell itself is PID 1: /proc/1 then shows its clean environment, not the
            # launch configuration Apptainer's init process carries (image and home paths).
            "--no-init",
            "--cleanenv",
            "--no-mount",
            "bind-paths,hostfs,home,cwd,sys",
            "--hostname",
            sandbox.HOSTNAME,
            "--net",
            "--network",
            "none",
            "--bind",
            f"{self.task_dir}:/work:rw",
            *runtime_args,
            "--pwd",
            "/work",
            str(self.image),
            "/usr/bin/env",
            "-i",
            *shell_env,
            "bash",
            "--noprofile",
            "--norc",
            "-s",
        ]

    def run(self, command, *, timeout=None):
        # Deliberately exclude inherited keys, LEAN_PATH and Apptainer bind variables.
        env = {"PATH": "/usr/bin:/bin", "HOME": str(Path.home())}
        result = {"output": "", "returncode": -1, "exception_info": ""}
        # The command goes to bash on stdin: as one argument it fails over 128 KiB (E2BIG),
        # e.g. a heredoc rewriting a large Main.lean. Bash parses the whole group before
        # running it, and the group's own stdin is /dev/null, as with `bash -c`.
        script = f"{{\n{command}\n}} </dev/null\n"
        if self.memory_mb:
            # Per process: heap, thread stacks and private writable mappings, which include the
            # .olean files Lean maps (~7 GB for Mathlib). A runaway command then fails alone
            # instead of using up the machine's memory.
            script = f"ulimit -d {self.memory_mb * 1024}\n{script}"
        # Spool on the host rather than keeping arbitrary tool output in RAM.
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as stdin:
            stdin.write(script.encode())
            stdin.seek(0)
            process = subprocess.Popen(
                self.command(),
                cwd=self.task_dir,
                env=env,
                stdin=stdin,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            try:
                result["returncode"] = process.wait(timeout=timeout or self.timeout)
            except subprocess.TimeoutExpired:
                result["returncode"] = 124
                result["exception_info"] = "Command timed out"
            finally:
                # Also stop background children after a successful shell exit.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
            output.seek(0)
            data = output.read(32_769)
            result["output"] = data[:32_768].decode("utf-8", errors="replace")
            if len(data) > 32_768:
                result["output"] += "\n[output truncated at 32768 bytes]"
        return result

    def execute(self, action, cwd="", *, timeout=None):
        command = action.get("command", "")
        if cwd:
            command = f"cd {shlex.quote(cwd)} && {command}"
        result = self.run(command, timeout=timeout)
        # Preserve upstream's completion protocol without calling its host executor.
        from minisweagent.environments.local import LocalEnvironment
        from minisweagent.exceptions import Submitted

        try:
            LocalEnvironment._check_finished(self, result)
        except Submitted:
            rejected = self.submit_check() if self.submit_check else None
            if rejected is None:
                raise
            return {"output": rejected, "returncode": 1, "exception_info": ""}
        return result

    def get_template_vars(self, **kwargs):
        uname = os.uname()
        return {
            "system": uname.sysname,
            "release": uname.release,
            "version": uname.version,
            "machine": uname.machine,
            "cwd": "/work",
            **kwargs,
        }

    def serialize(self):
        return {
            "info": {
                "config": {
                    "environment": {
                        "image": str(self.image),
                        "cwd": "/work",
                        "timeout": self.timeout,
                        "runtime": self.runtime,
                        "memory_mb": self.memory_mb,
                    },
                    "environment_type": "mini_lean.apptainer.ApptainerEnvironment",
                }
            }
        }
