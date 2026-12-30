"""Read the conversation an agent process has open from its files and descriptors."""

from __future__ import annotations

import glob
import os
import re
from collections.abc import Iterator
from datetime import datetime, timezone
from typing import Any, cast

from omarchy_last_session import files, hypr, proc

CODEX_THREAD = re.compile(rf"({hypr.CODEX_UUID})\.lock")
# Codex builds without writer locks keep the conversation's rollout file open instead.
CODEX_ROLLOUT = re.compile(rf"/sessions/\d{{4}}/\d\d/\d\d/rollout-[^/]*-({hypr.CODEX_UUID})\.jsonl")


UUID = re.compile(hypr.CODEX_UUID)
AGY_PRESENCE = re.compile(rf"/antigravity-cli/presence/({hypr.CODEX_UUID})\.lock")
GROK_EVENTS = re.compile(rf"/sessions/[^/]+/({hypr.CODEX_UUID})/events\.jsonl")
COPILOT_HOLD = re.compile(rf"/session-state/({hypr.CODEX_UUID})/inuse\.(\d+)\.hold")
PI_SESSION = re.compile(rf"(\d{{4}}-\d\d-\d\dT\d\d-\d\d-\d\d-\d{{3}}Z)_({hypr.CODEX_UUID})\.jsonl")


def get_only(sessions: set[str]) -> str | None:
    """The session, unless there are several to choose from."""
    return next(iter(sessions)) if len(sessions) == 1 else None


def fd_targets(pid: int) -> list[str]:
    directory = f"{proc.PROC_ROOT}/{pid}/fd"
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


def agent_home(pid: int, variable: str, default: str) -> str:
    return proc.read_environ(pid).get(variable) or os.path.expanduser(default)


def claude_session(pid: int) -> str | None:
    """Claude Code records each interactive process's session under sessions/<pid>.json."""
    if proc.read_comm(pid) != "claude":
        return None
    home = agent_home(pid, "CLAUDE_CONFIG_DIR", "~/.claude")
    try:
        with files.open_regular_file(os.path.join(home, "sessions", f"{pid}.json")) as f:
            record: Any = files.parse_json(f.read())
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    fields = cast("dict[str, Any]", record)
    session = fields.get("sessionId") if fields.get("pid") == pid else None
    if not isinstance(session, str) or not UUID.fullmatch(session):
        return None
    # It has an ID before the first message, and resuming one with no transcript fails.
    transcript = os.path.join(glob.escape(home), "projects", "*", f"{session}.jsonl")
    return session if glob.glob(transcript) else None


def agy_session(pid: int) -> str | None:
    """Antigravity keeps a presence lock open for the conversation on screen."""
    return get_only({m[1] for m in map(AGY_PRESENCE.search, fd_targets(pid)) if m})


def grok_session(pid: int) -> str | None:
    """Grok keeps the event log of the open session open under its home."""
    home = agent_home(pid, "GROK_HOME", "~/.grok").rstrip("/") + "/"
    matches = map(GROK_EVENTS.search, fd_targets(pid))
    return get_only({m[1] for m in matches if m and m.string.startswith(home)})


def copilot_session(pid: int) -> str | None:
    """Copilot holds session-state/<id>/inuse.<pid>.hold while the session is open."""
    matches = map(COPILOT_HOLD.search, fd_targets(pid))
    return get_only({m[1] for m in matches if m and int(m[2]) == pid})


def pi_session(pid: int) -> str | None:
    """The session pi's extension recorded for this process, else the session file it created.
    pi writes <start>_<id>.jsonl under the directory's session folder once a message is sent."""
    if proc.read_comm(pid) != "pi":
        return None
    environ = proc.read_environ(pid)
    root = environ.get("PI_CODING_AGENT_SESSION_DIR") or os.path.join(
        environ.get("PI_CODING_AGENT_DIR") or os.path.expanduser("~/.pi/agent"), "sessions"
    )
    recorded = read_pi_record(pid)
    if recorded is not None:
        # A session with nothing sent yet has no file, and reopens fresh.
        found = glob.glob(os.path.join(glob.escape(root), "*", f"*_{recorded}.jsonl"))
        return recorded if found else None
    cwd = proc.read_cwd(pid)
    started = process_start(pid)
    if not cwd or started is None or other_pi_in(cwd, pid):
        return None
    folder = os.path.join(root, "--" + cwd.strip("/").replace("/", "-") + "--")
    touched: list[tuple[float, float, str]] = []
    try:
        names = os.listdir(folder)
    except OSError:
        return None
    for name in names:
        match = PI_SESSION.fullmatch(name)
        if not match:
            continue
        try:
            modified = os.stat(os.path.join(folder, name)).st_mtime
            created = datetime.strptime(match[1], "%Y-%m-%dT%H-%M-%S-%fZ").replace(tzinfo=timezone.utc)
        except (OSError, ValueError):
            continue
        if modified >= started:
            touched.append((modified, created.timestamp(), match[2]))
    if not touched:
        return None
    # A session created by this process is its own; another pi in the same
    # directory could have written any of the others.
    own = [entry for entry in touched if entry[1] >= started - 2]
    if len(own) == 1:
        return own[0][2]
    return max(touched)[2]


def read_pi_record(pid: int) -> str | None:
    """The ID the pi extension wrote for this process, when it is one."""
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime:
        return None
    path = os.path.join(runtime, "omarchy-last-session", "pi", str(pid))
    try:
        # A record older than the process belongs to an earlier process with this pid.
        started = process_start(pid)
        if started is None or os.stat(path).st_mtime < started - 1:
            return None
        with files.open_regular_file(path) as f:
            session = f.read().strip()
    except (OSError, ValueError):
        return None
    return session if UUID.fullmatch(session) else None


def other_pi_in(cwd: str, pid: int) -> bool:
    return any(other != pid and proc.read_cwd(other) == cwd for other in iter_processes("pi"))


def iter_processes(comm: str) -> Iterator[int]:
    for path in glob.glob(f"{proc.PROC_ROOT}/[0-9]*"):
        pid = int(os.path.basename(path))
        if proc.read_comm(pid) == comm:
            yield pid


def process_start(pid: int) -> float | None:
    """When pid started, in seconds since the epoch."""
    try:
        with open(f"{proc.PROC_ROOT}/{pid}/stat") as f:
            ticks = int(f.read().rsplit(")", 1)[1].split()[19])
        with open(f"{proc.PROC_ROOT}/stat") as f:
            boot = next(int(line.split()[1]) for line in f if line.startswith("btime "))
    except (OSError, ValueError, IndexError, StopIteration):
        return None
    return boot + ticks / os.sysconf("SC_CLK_TCK")


def codex_thread_from_title(terminal_pid: int | None, title: str) -> str | None:
    """Read the Codex terminal title's final thread-id item, even for a shared daemon."""
    if terminal_pid is None:
        return None
    prefix = hypr.get_codex_title_id(title)
    if not prefix:
        return None
    pid = proc.find_descendant(terminal_pid, {"codex"})
    if pid is None:
        return None
    home = proc.read_environ(pid).get("CODEX_HOME") or os.path.expanduser("~/.codex")
    # A terminal title is user-visible text, not sufficient proof on its own.
    # Resolve it against the rollout filenames in this window's account only.
    pattern = os.path.join(glob.escape(home), "sessions", "*", "*", "*", f"rollout-*-{prefix}*.jsonl")
    ids = {
        path[-42:-6] for path in glob.iglob(pattern) if UUID.fullmatch(path[-42:-6]) and is_users_thread(path)
    }
    return next(iter(ids)) if len(ids) == 1 else None


def codex_session(pid: int) -> str | None:
    """The one conversation a Codex process has open: from its writer locks, else from its
    rollout files. Left out are sub-agent threads it runs alongside, and a thread with no
    rollout: Codex locks one before the first message, and resuming it fails."""
    if proc.read_comm(pid) != "codex" or (is_codex_server(pid) and count_codex_clients() > 1):
        return None
    home = agent_home(pid, "CODEX_HOME", "~/.codex").rstrip("/") + "/"
    locks, rollouts = find_codex_threads(pid, home)
    saved = {thread: rollouts.get(thread) or find_codex_rollout(home, thread) for thread in locks or rollouts}
    return get_only({thread for thread, path in saved.items() if path and is_users_thread(path)})


def find_codex_threads(pid: int, home: str) -> tuple[set[str], dict[str, str]]:
    """The threads a Codex process has locked, and the rollout files it has open, by thread."""
    locks: set[str] = set()
    rollouts: dict[str, str] = {}
    for target in fd_targets(pid):
        if os.path.basename(os.path.dirname(target)) == "thread-writer-locks":
            lock = CODEX_THREAD.fullmatch(os.path.basename(target))
            if lock:
                locks.add(lock[1])
        rollout = CODEX_ROLLOUT.search(target)
        if rollout and target.startswith(home):
            rollouts[rollout[1]] = target
    return locks, rollouts


def is_codex_server(pid: int) -> bool:
    """Codex's background server, a child of the first window that needed one. It holds the
    conversations of every window that has none open itself, and nothing says whose is which."""
    return "app-server" in (proc.read_cmdline(pid) or [])[1:2]


def count_codex_clients() -> int:
    others = [pid for pid in iter_processes("codex") if not is_codex_server(pid)]
    return sum(not any(find_codex_threads(pid, "/")) for pid in others)


LIVE_FINDERS = {
    "agy": agy_session,
    "claude": claude_session,
    "codex": codex_session,
    "copilot": copilot_session,
    "grok": grok_session,
    "pi": pi_session,
}


def find_codex_rollout(home: str, thread: str) -> str | None:
    paths = glob.glob(os.path.join(glob.escape(home), "sessions", "*", "*", "*", f"rollout-*-{thread}.jsonl"))
    return paths[0] if len(paths) == 1 else None


def is_users_thread(rollout: str) -> bool:
    """False for a sub-agent's rollout, whose session_meta names a parent thread or a sub-agent
    source, and for one that cannot be opened, such as a deleted one: it cannot be resumed."""
    try:
        with files.open_regular_file(rollout) as f:
            first: Any = files.parse_json(f.readline())
    except OSError:
        return False
    except ValueError:
        return True
    if not isinstance(first, dict):
        return True
    payload: Any = cast("dict[str, Any]", first).get("payload")
    if not isinstance(payload, dict):
        return True
    meta = cast("dict[str, Any]", payload)
    source: Any = meta.get("source")
    return not meta.get("parent_thread_id") and not (isinstance(source, dict) and "subagent" in source)
