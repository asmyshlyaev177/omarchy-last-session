"""Resume the conversation in an Omarchy agent terminal."""

from __future__ import annotations

import glob
import os
import re
import shlex
from collections.abc import Iterator
from datetime import datetime, timezone
from typing import Any, cast

from omarchy_last_session import config, files, hypr, proc

TITLE_SCRIPT = 'printf "\\033]2;%s\\007" "$1"; shift; exec "$@"'
NATIVE_CODEX = "/usr/lib/openai-codex/bin/codex"
CODEX_THREAD = re.compile(rf"({hypr.CODEX_UUID})\.lock")
# Codex builds without writer locks keep the conversation's rollout file open instead.
CODEX_ROLLOUT = re.compile(rf"/sessions/\d{{4}}/\d\d/\d\d/rollout-[^/]*-({hypr.CODEX_UUID})\.jsonl")
# Harnesses with exact session selection in the Omarchy launcher, plus Grok
# and Copilot, which the launcher opens fresh but whose own CLIs resume by ID.
RESUMABLE = {"agy", "claude", "codex", "copilot", "grok", "kilo", "opencode", "pi"}
# The harnesses relaunched as their own command, since the Omarchy launcher refuses
# --session for them. Their options that pick or seed a session, with how many values each
# takes, are dropped before the live session is appended. "?" takes one if present.
DIRECT_SESSION_OPTIONS: dict[str, dict[str, int | str]] = {
    "copilot": {"--resume": "?", "-r": "?", "--continue": 0, "--interactive": 1, "-i": 1},
    "grok": {"--resume": "?", "-r": "?", "--continue": 0, "-c": 0, "--session-id": 1, "-s": 1, "--fork": "?"},
}
# How Omarchy hands a starting prompt to each agent it cannot resume, by the program it runs
# (omarchy-agent, 4.6.2). Amp's comes through a pipe.
PROMPT_OPTIONS = {
    "crush": ("crush", "run"),
    "cursor-agent": ("cursor-agent", "--"),
    "devin": ("devin", "--"),
    "hermes": ("hermes", "--query"),
    "kimi": ("kimi", "--prompt"),
    "mcode": ("mcode", "--"),
    "muse": ("muse", "--"),
    "omarchy-launch-openclaw": ("openclaw", "--message"),
    "omp": ("omp", "--"),
    "ori": ("ori", "--prompt"),
    "qwen": ("qwen", "--prompt-interactive"),
}
# What Omarchy runs in a window of its own first when an agent's command is missing.
INSTALLER = "omarchy-install-ai-cli"
# Omarchy's provider name for a model served on this machine.
LOCAL_PROVIDER = "omarchy-local"
# What a pi window needs to reach a model the launcher configured.
PI_MODEL_OPTIONS = ("--extension", "--provider", "--model")
# What runs an agent that is a script, so the agent's own name comes second.
INTERPRETERS = {"bash", "bun", "node", "sh"}
# Options that answer one prompt and exit.
ONE_SHOT_OPTIONS = {"-p", "--print"}
UUID = re.compile(hypr.CODEX_UUID)
AGY_PRESENCE = re.compile(rf"/antigravity-cli/presence/({hypr.CODEX_UUID})\.lock")
GROK_EVENTS = re.compile(rf"/sessions/[^/]+/({hypr.CODEX_UUID})/events\.jsonl")
COPILOT_HOLD = re.compile(rf"/session-state/({hypr.CODEX_UUID})/inuse\.(\d+)\.hold")
PI_SESSION = re.compile(rf"(\d{{4}}-\d\d-\d\dT\d\d-\d\d-\d\d-\d{{3}}Z)_({hypr.CODEX_UUID})\.jsonl")
# How each harness's own command names the session to open.
SESSION_FLAGS = {
    "agy": "--conversation",
    "claude": "--resume",
    "codex": "resume",
    "copilot": "--resume",
    "grok": "--resume",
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
        # It starts itself this way, prompt and all, for a local model that is not running.
        args = drop_options(argv[agent_start + 2 :], {"--continue": 0, "--prompt": 1})
        # It names no agent when the local model is the default one, which opens in pi.
        agent = "pi" if "--local-model" in args else option_value(args, "--agent") or "pi"
        # A window restored once keeps the session it moved to since.
        # The launcher refuses a session for the others, and the window would close.
        session = None if agent in DIRECT_SESSION_OPTIONS else live_session(agent, pid)
        if session:
            args = drop_options(args, {"--session": 1}) + ["--session", session]
        return shlex.join(argv[: agent_start + 2] + args)
    prompted = find_prompted_agent(argv[agent_start:])
    if prompted:
        return shlex.join(argv[:agent_start] + build_launcher_argv(prompted, argv[start:agent_start]))
    agent = os.path.basename(argv[agent_start])
    if agent not in RESUMABLE or argv[agent_start] not in {agent, NATIVE_CODEX}:
        return command
    args = argv[agent_start + 1 :]
    if agent == "codex":
        session = (
            codex_thread_from_title(pid, title) or live_session(agent, pid) or option_value(args, "resume")
        )
        binary = NATIVE_CODEX if os.access(NATIVE_CODEX, os.X_OK) else agent
        # The account wrapper is bypassed only when Omarchy already provided
        # an explicit home (including its explicit selection of Main).
        if not any(a.startswith("OMARCHY_AGENT_CODEX_HOME=") for a in argv[start:agent_start]):
            binary = agent
        # Keep Omarchy's approval policy and the account chosen for the window.
        resume = [binary, "--approve-for-me", "resume"]
        if session:
            resume.append(session)
    elif agent in DIRECT_SESSION_OPTIONS:
        session = (
            live_session(agent, pid) or option_value(args, SESSION_FLAGS[agent]) or option_value(args, "-r")
        )
        resume = [argv[agent_start]] + drop_options(args, DIRECT_SESSION_OPTIONS[agent])
        if session:
            resume += build_session_arguments(agent, session)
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
        resume = build_launcher_argv(agent, argv[start:agent_start], session)
    return shlex.join(argv[:agent_start] + resume)


def build_launcher_argv(agent: str, environment: list[str], session: str | None = None) -> list[str]:
    argv = ["omarchy-agent", "--inline", "--agent", agent]
    if session:
        argv += ["--session", session]
    for arg in environment:
        if arg.startswith(f"OMARCHY_AGENT_{agent.upper()}_HOME="):
            argv.append("--account-home=" + arg.split("=", 1)[1])
    return argv


def is_installer(argv: list[str]) -> bool:
    """Whether this is the window that installs a missing agent, and then starts it with its prompt:
    a shell's script that runs the installer, not one that has its name in an argument. Omarchy
    runs it in bash, whatever shells the user has configured."""
    for shell, flag, script in zip(argv, argv[1:], argv[2:]):
        if os.path.basename(shell) in config.SHELLS | {"bash"} and flag == "-c":
            return runs_installer(script)
    return False


def runs_installer(script: str) -> bool:
    words = shlex.shlex(script, posix=True, punctuation_chars=True)
    words.whitespace_split = True
    words.commenters = ""
    previous = ";"
    try:
        for word in words:
            if word == INSTALLER and previous in (";", "&&", "||"):
                return True
            previous = word
    except ValueError:
        # A prompt quoted in a way only bash reads. It comes after the installer.
        pass
    return False


def find_prompted_agent(argv: list[str]) -> str | None:
    """The agent Omarchy started with a prompt and cannot resume, which would do the job again."""
    if argv[:2] == ["bash", "-c"] and argv[3:4] == ["amp"]:
        return "amp"
    agent, option = PROMPT_OPTIONS.get(argv[0], (None, ""))
    return agent if any(arg == option or arg.startswith(option + "=") for arg in argv[1:]) else None


def build_session_arguments(agent: str, session: str) -> list[str]:
    # Copilot's value is optional, so it has to be attached.
    flag = SESSION_FLAGS[agent]
    return [f"{flag}={session}"] if agent == "copilot" else [flag, session]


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
    return None if other_pi_in(cwd, pid) else max(touched)[2]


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
    ids = {path[-42:-6] for path in glob.iglob(pattern) if re.fullmatch(hypr.CODEX_UUID, path[-42:-6])}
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


def live_session(agent: str, terminal_pid: int | None) -> str | None:
    """The session the agent under this terminal has open now."""
    finder = LIVE_FINDERS.get(agent)
    if terminal_pid is None or finder is None:
        return None
    return next(filter(None, map(finder, iter_without_tools(terminal_pid))), None)


def iter_without_tools(pid: int) -> Iterator[int]:
    """pid and the processes under it, nearest first, without the agents another one runs as
    tools: their sessions are not the one on screen, even when that one has none."""
    inside: set[int] = set()
    for current in [pid, *proc.iter_descendants(pid)]:
        argv = proc.read_cmdline(current) or []
        name = name_agent(argv)
        if name and current in inside and not is_codex_server(current):
            continue
        # A script is a launcher, and the agent itself is its child.
        if name and os.path.basename(argv[0]) == name:
            inside.update(proc.iter_descendants(current))
        yield current


def find_in_terminal(pid: int) -> tuple[int, list[str]] | None:
    """(pid, command that reopens its session) of the nearest agent at or under pid, a terminal or
    what a pane of one runs, or that opens a new one when it has none yet."""
    finders = LIVE_FINDERS
    nearest: tuple[int, list[str]] | None = None
    for current in iter_without_tools(pid):
        for agent, finder in finders.items():
            session = finder(current)
            if session:
                found = nearest[0] if nearest else current
                return found, [agent, *build_session_arguments(agent, session)]
        name = name_interactive_agent(current) if nearest is None else None
        if name:
            nearest = current, [name]
            # From here on only a launcher's child, or Codex's server, can have the session.
            finders = {agent: finder for agent, finder in finders.items() if agent == name}
    return nearest


def name_interactive_agent(pid: int) -> str | None:
    """The agent pid runs, unless its command line is a job to do, which must not run again."""
    argv = proc.read_cmdline(pid) or []
    name = name_agent(argv)
    if name is None or ONE_SHOT_OPTIONS.intersection(argv):
        return None
    args = argv[1:] if os.path.basename(argv[0]) == name else argv[2:]
    is_job = bool(args) and not args[0].startswith("-") and args[0] != "resume"
    return None if is_job else name


def name_agent(argv: list[str]) -> str | None:
    """The agent a command line runs, by itself or as a script."""
    names = [os.path.basename(arg) for arg in argv[:2]]
    if names and names[0] in INTERPRETERS:
        names = names[1:]
    return names[0] if names and names[0] in RESUMABLE else None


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
