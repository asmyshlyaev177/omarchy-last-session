"""Resume the conversation in an Omarchy agent terminal."""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Iterator

from omarchy_last_session import config, conversations, proc

TITLE_SCRIPT = 'printf "\\033]2;%s\\007" "$1"; shift; exec "$@"'
NATIVE_CODEX = "/usr/lib/openai-codex/bin/codex"
# Harnesses with exact session selection in the Omarchy launcher, plus Grok
# and Copilot, which the launcher opens fresh but whose own CLIs resume by ID.
RESUMABLE = {"agy", "claude", "codex", "copilot", "grok", "kilo", "opencode", "pi"}
DIRECT = {"copilot", "grok"}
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
# Options that answer one prompt and exit. Codex's -p names a configuration profile.
ONE_SHOT_OPTIONS = {"-p", "--print"}
ACCOUNT_DIRS = {
    "codex": ("CODEX_HOME", "~/.codex"),
    "claude": ("CLAUDE_CONFIG_DIR", "~/.claude"),
    "grok": ("GROK_HOME", "~/.grok"),
}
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
    if os.path.basename(argv[agent_start]) == "omarchy-agent" and argv[agent_start + 1 : agent_start + 2] == [
        "--inline"
    ]:
        # Older snapshots converted an unknown conversation into a global
        # --continue. Open the harness without that guess.
        # It starts itself this way, prompt and all, for a local model that is not running.
        args = drop_options(argv[agent_start + 2 :], {"--continue": 0, "--prompt": 1})
        # It names no agent when the local model is the default one, which opens in pi.
        agent = "pi" if "--local-model" in args else option_value(args, "--agent") or "pi"
        # A window restored once keeps the session it moved to since.
        # The launcher refuses a session for the others, and the window would close.
        session = None if agent in DIRECT else live_session(agent, pid)
        if not session and agent in RESUMABLE - DIRECT:
            selection = option_value(args, "--session")
            if selection:
                session = explicit_session(agent, [SESSION_FLAGS[agent], selection])
        args = drop_options(args, {"--session": 1})
        if session:
            args += ["--session", session]
        return shlex.join(argv[: agent_start + 2] + args)
    prompted = find_prompted_agent(argv[agent_start:])
    if prompted:
        return shlex.join(argv[:agent_start] + build_launcher_argv(prompted, argv[start:agent_start]))
    agent = os.path.basename(argv[agent_start])
    if agent not in RESUMABLE:
        return command
    args = argv[agent_start + 1 :]
    if agent == "codex":
        session = (
            live_session(agent, pid)
            or conversations.codex_thread_from_title(pid, title)
            or explicit_session(agent, args)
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
    elif agent in DIRECT:
        session = live_session(agent, pid) or explicit_session(agent, args)
        # Only the launcher's known policy flags survive. A positional argument or an
        # unfamiliar option may be a one-shot job, even without a "--" separator.
        resume = [argv[agent_start]]
        if agent == "copilot" and args[:1] == ["--allow-all"]:
            resume += args[:1]
        if agent == "grok" and args[:2] == ["--permission-mode", "bypassPermissions"]:
            resume += args[:2]
        if session:
            resume += build_session_arguments(agent, session)
    elif agent == "pi" and any(option in args for option in PI_MODEL_OPTIONS):
        session = live_session(agent, pid) or explicit_session(agent, args)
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
        session = live_session(agent, pid) or explicit_session(agent, args)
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
    agent, option = PROMPT_OPTIONS.get(os.path.basename(argv[0]), (None, ""))
    return agent if any(arg == option or arg.startswith(option + "=") for arg in argv[1:]) else None


def build_session_arguments(agent: str, session: str) -> list[str]:
    # Copilot's value is optional, so it has to be attached.
    flag = SESSION_FLAGS[agent]
    return [f"{flag}={session}"] if agent == "copilot" else [flag, session]


def explicit_session(agent: str, args: list[str]) -> str | None:
    value = option_value(args, SESSION_FLAGS[agent])
    if not value and agent in DIRECT:
        value = option_value(args, "-r")
    if not value:
        return None
    if agent in {"opencode", "kilo"}:
        return value if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,255}", value) else None
    return value if conversations.UUID.fullmatch(value) else None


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
    what a pane of one runs, or that opens a new one when it has none yet."""
    nearest: tuple[int, list[str]] | None = None
    for current in iter_without_tools(pid):
        argv = proc.read_cmdline(current) or []
        recognized = name_agent(argv)
        if recognized and is_one_shot(recognized, argv):
            return None
        for agent, finder in conversations.LIVE_FINDERS.items():
            if nearest and agent != nearest[1][0]:
                continue
            session = finder(current)
            if session:
                found = nearest[0] if nearest else current
                return found, [agent, *build_session_arguments(agent, session)]
        name = name_interactive_agent(argv) if nearest is None else None
        if name:
            command = [name]
            if name in {"opencode", "kilo"}:
                selected = explicit_session(name, argv)
                if selected:
                    command += build_session_arguments(name, selected)
            nearest = current, command
    return nearest


def pin_account(agent: str, pid: int) -> list[str]:
    """What gives the agent the account directory pid has, where a login would give it another:
    the conversation is in there. Omarchy sets it for `claude` and `codex` typed at a prompt."""
    if agent not in ACCOUNT_DIRS:
        return []
    variable, default = ACCOUNT_DIRS[agent]
    home = proc.read_environ(pid).get(variable)
    at_login = os.environ.get(variable) or os.path.expanduser(default)
    if not home or os.path.normpath(home) == os.path.normpath(at_login):
        return []
    return ["env", f"{variable}={home}"]


def is_one_shot(agent: str, argv: list[str]) -> bool:
    if agent == "codex":
        return "exec" in argv[1:]
    options = {arg.split("=", 1)[0] for arg in argv[1:]}
    return bool(ONE_SHOT_OPTIONS & options) or (agent == "copilot" and "--prompt" in options)


def name_interactive_agent(argv: list[str]) -> str | None:
    name = name_agent(argv)
    if name is None:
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
