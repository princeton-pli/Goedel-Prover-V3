"""Keep the host's identity and paths out of the agent's container.

Inside the container the agent is user `user` in group `group` on host `node` with no network,
and every mount comes from local disk, so `id`, `ls -l`, `env`, `hostname` and
/proc/self/mountinfo show nothing about the account, the machine or the repository:

- **Runtime archive.** `pack` writes the toolchain and libraries of a runtime.json as one tar,
  without `.git` (its reflog names the committer), Lake build logs and traces, and any other file
  that mentions a host path or the account. Each machine unpacks it once into
  `<tmp>/lean-rt-<key>/`, which the container mounts instead of the shared filesystem.
- **Identity.** A passwd and group file that name the account `user` and its groups `group`, mounted
  over the image's own.
- **Local work directory.** An attempt's /work lives in `<tmp>/lean-work-*/work` and is copied
  back to the run directory when the attempt ends (`prune` copies back what a killed attempt
  left behind).

  .venv/bin/python -m mini_lean.sandbox pack .cache/runs/runtime.json --out .cache/runtime-pack
"""

import argparse
import atexit
import fcntl
import grp
import hashlib
import io
import json
import os
import pwd
import re
import shutil
import socket
import subprocess
import tarfile
import tempfile
from pathlib import Path

USER = "user"
GROUP = "group"
HOSTNAME = "node"
PACK_DIR = Path(__file__).resolve().parents[1] / ".cache/runtime-pack"
# Lake's build products that record host paths and are never read by `lean`.
SKIP_DIRS = {".git"}
SKIP_SUFFIXES = (".trace", ".log.json", ".setup.json")


def local_root():
    return Path(tempfile.gettempdir())


def host_markers(anchors=()):
    """Strings that identify the account, the machine or where the code and data live: every
    component of each anchor directory."""
    entry = pwd.getpwuid(os.getuid())
    markers = {entry.pw_name, entry.pw_dir}
    markers.update(part.strip() for part in entry.pw_gecos.split(",") if len(part.strip()) > 3)
    for gid in os.getgroups():
        try:
            name = grp.getgrgid(gid).gr_name
        except KeyError:
            continue
        if len(name) > 3:  # short group names are ordinary words in Lean sources
            markers.add(name)
    for host in {socket.gethostname(), socket.getfqdn()}:
        markers.update(part for part in re.split(r"[.-]", host) if len(part) > 3)
    for anchor in anchors:
        # "home" names no one, and every container has a /home and a HOME variable.
        parts = Path(anchor).resolve().parts[1:]
        markers.update(part for part in parts if len(part) > 3 and part != "home")
    return sorted(m for m in markers if m)


def leaks(text, markers):
    """The markers that occur in `text`, matched whole-word and case-insensitively."""
    found = []
    for marker in markers:
        if re.search(rf"(?<![A-Za-z0-9]){re.escape(marker)}(?![A-Za-z0-9])", text, re.I):
            found.append(marker)
    return found


def account_strings(paths=()):
    """Exact strings that must not occur in a packed file: the account's name, real name and
    home, the git identity, and the directory the runtime is packed from."""
    entry = pwd.getpwuid(os.getuid())
    strings = {entry.pw_name, entry.pw_dir}
    strings.update(part.strip() for part in entry.pw_gecos.split(",") if len(part.strip()) > 3)
    for key in ("user.name", "user.email"):
        value = subprocess.run(["git", "config", key], capture_output=True, text=True).stdout
        if value.strip():
            strings.add(value.strip())
    if paths:
        strings.add(os.path.commonpath([str(Path(p).resolve()) for p in paths]))
    return sorted(strings)


def _anonymous(info):
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    return info


def runtime_key(runtime):
    spec = {"lean_root": runtime.get("lean_root"), "libraries": runtime.get("libraries", {})}
    return hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()[:16]


def pack(runtime_path, out):
    """Write `out/runtime-<key>.tar` and `out/runtime.json` (the runtime plus "archive")."""
    runtime = json.loads(Path(runtime_path).read_text())
    sources = {"opt/lean": runtime["lean_root"]}
    sources.update({f"deps/{n}": p for n, p in runtime.get("libraries", {}).items()})
    markers = [m.encode() for m in account_strings(sources.values())]
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    archive = out / f"runtime-{runtime_key(runtime)}.tar"
    skipped, files = [], 0
    with tarfile.open(archive.with_suffix(".tar.part"), "w") as tar:
        for prefix, source in sources.items():
            source = Path(source).resolve()
            for directory, dirnames, filenames in os.walk(source):
                dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
                relative = Path(directory).relative_to(source)
                tar.add(
                    directory, arcname=str(prefix / relative), recursive=False, filter=_anonymous
                )
                for name in sorted(filenames):
                    path = Path(directory) / name
                    arcname = str(prefix / relative / name)
                    if path.is_symlink():
                        target = os.readlink(path)
                        if target.startswith("/"):
                            skipped.append((arcname, "absolute symlink"))
                        else:
                            tar.add(path, arcname=arcname, filter=_anonymous)
                        continue
                    if name.endswith(SKIP_SUFFIXES):
                        skipped.append((arcname, "build log"))
                        continue
                    data = path.read_bytes()
                    if any(m in data for m in markers):
                        skipped.append((arcname, "host path"))
                        continue
                    tar.addfile(_anonymous(tar.gettarinfo(str(path), arcname)), io.BytesIO(data))
                    files += 1
    archive.with_suffix(".tar.part").rename(archive)
    runtime["archive"] = str(archive.resolve())
    (out / "runtime.json").write_text(json.dumps(runtime, indent=2) + "\n")
    report = {"archive": str(archive), "files": files, "skipped": len(skipped)}
    (out / f"{archive.stem}.skipped.json").write_text(json.dumps(skipped, indent=1) + "\n")
    print(json.dumps(report))
    return report


def packed_runtime(runtime_path, pack_dir=PACK_DIR):
    """The packed runtime.json to run `runtime_path` with: itself if it names an archive, else
    the pack in `pack_dir` of the same toolchain and libraries. Exits when there is none."""
    runtime = json.loads(Path(runtime_path).read_text())
    if runtime.get("archive"):
        return Path(runtime_path)
    packed = Path(pack_dir) / "runtime.json"
    if packed.is_file():
        candidate = json.loads(packed.read_text())
        if {k: v for k, v in candidate.items() if k != "archive"} == runtime:
            return packed
    raise SystemExit(
        f"no packed runtime for {runtime_path} in {pack_dir}: run\n"
        f"  .venv/bin/python -m mini_lean.sandbox pack {runtime_path} --out {pack_dir}"
    )


_held = {}  # archive -> (open lock file, kept shared while this process runs, local runtime)


def identity(directory):
    """Write passwd and group files that call the account `user` and every group it is in `group`."""
    directory.mkdir(parents=True, exist_ok=True)
    uid, gid = os.getuid(), os.getgid()
    others = [g for g in os.getgroups() if g != gid]
    passwd = (
        "root:x:0:0:root:/root:/bin/bash\n"
        f"{USER}:x:{uid}:{gid}:{USER}:/work:/bin/bash\n"
        "nobody:x:65534:65534:nobody:/:/usr/sbin/nologin\n"
    )
    group = f"root:x:0:\n{GROUP}:x:{gid}:\n"
    group += "".join(f"{GROUP}:x:{g}:{USER}\n" for g in others)
    group += "nogroup:x:65534:\n"
    (directory / "passwd").write_text(passwd)
    (directory / "group").write_text(group)
    return directory


def _complete(target, marker):
    try:
        return (target / ".complete").read_text() == marker
    except OSError:
        return False


def local_runtime(runtime, root=None):
    """Unpack `runtime["archive"]` once per node and return the runtime with local paths and
    the identity files. Holds a shared lock on the copy until this process exits."""
    if runtime["archive"] in _held:
        return dict(_held[runtime["archive"]][1])
    root = Path(root or local_root())
    key = Path(runtime["archive"]).stem.removeprefix("runtime-")
    target = root / f"lean-rt-{key}"
    lock = open(root / f"lean-rt-{key}.lock", "a+")
    fcntl.flock(lock, fcntl.LOCK_SH)  # running attempts hold it shared; `prune` waits for them
    # The marker names the identity, so a copy unpacked under other names counts as missing.
    marker = f"{USER}:{GROUP}@{HOSTNAME}"
    if not _complete(target, marker):
        # The first attempt on a node unpacks while the others wait. Release before asking for
        # the exclusive lock: two holders upgrading at once would wait for each other.
        fcntl.flock(lock, fcntl.LOCK_UN)
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            if not _complete(target, marker):
                shutil.rmtree(target, ignore_errors=True)
                partial = Path(tempfile.mkdtemp(prefix=f"lean-rt-{key}.", dir=root))
                subprocess.run(["tar", "-xf", runtime["archive"], "-C", str(partial)], check=True)
                identity(partial / "etc")
                (partial / ".complete").write_text(marker)
                os.chmod(partial, 0o700)
                partial.rename(target)
        finally:
            fcntl.flock(lock, fcntl.LOCK_SH)
    local = dict(runtime)
    local["lean_root"] = str(target / "opt/lean")
    local["libraries"] = {n: str(target / "deps" / n) for n in runtime.get("libraries", {})}
    local["identity"] = str(target / "etc")
    _held[runtime["archive"]] = (lock, local)
    return dict(local)


def copy_tree(source, destination):
    """Copy a directory as `cp -a` does, keeping links and special files as they are."""
    destination.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["cp", "-a", "--no-preserve=ownership", f"{source}/.", str(destination)], check=False
    )


class LocalWork:
    """An attempt's /work on node-local disk, copied back to `origin` by `close`."""

    def __init__(self, origin, root=None):
        self.origin = Path(origin)
        self.base = Path(tempfile.mkdtemp(prefix="lean-work-", dir=root or local_root()))
        os.chmod(self.base, 0o700)
        (self.base / "origin").write_text(str(self.origin.resolve()))
        (self.base / "pid").write_text(f"{socket.gethostname()} {os.getpid()}")
        self.path = self.base / "work"
        copy_tree(self.origin, self.path)
        self.closed = False
        atexit.register(self.close)

    def close(self):
        if self.closed:
            return
        self.closed = True
        restore(self.base)


def restore(base):
    """Copy `base/work` back to the run directory it came from, then remove `base`."""
    origin = Path((base / "origin").read_text())
    work = base / "work"
    if work.is_dir() and origin.parent.is_dir():
        subprocess.run(["chmod", "-R", "u+rwX", str(work)], check=False)
        shutil.rmtree(origin, ignore_errors=True)
        copy_tree(work, origin)
    shutil.rmtree(base, ignore_errors=True)


def prune(root=None):
    """Copy back and remove work directories whose process has exited, and remove runtime
    copies no running process holds. Run by a pool when it ends."""
    root = Path(root or local_root())
    host = socket.gethostname()
    mine = lambda path: path.lstat().st_uid == os.getuid()  # noqa: E731
    for base in root.glob("lean-work-*"):
        if not mine(base):
            continue
        try:
            owner_host, pid = (base / "pid").read_text().split()
            os.kill(int(pid), 0)
            alive = owner_host == host
        except ProcessLookupError:
            alive = False
        except (OSError, ValueError):
            continue  # not ours, or not readable
        if not alive:
            restore(base)
    for path in root.glob("lean-rt-*.lock"):
        if not mine(path):
            continue
        with open(path, "a+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            shutil.rmtree(root / path.stem, ignore_errors=True)
            path.unlink(missing_ok=True)


PROBE = (
    "id; whoami; groups; hostname; cat /etc/passwd /etc/group /etc/hosts; env; "
    "cat /proc/self/mountinfo /proc/self/cgroup; ls -la / /work /deps 2>&1; cat /proc/net/dev; "
    "df -h 2>&1; realpath . /opt/lean /deps/* 2>&1; "
    "cat /proc/[0-9]*/environ /proc/[0-9]*/cmdline 2>&1 | tr '\\0' '\\n'"
)


def check(environment, markers):
    """Run PROBE in the container; the markers its output shows (empty when nothing leaks)."""
    result = environment.run(PROBE)
    # Device names ("/dev/mapper/vg_data-lv_tmp") describe the node's disks, not the account.
    found = leaks(re.sub(r"/dev/mapper/\S+", "", result["output"]), markers)
    interfaces = re.findall(r"^\s*([A-Za-z0-9_.-]+):", result["output"].split("Inter-|")[-1], re.M)
    if any(name != "lo" for name in interfaces if not name.isdigit()):
        found.append("network interface")
    return found, result["output"]


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("pack", help="write the runtime archive and its runtime.json")
    p.add_argument("runtime", type=Path)
    p.add_argument("--out", type=Path, required=True)
    sub.add_parser("prune", help="clean this node's local work and runtime copies")
    args = ap.parse_args()
    if args.command == "pack":
        pack(args.runtime, args.out)
    else:
        prune()


if __name__ == "__main__":
    main()
