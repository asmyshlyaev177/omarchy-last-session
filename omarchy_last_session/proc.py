"""Readers for /proc. Each returns None, or nothing, for a process that is gone."""

from __future__ import annotations

import glob
import os
from collections import deque
from collections.abc import Collection

from omarchy_last_session import hypr

PROC_ROOT = "/proc"
# A process in another mount or user namespace sees other files under the same paths.
HOST_NAMESPACES = ("mnt", "user")
# Confinement /proc shows only as a flag, never its policy: a seccomp filter, and no_new_privs,
# which Landlock and an unprivileged filter require. Equal flags can hide different policies.
UNVERIFIABLE_CONFINEMENT = ("NoNewPrivs", "Seccomp")
# An LSM label names the policy itself, so the compositor's own, which the replay runs under, is safe.
LSM_LABELS = ("attr/current", "attr/apparmor/current", "attr/smack/current")


def read_cmdline(pid: int) -> list[str] | None:
    try:
        with open(f"{PROC_ROOT}/{pid}/cmdline", "rb") as f:
            return [part.decode("utf-8", "replace") for part in f.read().split(b"\0") if part]
    except OSError:
        return None


def read_cwd(pid: int) -> str | None:
    try:
        return os.readlink(f"{PROC_ROOT}/{pid}/cwd")
    except OSError:
        return None


def read_environ(pid: int) -> dict[str, str]:
    """Environment a process was started with; empty for one that is gone."""
    try:
        with open(f"{PROC_ROOT}/{pid}/environ", "rb") as f:
            raw = f.read()
    except OSError:
        return {}
    entries = (part.decode("utf-8", "replace").split("=", 1) for part in raw.split(b"\0") if part)
    return {entry[0]: entry[1] for entry in entries if len(entry) == 2}


def read_comm(pid: int) -> str | None:
    try:
        with open(f"{PROC_ROOT}/{pid}/comm") as f:
            return f.read().strip()
    except OSError:
        return None


def list_children(pid: int) -> list[int]:
    pids: list[int] = []
    for path in glob.glob(f"{PROC_ROOT}/{pid}/task/*/children"):
        try:
            with open(path) as f:
                pids += [int(child) for child in f.read().split()]
        except OSError:
            continue
    return pids


def is_alive(pid: int) -> bool:
    return os.path.exists(f"{PROC_ROOT}/{pid}")


def find_descendant(pid: int, names: Collection[str], max_depth: int = 5) -> int | None:
    """Breadth-first search under pid for a host process whose comm is in names."""
    queue = deque((child, 1) for child in list_children(pid))
    while queue:
        current, depth = queue.popleft()
        # A sandboxed process names itself, and what it starts is sandboxed too.
        if not is_host_process(current):
            continue
        if read_comm(current) in names:
            return current
        if depth < max_depth:
            queue.extend((child, depth + 1) for child in list_children(current))
    return None


def read_namespace_inode(pid: int, kind: str) -> int | None:
    """The kernel's id for the namespace of that kind pid is in; it reuses one once the namespace is gone."""
    try:
        return os.stat(f"{PROC_ROOT}/{pid}/ns/{kind}").st_ino
    except OSError:
        return None


def read_cgroup(pid: int) -> str | None:
    """The process's cgroup v2 path, from the "0::" line of /proc/PID/cgroup."""
    try:
        with open(f"{PROC_ROOT}/{pid}/cgroup") as f:
            paths = [line.strip()[len("0::") :] for line in f if line.startswith("0::")]
    except OSError:
        return None
    return paths[0] if paths else None


def read_status(pid: int) -> dict[str, str] | None:
    """/proc/PID/status, by field name."""
    try:
        with open(f"{PROC_ROOT}/{pid}/status") as f:
            return dict(line.rstrip("\n").split(":\t", 1) for line in f if ":\t" in line)
    except OSError:
        return None


def read_uids(pid: int) -> list[int] | None:
    """Real, effective, saved and filesystem uid, from /proc/PID/status."""
    uids = (read_status(pid) or {}).get("Uid")
    try:
        return [int(field) for field in uids.split()] if uids else None
    except ValueError:
        return None


def is_unconfined_by_flags(pid: int) -> bool:
    """No seccomp filter and no no_new_privs; False for a process that is gone."""
    status = read_status(pid)
    return status is not None and all(status.get(field) == "0" for field in UNVERIFIABLE_CONFINEMENT)


def read_lsm_labels(pid: int) -> tuple[str | None, ...]:
    return tuple(read_lsm_label(pid, name) for name in LSM_LABELS)


def read_lsm_label(pid: int, name: str) -> str | None:
    """None where no such LSM runs: the kernel refuses the read or has no such file."""
    try:
        with open(f"{PROC_ROOT}/{pid}/{name}", "rb") as f:
            return f.read().rstrip(b"\0\n").decode(errors="replace")
    except OSError:
        return None


def is_host_process(pid: int) -> bool:
    """Whether pid runs as this user in the compositor's namespaces, under no confinement the
    compositor lacks: the only processes whose command line the compositor may start again."""
    uids = read_uids(pid)
    compositor = hypr.read_compositor_pid()
    if compositor is None or uids is None or uids[:2] != [os.getuid()] * 2:
        return False
    if not is_unconfined_by_flags(pid) or read_lsm_labels(pid) != read_lsm_labels(compositor):
        return False
    return all(is_in_namespace_of(compositor, pid, kind) for kind in HOST_NAMESPACES)


def is_in_namespace_of(reference: int, pid: int, kind: str) -> bool:
    expected = read_namespace_inode(reference, kind)
    return expected is not None and read_namespace_inode(pid, kind) == expected
