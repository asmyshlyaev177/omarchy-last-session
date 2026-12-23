"""Resume the conversation in an Omarchy agent terminal."""

from __future__ import annotations

import glob
import json
import os
import re
import shlex
from datetime import datetime, timezone
from typing import Any, cast

from omarchy_last_session import hypr, proc

TITLE_SCRIPT = 'printf "\\033]2;%s\\007" "$1"; shift; exec "$@"'
NATIVE_CODEX = "/usr/lib/openai-codex/bin/codex"
CODEX_THREAD = re.compile(rf"({hypr.CODEX_UUID})\.lock")
# Codex builds without writer locks keep the conversation's rollout file open instead.
CODEX_ROLLOUT = re.compile(rf"/sessions/\d{{4}}/\d\d/\d\d/rollout-[^/]*-({hypr.CODEX_UUID})\.jsonl")
# Harnesses with exact session selection in the Omarchy launcher, plus Grok
# and Copilot, which the launcher opens fresh but whose own CLIs resume by ID.
RESUMABLE = {"agy", "claude", "codex", "copilot", "grok", "kilo", "opencode", "pi"}
# Relaunched as their own command with the session appended, since the
# Omarchy launcher refuses --session for them.
DIRECT_RESUME = {"copilot", "grok"}
# Options that pick or seed a session, and how many values each takes; they
# are dropped before the live session is appended. "?" takes one if present.
DIRECT_SESSION_OPTIONS: dict[str, dict[str, int | str]] = {
    "copilot": {"--resume": "?", "-r": "?", "--continue": 0, "--interactive": 1, "-i": 1},
    "grok": {"--resume": "?", "-r": "?", "--continue": 0, "-c": 0, "--session-id": 1, "-s": 1, "--fork": "?"},
}
# Omarchy's provider name for a model served on this machine.
LOCAL_PROVIDER = "omarchy-local"
# What a pi window needs to reach a model the launcher configured.
PI_MODEL_OPTIONS = ("--extension", "--provider", "--model")
# How each harness's own command opens a session, for one started by hand in a terminal.
RESUME_ARGUMENTS = {
    "agy": ["--conversation", "{}"],
    "claude": ["--resume", "{}"],
    "codex": ["resume", "{}"],
    "copilot": ["--resume={}"],
    "grok": ["--resume", "{}"],
    "pi": ["--session", "{}"],
}
# What runs an agent that is a script, so the agent's own name comes second.
INTERPRETERS = {"bash", "bun", "node", "sh"}
# Options that answer one prompt and exit.
ONE_SHOT_OPTIONS = {"-p", "--print"}
UUID = re.compile(hypr.CODEX_UUID)
AGY_PRESENCE = re.compile(rf"/antigravity-cli/presence/({hypr.CODEX_UUID})\.lock")
GROK_EVENTS = re.compile(rf"/sessions/[^/]+/({hypr.CODEX_UUID})/events\.jsonl")
COPILOT_HOLD = re.compile(rf"/session-state/({hypr.CODEX_UUID})/inuse\.(\d+)\.hold")
PI_SESSION = re.compile(rf"(\d{{4}}-\d\d-\d\dT\d\d-\d\d-\d\d-\d{{3}}Z)_({hypr.CODEX_UUID})\.jsonl")
SESSION_FLAGS = {
    "agy": "--conversation",
    "claude": "--resume",
    "kilo": "--session",
    "opencode": "--session",
    "pi": "--session",
}


def resume_command(command: str, pid: int | None = None, title: str = "") -> str:
    """Replace the agent part of Omarchy's terminal wrapper, keeping its cwd and app ID."""
    try:
        argv = shlex.split(command)
        script = argv.index(TITLE_SCRIPT)
    except ValueError:
        return command
    if argv[script - 2 : script] != ["sh", "-c"] or argv[script + 1 : script + 2] != ["_"]:
        return command
    start = script + 3
    agent_start = start
    if argv[start : start + 1] == ["env"]:
        agent_start += 1
        while agent_start < len(argv):
            arg = argv[agent_start]
            if arg == "-u":
                agent_start += 2
            elif "=" in arg and not arg.startswith("-"):
                agent_start += 1
            else:
                break
    if agent_start >= len(argv):
        return command
    if argv[agent_start : agent_start + 2] == ["omarchy-agent", "--inline"]:
        # Older snapshots converted an unknown conversation into a global
        # --continue. Open the harness without that guess.
        args = [arg for arg in argv[agent_start + 2 :] if arg != "--continue"]
        agent = "pi" if "--local-model" in args else option_value(args, "--agent") or ""
        # A window restored once keeps the session it moved to since.
        session = live_session(agent, pid) if agent in RESUMABLE else None
        if session:
            args = drop_options(args, {"--session": 1}) + ["--session", session]
        return shlex.join(argv[: agent_start + 2] + args)
    agent = os.path.basename(argv[agent_start])
    if agent not in RESUMABLE or argv[agent_start] not in {agent, NATIVE_CODEX}:
        return command
    args = argv[agent_start + 1 :]
    if agent == "codex":
        session = codex_thread_from_title(pid, title) or codex_thread(pid) or option_value(args, "resume")
        binary = NATIVE_CODEX if os.access(NATIVE_CODEX, os.X_OK) else agent
        # The account wrapper is bypassed only when Omarchy already provided
        # an explicit home (including its explicit selection of Main).
        if not any(a.startswith("OMARCHY_AGENT_CODEX_HOME=") for a in argv[start:agent_start]):
            binary = agent
        # Keep Omarchy's approval policy and the account chosen for the window.
        resume = [binary, "--approve-for-me", "resume"]
        if session:
            resume.append(session)
    elif agent in DIRECT_RESUME:
        session = live_session(agent, pid) or option_value(args, "--resume")
        if not session:
            return command
        kept = drop_options(args, DIRECT_SESSION_OPTIONS[agent])
        flag = ["--resume=" + session] if agent == "copilot" else ["--resume", session]
        resume = [argv[agent_start]] + kept + flag
    elif agent == "pi" and any(option in args for option in PI_MODEL_OPTIONS):
        session = live_session(agent, pid) or option_value(args, "--session")
        provider, model = option_value(args, "--provider"), option_value(args, "--model")
        if provider == LOCAL_PROVIDER and model:
            # The launcher starts the local model server first when it is down.
            resume = ["omarchy-agent", "--inline", "--local-model", model]
        else:
            resume = [argv[agent_start]]
            for option in PI_MODEL_OPTIONS:
                value = option_value(args, option)
                if value:
                    resume += [option, value]
        if session:
            resume += ["--session", session]
    else:
        session = live_session(agent, pid) or option_value(args, SESSION_FLAGS[agent])
        resume = ["omarchy-agent", "--inline", "--agent", agent]
        if session:
            resume += ["--session", session]
        for arg in argv[start:agent_start]:
            if arg.startswith(f"OMARCHY_AGENT_{agent.upper()}_HOME="):
                resume.append("--account-home=" + arg.split("=", 1)[1])
    return shlex.join(argv[:agent_start] + resume)


def option_value(args: list[str], option: str) -> str | None:
    for flag, value in zip(args, args[1:] + [""]):
        if flag == "--":
            break
        if flag.startswith(option + "="):
            return flag.split("=", 1)[1] or None
        if flag == option and value and not value.startswith("-"):
            return value
    return None


def drop_options(args: list[str], options: dict[str, int | str]) -> list[str]:
    """args without the given options and their values, and without a prompt after --."""
    kept: list[str] = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            break
        name = arg.split("=", 1)[0]
        arity = options.get(name)
        if arity is None:
            kept.append(arg)
            index += 1
            continue
        index += 1
        if "=" in arg:
            continue
        if arity == "?":
            if index < len(args) and not args[index].startswith("-"):
                index += 1
        else:
            index += int(arity)
    return kept


def live_session(agent: str, terminal_pid: int | None) -> str | None:
    """The session the agent under this terminal has open now, when exactly one is."""
    finder = LIVE_FINDERS.get(agent)
    if terminal_pid is None or finder is None:
        return None
    sessions = {session for pid in descendants(terminal_pid) for session in [finder(pid)] if session}
    return next(iter(sessions)) if len(sessions) == 1 else None


def descendants(pid: int, max_depth: int = 5) -> list[int]:
    """Host processes under pid, nearest first."""
    found: list[int] = []
    level = [pid]
    for _ in range(max_depth):
        level = [
            child for parent in level for child in proc.list_children(parent) if proc.is_host_process(child)
        ]
        found += level
    return found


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
        with open(os.path.join(home, "sessions", f"{pid}.json")) as f:
            record: Any = json.load(f)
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
    matches = {m[1] for target in fd_targets(pid) for m in [AGY_PRESENCE.search(target)] if m}
    return next(iter(matches)) if len(matches) == 1 else None


def grok_session(pid: int) -> str | None:
    """Grok keeps the event log of the open session open under its home."""
    home = agent_home(pid, "GROK_HOME", "~/.grok").rstrip("/") + "/"
    matches = {
        m[1]
        for target in fd_targets(pid)
        if target.startswith(home)
        for m in [GROK_EVENTS.search(target)]
        if m
    }
    return next(iter(matches)) if len(matches) == 1 else None


def copilot_session(pid: int) -> str | None:
    """Copilot holds session-state/<id>/inuse.<pid>.hold while the session is open."""
    matches = {
        m[1] for target in fd_targets(pid) for m in [COPILOT_HOLD.search(target)] if m and int(m[2]) == pid
    }
    return next(iter(matches)) if len(matches) == 1 else None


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
    if not cwd or started is None:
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
        except OSError:
            continue
        if modified < started:
            continue
        created = (
            datetime.strptime(match[1], "%Y-%m-%dT%H-%M-%S-%fZ").replace(tzinfo=timezone.utc).timestamp()
        )
        touched.append((modified, created, match[2]))
    if not touched:
        return None
    # A session created by this process is its own; another pi in the same
    # directory could have written any of the others.
    own = [entry for entry in touched if entry[1] >= started - 2]
    if len(own) == 1:
        return own[0][2]
    if len(touched) == 1 or not other_pi_in(cwd, pid):
        return max(touched)[2]
    return None


def pi_record_dir() -> str | None:
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    return os.path.join(runtime, "omarchy-last-session", "pi") if runtime else None


def read_pi_record(pid: int) -> str | None:
    """The ID the pi extension wrote for this process, when it is one."""
    directory = pi_record_dir()
    if directory is None:
        return None
    path = os.path.join(directory, str(pid))
    try:
        # A record older than the process belongs to an earlier process with this pid.
        started = process_start(pid)
        if started is None or os.stat(path).st_mtime < started - 1:
            return None
        with open(path) as f:
            session = f.read().strip()
    except OSError:
        return None
    return session if UUID.fullmatch(session) else None


def other_pi_in(cwd: str, pid: int) -> bool:
    for path in glob.glob(f"{proc.PROC_ROOT}/[0-9]*"):
        other = int(os.path.basename(path))
        if other != pid and proc.read_comm(other) == "pi" and proc.read_cwd(other) == cwd:
            return True
    return False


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


LIVE_FINDERS = {
    "agy": agy_session,
    "claude": claude_session,
    "copilot": copilot_session,
    "grok": grok_session,
    "pi": pi_session,
}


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
    ids = {path[-42:-6] for path in glob.iglob(pattern) if re.fullmatch(hypr.CODEX_UUID, path[-42:-6])}
    return next(iter(ids)) if len(ids) == 1 else None


def codex_thread(terminal_pid: int | None) -> str | None:
    """The conversation the terminal's Codex shows, from the nearest Codex process."""
    if terminal_pid is None:
        return None
    pid = next((pid for pid in descendants(terminal_pid) if proc.read_comm(pid) == "codex"), None)
    return codex_session(pid) if pid is not None else None


def codex_session(pid: int) -> str | None:
    """The one conversation a Codex process has open: from its writer locks, else from its
    rollout files. Left out are sub-agent threads it runs alongside, and a thread with no
    rollout: Codex locks one before the first message, and resuming it fails."""
    if proc.read_comm(pid) != "codex":
        return None
    home = agent_home(pid, "CODEX_HOME", "~/.codex").rstrip("/") + "/"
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
    saved = {thread: rollouts.get(thread) or find_codex_rollout(home, thread) for thread in locks or rollouts}
    shown = {thread for thread, rollout in saved.items() if rollout and not is_codex_subagent(rollout)}
    return next(iter(shown)) if len(shown) == 1 else None


def find_in_terminal(terminal_pid: int) -> tuple[int, list[str]] | None:
    """(pid, command that reopens its session) of the agent someone started in a terminal, or
    that opens a new one when it has none yet. The nearest one: an agent can run another as a tool."""
    finders = {**LIVE_FINDERS, "codex": codex_session}
    pids = descendants(terminal_pid)
    for pid in pids:
        for agent, finder in finders.items():
            session = finder(pid)
            if session:
                return pid, [agent, *(arg.format(session) for arg in RESUME_ARGUMENTS[agent])]
    for pid in pids:
        name = name_interactive_agent(pid)
        if name:
            return pid, [name]
    return None


def name_interactive_agent(pid: int) -> str | None:
    """The agent pid runs, unless its command line is a job to do, which must not run again."""
    argv = proc.read_cmdline(pid) or []
    if argv and os.path.basename(argv[0]) in INTERPRETERS:
        argv = argv[1:]
    name = os.path.basename(argv[0]) if argv else ""
    if name not in RESUMABLE or ONE_SHOT_OPTIONS.intersection(argv):
        return None
    is_job = len(argv) > 1 and not argv[1].startswith("-") and argv[1] != "resume"
    return None if is_job else name


def find_codex_rollout(home: str, thread: str) -> str | None:
    paths = glob.glob(os.path.join(glob.escape(home), "sessions", "*", "*", "*", f"rollout-*-{thread}.jsonl"))
    return paths[0] if len(paths) == 1 else None


def is_codex_subagent(rollout: str | None) -> bool:
    """A rollout whose session_meta names a parent thread or a sub-agent source."""
    if not rollout:
        return False
    try:
        with open(rollout) as f:
            first: Any = json.loads(f.readline())
    except (OSError, ValueError):
        return False
    if not isinstance(first, dict):
        return False
    payload: Any = cast("dict[str, Any]", first).get("payload")
    if not isinstance(payload, dict):
        return False
    meta = cast("dict[str, Any]", payload)
    source: Any = meta.get("source")
    return bool(meta.get("parent_thread_id")) or (isinstance(source, dict) and "subagent" in source)
