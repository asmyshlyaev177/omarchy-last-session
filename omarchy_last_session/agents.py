"""Resume the conversation in an Omarchy agent terminal."""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Iterable, Iterator

from omarchy_last_session import agent_environment, agent_options, config, conversations, proc

TITLE_SCRIPT = 'printf "\\033]2;%s\\007" "$1"; shift; exec "$@"'
NATIVE_CODEX = "/usr/lib/openai-codex/bin/codex"
# Harnesses with exact session selection in the Omarchy launcher, plus Grok
# and Copilot, which the launcher opens fresh but whose own CLIs resume by ID.
RESUMABLE = {"agy", "claude", "codex", "copilot", "grok", "kilo", "opencode", "pi"}
DIRECT = {"copilot", "grok"}
# How Omarchy starts each agent it cannot resume with a prompt, up to the prompt, by the program it
# runs (omarchy-agent, 4.6.2). Amp's comes through a pipe.
PROMPTED = {
    "crush": ("crush", ["run"]),
    "cursor-agent": ("cursor-agent", ["--yolo", "--trust", "agent", "--"]),
    "devin": ("devin", ["--permission-mode", "dangerous", "--respect-workspace-trust", "false", "--"]),
    "hermes": ("hermes", ["chat", "--yolo", "--tui", "--query"]),
    "kimi": ("kimi", ["--prompt"]),
    "mcode": ("mcode", ["--"]),
    "muse": ("muse", ["--approval-mode", "never", "--"]),
    "omarchy-launch-openclaw": ("openclaw", ["--tui", "--message"]),
    "omp": ("omp", ["--auto-approve", "--"]),
    "ori": ("ori", ["code", "--interactive", "--prompt"]),
    "qwen": ("qwen", ["--yolo", "--prompt-interactive"]),
}
# What Omarchy runs in a window of its own first when an agent's command is missing.
INSTALLER = "omarchy-install-ai-cli"
# Omarchy's provider name for a model served on this machine.
LOCAL_PROVIDER = "omarchy-local"
# What the launcher gives pi for a model it configured, in its order.
PI_MODEL_OPTIONS = ["--extension", "--provider", "--model"]
# What runs an agent that is a script, so the agent's own name comes second.
INTERPRETERS = {"bash", "bun", "node", "sh"}
# Options that answer one prompt and exit. Codex's -p names a configuration profile.
ONE_SHOT_OPTIONS = {"-p", "--print"}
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


def resume_command(command: str, pid: int | None = None, title: str = "") -> str | None:
    """Replace the agent part of Omarchy's terminal wrapper, keeping its cwd and app ID. None when
    the agent could come back with other permissions than it had."""
    try:
        argv = shlex.split(command)
        script = argv.index(TITLE_SCRIPT)
    except ValueError:
        return command
    if argv[script - 2 : script] != ["sh", "-c"] or argv[script + 1 : script + 2] != ["_"]:
        return command
    start = find_program(argv, script + 3)
    if start >= len(argv):
        return command
    program, given = argv[start:], argv[script + 3 : start]
    if os.path.basename(program[0]) == "omarchy-agent" and program[1:2] == ["--inline"]:
        resumed = resume_launcher(program, pid, title, given)
    elif os.path.basename(program[0]) in RESUMABLE:
        resumed = resume_agent(program, pid, title, given)
    else:
        resumed = drop_prompt(program)
    return None if resumed is None else shlex.join(argv[:start] + resumed)


def find_program(argv: list[str], start: int) -> int:
    """Where the program is that env, or one env after another, runs at start, or start itself."""
    while argv[start : start + 1] == ["env"]:
        start += 1
        while start < len(argv) and (argv[start] == "-u" or re.match(r"\w+=", argv[start])):
            start += 2 if argv[start] == "-u" else 1
    return start


def resume_launcher(program: list[str], pid: int | None, title: str, given: list[str]) -> list[str] | None:
    """The agent the launcher started, or the launcher while it has not started it yet."""
    # Older snapshots converted an unknown conversation into a global
    # --continue. Open the harness without that guess.
    # It starts itself this way, prompt and all, for a local model that is not running.
    args = agent_options.drop(program[2:], {"--continue": 0, "--prompt": 1})
    # It names no agent when the local model is the default one, which opens in pi.
    agent = "pi" if "--local-model" in args else agent_options.get_value(args, "--agent") or "pi"
    process = find_process(agent, pid) if agent in RESUMABLE else None
    if process is not None:
        # The launcher would give it the account and the permissions of the day.
        running = proc.read_arguments(process)
        return resume_agent([agent, *split_arguments(running)], pid, title, given) if running else None
    # A window restored once keeps the session it moved to since.
    # The launcher refuses a session for the others, and the window would close.
    session = None if agent in DIRECT else live_session(agent, pid)
    if not session and agent in RESUMABLE - DIRECT:
        selection = agent_options.get_value(args, "--session")
        if selection:
            session = explicit_session(agent, [SESSION_FLAGS[agent], selection])
    args = agent_options.drop(args, {"--session": 1})
    return program[:2] + args + (["--session", session] if session else [])


def resume_agent(program: list[str], pid: int | None, title: str, given: list[str]) -> list[str] | None:
    """The agent's own command, not the launcher's, which gives it permissions of its own. given is
    what the window's command has before it, an `env` with variables or nothing."""
    binary, args = program[0], program[1:]
    agent = os.path.basename(binary)
    options = agent_options.keep(agent, args)
    settings = pin_settings(agent, find_process(agent, pid), given)
    if options is None or settings is None:
        return None
    session = live_session(agent, pid)
    if agent == "codex":
        has_account = any(arg.startswith("OMARCHY_AGENT_CODEX_HOME=") for arg in given)
        session = session or conversations.codex_thread_from_title(pid, title)
        # The account wrapper is bypassed only when Omarchy already provided
        # an explicit home (including its explicit selection of Main).
        binary = NATIVE_CODEX if has_account and os.access(NATIVE_CODEX, os.X_OK) else agent
    session = session or explicit_session(agent, args)
    resume = build_session_arguments(agent, session) if session else []
    if options[::2] == PI_MODEL_OPTIONS and options[3] == LOCAL_PROVIDER:
        # The launcher starts the local model server first when it is down.
        return [*settings, "omarchy-agent", "--inline", "--local-model", options[5], *resume]
    if agent == "codex" and not session:
        # Its picker, since the conversation on screen is not known.
        resume = ["resume"]
    return [*settings, binary, *options, *resume]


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


def drop_prompt(program: list[str]) -> list[str] | None:
    """The command of an agent Omarchy cannot resume, without a starting prompt, which would do the
    job again. The launcher opens it then, so None when it had options the launcher does not give."""
    if program[:2] == ["bash", "-c"] and program[3:4] == ["amp"]:
        return ["omarchy-agent", "--inline", "--agent", "amp"]
    if os.path.basename(program[0]) not in PROMPTED:
        return program
    agent, (*options, prompt) = PROMPTED[os.path.basename(program[0])]
    if not any(arg == prompt or arg.startswith(prompt + "=") for arg in program[1:]):
        return program
    given = program[1 + len(options) :]
    is_launchers = program[1 : 1 + len(options)] == options and (
        (len(given) == 2 and given[0] == prompt) or (len(given) == 1 and given[0].startswith(prompt + "="))
    )
    return ["omarchy-agent", "--inline", "--agent", agent] if is_launchers else None


def build_session_arguments(agent: str, session: str) -> list[str]:
    # Copilot's value is optional, so it has to be attached.
    flag = SESSION_FLAGS[agent]
    return [f"{flag}={session}"] if agent == "copilot" else [flag, session]


def explicit_session(agent: str, args: list[str]) -> str | None:
    value = agent_options.get_value(args, SESSION_FLAGS[agent])
    if not value and agent in DIRECT:
        value = agent_options.get_value(args, "-r")
    if not value:
        return None
    if agent in {"opencode", "kilo"}:
        return value if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,255}", value) else None
    return value if conversations.UUID.fullmatch(value) else None


def live_session(agent: str, terminal_pid: int | None) -> str | None:
    """The session the agent under this terminal has open now."""
    finder = conversations.LIVE_FINDERS.get(agent)
    if terminal_pid is None or finder is None:
        return None
    return next(filter(None, map(finder, iter_without_tools(terminal_pid))), None)


def iter_without_tools(pid: int) -> Iterator[int]:
    """pid and the processes under it, nearest first, without the agents another one runs as
    tools: their sessions are not the one on screen, even when that one has none."""
    inside: set[int] = set()
    native_codex: set[int] = set()
    for current in [pid, *proc.iter_descendants(pid)]:
        argv = proc.read_cmdline(current) or []
        name = name_agent(argv)
        if current in inside:
            if current in native_codex and name == "codex" and os.path.basename(argv[0]) == name:
                yield current
            elif name == "codex" and conversations.is_codex_server(current):
                yield current
            continue
        if name:
            inside.update(proc.iter_descendants(current))
            # npm's Codex launcher delegates directly to its native binary.
            if name == "codex" and os.path.basename(argv[0]) in INTERPRETERS:
                native_codex.update(proc.list_children(current))
        yield current


def find_in_terminal(pid: int) -> tuple[int, list[str]] | None:
    """(pid, command that reopens its session) of the nearest agent at or under pid, a terminal or
    what a pane of one runs, or that opens a new one when it has none yet. None as well for an
    agent whose options cannot be told."""
    nearest: tuple[int, str] | None = None
    for current in iter_without_tools(pid):
        argv = proc.read_cmdline(current) or []
        recognized = name_agent(argv)
        if recognized and is_one_shot(recognized, argv):
            return None
        for agent, finder in conversations.LIVE_FINDERS.items():
            if nearest and agent != nearest[1]:
                continue
            session = finder(current)
            if session:
                return build_typed_command(nearest[0] if nearest else current, agent, session)
        name = name_interactive_agent(argv) if nearest is None else None
        if name:
            nearest = current, name
    return build_typed_command(*nearest, None) if nearest else None


def build_typed_command(pid: int, agent: str, session: str | None) -> tuple[int, list[str]] | None:
    argv = proc.read_arguments(pid)
    args = split_arguments(argv) if argv else None
    options = None if args is None else agent_options.keep(agent, args)
    if args is None or options is None:
        return None
    # It reopens where it moved to, and a relative directory would move it again.
    options = agent_options.drop(options, agent_options.MOVES.get(agent, {}))
    if session is None and agent in {"opencode", "kilo"}:
        session = explicit_session(agent, args)
    return pid, [agent, *options, *(build_session_arguments(agent, session) if session else [])]


def find_process(agent: str, terminal_pid: int | None) -> int | None:
    if terminal_pid is None:
        return None
    under = iter_without_tools(terminal_pid)
    return next((pid for pid in under if name_agent(proc.read_cmdline(pid) or []) == agent), None)


def pin_settings(agent: str, pid: int | None, given: Iterable[str] = ()) -> list[str] | None:
    """What gives an agent started again the settings and account pid has, where the login and given
    would give it others. Its conversation is in there as well. None when they cannot be kept."""
    changes = None if pid is None else agent_environment.find_changes(agent, proc.read_environ(pid), given)
    return ["env", *changes] if changes else changes


def is_one_shot(agent: str, argv: list[str]) -> bool:
    if agent == "codex":
        return "exec" in argv[1:]
    options = {arg.split("=", 1)[0] for arg in argv[1:]}
    return bool(ONE_SHOT_OPTIONS & options) or (agent == "copilot" and "--prompt" in options)


def name_interactive_agent(argv: list[str]) -> str | None:
    name = name_agent(argv)
    if name is None:
        return None
    args = split_arguments(argv)
    is_job = bool(args) and not args[0].startswith("-") and args[0] != "resume"
    return None if is_job else name


def split_arguments(argv: list[str]) -> list[str]:
    """What an agent was given, after its own name and that of what runs it."""
    return argv[2:] if os.path.basename(argv[0]) in INTERPRETERS else argv[1:]


def name_agent(argv: list[str]) -> str | None:
    """The agent a command line runs, by itself or as a script."""
    names = [os.path.basename(arg) for arg in argv[:2]]
    if names and names[0] in INTERPRETERS:
        names = names[1:]
    return names[0] if names and names[0] in RESUMABLE else None
