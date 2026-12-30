"""Readers for /proc, and the SIGTERM that waits for what it ends. Each reader returns None,
or nothing, for a process that is gone."""

from __future__ import annotations

import ctypes
import glob
import os
import select
import signal
import time
from collections import deque
from collections.abc import Callable, Collection, Iterator

from omarchy_last_session import hypr

PROC_ROOT = "/proc"
# Has no directory in /proc, so every reader finds nothing for it.
NO_PROCESS = 0
# A process in another mount or user namespace sees other files under the same paths, and one in
# another network namespace can be kept to a VPN.
HOST_NAMESPACES = ("mnt", "net", "user")
# Confinement /proc shows only as a flag, never its policy: a seccomp filter, and no_new_privs,
# which Landlock and an unprivileged filter require. Equal flags can hide different policies.
UNVERIFIABLE_CONFINEMENT = ("NoNewPrivs", "Seccomp")
# What exec hands on unchanged, so the replay gets the compositor's: a process started with fewer
# groups or capabilities could reach less. exec recomputes CapPrm and CapEff from the program file.
CREDENTIALS = ("Uid", "Gid", "Groups", "CapInh", "CapBnd", "CapAmb")
# An LSM label names the policy itself, so the compositor's own, which the replay runs under, is safe.
LSM_LABELS = ("attr/current", "attr/apparmor/current", "attr/smack/current")
# Python has the pidfd calls only when built against Linux 5.3 headers, and uv's 3.9 was not.
# Their numbers are the same on every architecture, as for every call Linux added since 5.1.
SYS_PIDFD_SEND_SIGNAL, SYS_PIDFD_OPEN = 424, 434


def read_cmdline(pid: int) -> list[str] | None:
    try:
        with open(f"{PROC_ROOT}/{pid}/cmdline", "rb") as f:
            return [part.decode("utf-8", "replace") for part in f.read().split(b"\0") if part]
    except OSError:
        return None


def read_arguments(pid: int) -> list[str] | None:
    """argv with its empty arguments, which read_cmdline leaves out. None when the process wrote a
    title over it, as Node does, padded with what reads as empty arguments."""
    try:
        with open(f"{PROC_ROOT}/{pid}/cmdline", "rb") as f:
            argv = [os.fsdecode(part) for part in f.read().split(b"\0")[:-1]]
    except OSError:
        return None
    return argv if len(argv) == 1 or any(argv[1:]) else None


def read_cwd(pid: int) -> str | None:
    try:
        return os.readlink(f"{PROC_ROOT}/{pid}/cwd")
    except OSError:
        return None


def list_open_files(pid: int) -> list[str]:
    directory = f"{PROC_ROOT}/{pid}/fd"
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    targets: list[str] = []
    for name in names:
        try:
            targets.append(os.readlink(f"{directory}/{name}"))
        except OSError:
            continue
    return targets


def read_environ(pid: int) -> dict[str, str]:
    """Environment a process was started with; empty for one that is gone. Of a name that is there
    twice the first counts, as for getenv."""
    try:
        with open(f"{PROC_ROOT}/{pid}/environ", "rb") as f:
            raw = f.read()
    except OSError:
        return {}
    entries = (os.fsdecode(part).split("=", 1) for part in raw.split(b"\0") if part)
    return {entry[0]: entry[1] for entry in reversed(list(entries)) if len(entry) == 2}


def read_comm(pid: int) -> str | None:
    try:
        # Any bytes, and the kernel cuts a name at 15 of them, even inside a character.
        with open(f"{PROC_ROOT}/{pid}/comm", encoding="utf-8", errors="replace") as f:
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


def read_stat(pid: int) -> list[str]:
    """/proc/PID/stat from the state on, since the name before it can hold any character."""
    try:
        with open(f"{PROC_ROOT}/{pid}/stat", encoding="utf-8", errors="replace") as f:
            return f.read().rpartition(")")[2].split()
    except OSError:
        return []


def list_terminal_sessions(pid: int) -> list[int]:
    """What each window, tab and split of a terminal started with, the oldest first. Each leads a
    session on a tty of its own, which a helper process of the terminal does not."""
    found: list[tuple[int, int]] = []
    for child in list_children(pid):
        stat = read_stat(child)
        if len(stat) > 19 and stat[3] == str(child) and stat[4] != "0":
            found.append((int(stat[19]), child))
    return [child for _, child in sorted(found)]


def terminate(find_targets: Callable[[], set[int]], timeout: float) -> set[int]:
    """SIGTERM the processes find_targets names and wait for them to exit; the pids still alive at
    the timeout. Each is pinned with a pidfd, then found again, and signalled through the pidfd, so
    a process that took a pid over after it was found is never signalled."""
    pins = open_pidfds(find_targets())
    try:
        targets = find_targets()
        signalled = {pid: fd for pid, fd in pins.items() if pid in targets and send_sigterm(fd)}
        return wait_for_exit(signalled, timeout)
    finally:
        for fd in pins.values():
            os.close(fd)


def open_pidfds(pids: set[int]) -> dict[int, int]:
    """A pidfd names the one process it was opened for, even once another process has its pid."""
    pins: dict[int, int] = {}
    for pid in pids:
        try:
            pins[pid] = pidfd_open(pid)
        except OSError:
            # Gone, or a kernel before 5.3: a process that cannot be pinned is never signalled.
            continue
    return pins


def send_sigterm(pidfd: int) -> bool:
    try:
        pidfd_send_signal(pidfd, signal.SIGTERM)
        return True
    except OSError:
        return False


def pidfd_open(pid: int) -> int:
    if hasattr(os, "pidfd_open"):
        return os.pidfd_open(pid)
    return call_kernel(SYS_PIDFD_OPEN, pid, 0)


def pidfd_send_signal(pidfd: int, signum: int) -> None:
    if hasattr(signal, "pidfd_send_signal"):
        signal.pidfd_send_signal(pidfd, signum)
        return
    call_kernel(SYS_PIDFD_SEND_SIGNAL, pidfd, signum, 0, 0)


def call_kernel(number: int, *args: int) -> int:
    """syscall(2) reads each argument as a long, and a plain int would leave half of one unset."""
    result: int = ctypes.CDLL(None, use_errno=True).syscall(*(ctypes.c_long(a) for a in (number, *args)))
    if result == -1:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
    return result


def wait_for_exit(pins: dict[int, int], timeout: float) -> set[int]:
    """A pidfd turns readable once its process exits, a zombie not yet reaped included."""
    poller = select.poll()
    running: dict[int, int] = {}
    for pid, fd in pins.items():
        poller.register(fd, select.POLLIN)
        running[fd] = pid
    deadline = time.monotonic() + timeout
    while running and time.monotonic() < deadline:
        # A negative timeout would make poll wait for ever.
        for fd, _ in poller.poll(max(0.0, deadline - time.monotonic()) * 1000):
            poller.unregister(fd)
            del running[fd]
    return set(running.values())


def iter_descendants(pid: int, max_depth: int = 5) -> Iterator[int]:
    """Host processes under pid, nearest first."""
    queue = deque((child, 1) for child in list_children(pid))
    while queue:
        current, depth = queue.popleft()
        # A sandboxed process names itself, and what it starts is sandboxed too.
        if not is_host_process(current):
            continue
        yield current
        if depth < max_depth:
            queue.extend((child, depth + 1) for child in list_children(current))


def find_descendant(pid: int, names: Collection[str], max_depth: int = 5) -> int | None:
    """The nearest host process at or under pid whose comm is in names."""
    if read_comm(pid) in names and is_host_process(pid):
        return pid
    return next((child for child in iter_descendants(pid, max_depth) if read_comm(child) in names), None)


def read_namespace_inode(pid: int, kind: str) -> int | None:
    """The kernel's id for the namespace of that kind pid is in; it reuses one once the namespace is gone."""
    try:
        return os.stat(f"{PROC_ROOT}/{pid}/ns/{kind}").st_ino
    except OSError:
        return None


def read_cgroup(pid: int) -> str | None:
    """The process's cgroup v2 path, from the "0::" line of /proc/PID/cgroup."""
    try:
        with open(f"{PROC_ROOT}/{pid}/cgroup", encoding="utf-8", errors="replace") as f:
            paths = [line.strip()[len("0::") :] for line in f if line.startswith("0::")]
    except OSError:
        return None
    return paths[0] if paths else None


def read_status(pid: int) -> dict[str, str] | None:
    """/proc/PID/status, by field name."""
    try:
        with open(f"{PROC_ROOT}/{pid}/status", encoding="utf-8", errors="replace") as f:
            return dict(line.rstrip("\n").split(":\t", 1) for line in f if ":\t" in line)
    except OSError:
        return None


def is_unconfined_by_flags(status: dict[str, str]) -> bool:
    """No seccomp filter and no no_new_privs."""
    return all(status.get(field) == "0" for field in UNVERIFIABLE_CONFINEMENT)


def read_program(pid: int) -> str | None:
    """The program file pid runs, which the kernel names, also once an update has replaced it."""
    try:
        return os.readlink(f"{PROC_ROOT}/{pid}/exe").removesuffix(" (deleted)")
    except OSError:
        return None


def is_bundled_electron(pid: int) -> bool:
    """Whether pid runs an Electron of its app's own, which keeps the app as an .asar in resources
    beside it. One that many apps share has only the default app there, and does not say whose it is."""
    program = read_program(pid)
    if program is None:
        return False
    bundled = glob.glob(os.path.join(glob.escape(os.path.dirname(program)), "resources", "*.asar"))
    return any(os.path.basename(path) != "default_app.asar" for path in bundled)


def get_credentials(status: dict[str, str]) -> tuple[str | None, ...] | None:
    """None when status lacks one, which then matches nothing."""
    credentials = tuple(status.get(field) for field in CREDENTIALS)
    return None if None in credentials else credentials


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
    """Whether pid runs with the compositor's credentials and namespaces, under no confinement the
    compositor lacks: the only processes whose command line the compositor may start again."""
    status = read_status(pid)
    return status is not None and is_unconfined_by_flags(status) and is_like_compositor(pid, status)


def is_restarted_electron(pid: int) -> bool:
    """An Electron app that restarted itself, after an update or a changed setting: app.relaunch()
    starts the new process with no_new_privs, and it is a host process in every other way. The flag
    can hide a Landlock policy as well, so this does not vouch for the command line."""
    status = read_status(pid)
    if status is None or status.get("NoNewPrivs") != "1" or status.get("Seccomp") != "0":
        return False
    return is_like_compositor(pid, status) and is_bundled_electron(pid)


def require_compositor() -> None:
    """Without it to compare with, every process looks sandboxed, and no window would be saved."""
    compositor = hypr.read_compositor_pid()
    # One that has died and not been reaped still has a status, and no namespaces.
    if compositor is None or None in (read_namespace_inode(compositor, kind) for kind in HOST_NAMESPACES):
        raise OSError("Hyprland is gone, so its windows cannot be told from sandboxed ones")


def is_like_compositor(pid: int, status: dict[str, str]) -> bool:
    """The compositor's credentials, LSM labels and namespaces."""
    compositor = hypr.read_compositor_pid()
    if compositor is None:
        return False
    reference = read_status(compositor)
    if reference is None:
        return False
    credentials = get_credentials(status)
    if credentials is None or credentials != get_credentials(reference):
        return False
    return read_lsm_labels(pid) == read_lsm_labels(compositor) and all(
        is_in_namespace_of(compositor, pid, kind) for kind in HOST_NAMESPACES
    )


def is_in_namespace_of(reference: int, pid: int, kind: str) -> bool:
    expected = read_namespace_inode(reference, kind)
    return expected is not None and read_namespace_inode(pid, kind) == expected
