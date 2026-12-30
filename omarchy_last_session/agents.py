"""The agent a terminal runs, and the command that starts it again exactly as it ran."""

from __future__ import annotations

import os
import re
import shlex
import shutil
from collections import Counter
from collections.abc import Collection, Iterator

from omarchy_last_session import agent_environment, agent_options, agent_start, config, conversations, proc

TITLE_SCRIPT = 'printf "\\033]2;%s\\007" "$1"; shift; exec "$@"'
# Harnesses with exact session selection in the Omarchy launcher, plus Grok
# and Copilot, which the launcher opens fresh but whose own CLIs resume by ID.
RESUMABLE = {"agy", "claude", "codex", "copilot", "grok", "kilo", "opencode", "pi"}
AGENTS = frozenset(agent_environment.OWN)
# Omarchy's own commands that open one.
LAUNCHERS = {"omarchy-agent", "omarchy-launch-openclaw"}
# What Omarchy runs in a window of its own first when an agent's command is missing.
INSTALLER = "omarchy-install-ai-cli"
# What runs an agent that is a script, so the agent's own name comes later, and the options that
# give these a program as text.
INTERPRETER = re.compile(r"bun|node|python[\d.]*")
GIVES_PROGRAM = {"-c", "-e", "-m", "-p", "--eval", "--print"}
# Where a package has its scripts. One of an agent's name anywhere else is somebody's wrapper.
PACKAGED = re.compile(r"/(opt|usr/(bin|lib|share))/|.*/node_modules/")
# The packages whose script has another name than the agent.
SCRIPT_NAMES = {"/usr/lib/qwen-code/cli-entry.js": "qwen"}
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
# How each opens its list of sessions, for one that has several and does not show which is on screen.
PICKERS = {"codex": ["resume"], "copilot": ["--resume"], "pi": ["--resume"]}
# The background server of the agents whose windows share one, by a word of its command.
SHARED_SERVERS = {"agy": "server", "codex": "app-server", "grok": "leader", "opencode": "--service"}
# Replaces an agent that is not started again, so its window keeps its place.
SHELL = ["sh", "-c", 'exec "${SHELL:-sh}"']
# A shell with none but these waits at a prompt, and what runs in it was typed.
PROMPT_OPTION = re.compile(
    r"-[il]+|--login|--interactive|--norc|--noprofile|--no-config|--posix|--init-command=.*"
)
TAKES_A_VALUE = {"-C", "-O", "-o", "+O", "+o", "--init-command"}
# Options whose value is text that a shell or an editor runs, and those that name a window.
RUNS_TEXT = re.compile(r"-\w*c|-C|-e|--cmd|--command|--init-command")
EDITOR_COMMANDS = re.compile(r"-c|-S|--cmd|\+.*")
NAMES_A_WINDOW = re.compile(r"-a|-T|--app-id|--class|--name|--title")
# Their programs run on in a server, out of the window's sight.
MULTIPLEXERS = {"screen", "tmux", "zellij"}
NAMES_A_SESSION = re.compile(r"-\w*[sStnrRx]|--session|a|attach")
# An agent among their arguments is one they run, and not a file or a host.
RUNNERS = MULTIPLEXERS | set(
    "doas entr env nice nohup parallel run0 script setsid stdbuf strace sudo systemd-run time timeout"
    " uwsm uwsm-app watch xargs".split()
)
# Where updates put each version: Claude Code's own, and mise's, which deletes the one before.
VERSION = re.compile(r"(/versions/|/installs/[^/]+/)[^/]+")


def reopen_window(argv: list[str], pid: int, title: str = "", root: int | None = None) -> list[str] | None:
    """argv of a window's process with the agent in it as it runs. A shell in its place when it
    cannot come back as it ran, or None when nothing else of argv can be told from the agent. root is
    what this one window runs, when its process has others."""
    tops = proc.list_terminal_sessions(pid) if root is None else [root]
    is_listed = TITLE_SCRIPT in argv or os.path.basename(argv[0]) in list_terminals()
    if not is_listed and not tops:
        return None if runs_agent_text(argv) else argv
    agent = next((found for found in map(find_shown, tops) if found is not None), None)
    if agent is None and not names_agent(argv, tops):
        return argv
    start = find_program(argv, agent if agent in list(map(skip_wrapper, tops)) else None)
    if start is None:
        # An editor or an IDE with a terminal in it opens without the agent.
        return None if is_listed or is_told_to_run(argv, pid) else argv
    kept, public = split_environment(argv[start:], agent)
    # A terminal's title is that of the tab in front, which can be another one.
    title = title if len(tops) == 1 else ""
    command = None if agent is None else build_start(agent, agent_start.OPEN_SHELL, title, public)
    return argv[:start] + (kept + command if command else SHELL)


def list_terminals() -> set[str]:
    return {binary for binary, _, _ in config.TERMINALS.values()}


def is_told_to_run(argv: list[str], pid: int) -> bool:
    """Whether a program that is no terminal the user listed is given an agent, or a program that may
    start one."""
    path = proc.read_environ(pid).get("PATH", os.defpath)
    names = re.compile(rf"\b({'|'.join(AGENTS | LAUNCHERS)})\b")
    given = [arg for arg in argv[1:] if not os.path.isdir(arg)]
    return any(names.search(arg) or shutil.which(arg, path=path) for arg in given)


def find_shown(top: int, is_tool: bool = False) -> int | None:
    """The agent that top is or runs, but not one typed at a prompt, or that a program which is no
    script asks one thing."""
    argv = proc.read_cmdline(top) or []
    name = name_agent(argv)
    if agent_start.is_command(argv) or (name and not (is_tool and is_one_shot(name, argv))):
        return skip_wrapper(top)
    if is_prompt(argv) or is_tui(top, argv):
        return None
    is_tool = not is_shell(argv) and find_script(argv) is None
    return next(filter(None, (find_shown(child, is_tool) for child in proc.list_children(top))), None)


def skip_wrapper(pid: int) -> int:
    """The agent itself for a script of its name, which can add options and settings."""
    argv = proc.read_cmdline(pid) or []
    if find_script(argv) is None:
        return pid
    name = name_agent(argv)
    for child in proc.iter_descendants(pid):
        inner = proc.read_cmdline(child) or []
        if name is not None and name_agent(inner) == name and not is_one_shot(name, inner):
            return skip_wrapper(child)
    return pid


def is_wrapper(argv: list[str]) -> bool:
    """Whether argv is a script that may choose the options and the account of the agent it starts. A
    package's own script is the agent, and in a Python environment it is beside the interpreter."""
    script = find_script(argv)
    if script is None or is_shell(argv):
        return script is not None
    path = os.path.realpath(argv[script])
    return not PACKAGED.match(path) and os.path.dirname(path) != os.path.dirname(argv[0])


def is_shell(argv: list[str]) -> bool:
    return bool(argv) and os.path.basename(argv[0]).lstrip("-") in config.SHELLS | {"bash", "sh"}


def is_prompt(argv: list[str]) -> bool:
    if not is_shell(argv) or runs_agent_text(argv):
        return False
    options = [arg for before, arg in zip(argv, argv[1:]) if before not in TAKES_A_VALUE]
    return all(arg in TAKES_A_VALUE or PROMPT_OPTION.fullmatch(arg) for arg in options)


def is_tui(pid: int, argv: list[str]) -> bool:
    return proc.read_comm(pid) in config.TUI_PROGRAMS and can_run_again(pid, argv)


def can_run_again(pid: int, argv: list[str]) -> bool:
    """Whether the TUI pid opens without starting an agent. An editor's command does not have to name
    the one it opens, as `nvim +ClaudeCode` does not."""
    has_commands = any(map(EDITOR_COMMANDS.fullmatch, argv[1:]))
    return not starts_agent(argv) and not (has_commands and runs_agent(pid))


def runs_agent(pid: int) -> bool:
    return any(name_agent(proc.read_cmdline(child) or []) for child in proc.iter_descendants(pid))


def is_tool(pid: int, top: int) -> bool:
    """Whether an agent at or under top runs pid, as it does the editor for a long prompt."""
    for parent in [top, *proc.iter_descendants(top)]:
        if name_agent(proc.read_cmdline(parent) or []) and pid in proc.iter_descendants(parent):
            return True
    return False


def starts_agent(argv: list[str]) -> bool:
    return name_agent(argv) is not None or runs_agent_text(argv)


def runs_agent_text(argv: list[str]) -> bool:
    """Whether a shell or an editor is given text that names an agent, as in `nvim -c 'term claude'`."""
    return any(
        is_text(option, arg) and any(map(is_agent_name, split_text(arg)))
        for option, arg in zip(["", *argv], argv)
    )


def is_text(option: str, arg: str) -> bool:
    has_it_inside = arg.startswith(("+", "--command=", "--init-command="))
    return has_it_inside or RUNS_TEXT.fullmatch(option) is not None


def split_text(text: str) -> list[str]:
    text = re.sub(r"\bcd\s+[^\s;&|]+", "", re.sub(r"\bomarchy\s+agent\b", "omarchy-agent", text))
    return re.split(r"[^\w./@~-]+", text)


def names_agent(argv: list[str], tops: list[int]) -> bool:
    """Whether a terminal's command may start an agent, by itself or through what it runs."""
    # Omarchy's title for the window is the agent's name, also when it runs something else by then.
    given = argv[argv.index(TITLE_SCRIPT) + 3 :] if TITLE_SCRIPT in argv else argv
    if any(agent_start.is_command(given[i:]) for i in range(len(given))):
        return True
    return bool(count_agents(given) - count_other_uses(tops))


def count_agents(argv: list[str]) -> Counter[str]:
    """How often argv has each agent's name where it can be a program."""
    names_a_session = NAMES_A_SESSION if MULTIPLEXERS & set(map(os.path.basename, argv)) else NAMES_A_WINDOW
    words: list[str] = []
    for option, arg in zip(["", *argv], argv):
        if is_text(option, arg):
            words += split_text(arg)
        elif option == "omarchy" and arg == "agent":
            words.append("omarchy-agent")
        elif not NAMES_A_WINDOW.fullmatch(option) and not names_a_session.fullmatch(option):
            # tmux and others take a whole command as one argument.
            words += arg.split(maxsplit=1)[:1]
    return Counter(os.path.basename(word) for word in words if is_agent_name(word))


def count_other_uses(tops: list[int]) -> Counter[str]:
    """The same for the names that a program running there has as a host's or a file's, as `ssh pi`."""
    uses: Counter[str] = Counter()
    for pid in [found for top in tops for found in (top, *proc.iter_descendants(top))]:
        argv = proc.read_cmdline(pid) or [""]
        if is_shell(argv) or starts_agent(argv) or RUNNERS & set(map(os.path.basename, argv[:1])):
            continue
        # The most that one of them has, since sudo and what it runs have the same.
        uses |= Counter(os.path.basename(word) for arg in argv[1:] for word in split_text(arg))
    return uses


def is_agent_name(word: str) -> bool:
    if word.startswith("-") or "=" in word or ("/" in word and os.path.isdir(os.path.expanduser(word))):
        return False
    return os.path.basename(word) in AGENTS | LAUNCHERS


def find_program(argv: list[str], agent: int | None) -> int | None:
    """Where the program is that a terminal runs: after Omarchy's script, or where the agent is that
    runs in the terminal itself."""
    if TITLE_SCRIPT in argv:
        script = argv.index(TITLE_SCRIPT)
        is_omarchys = argv[script - 2 : script] == ["sh", "-c"] and argv[script + 1 : script + 2] == ["_"]
        return script + 3 if is_omarchys else None
    running = proc.read_cmdline(agent) or [] if agent is not None else []
    start = next((i for i in range(1, len(argv)) if runs(argv[i:], running)), None)
    if start is None:
        return None
    before = [arg for option, arg in zip(["", *argv], argv[:start]) if not NAMES_A_WINDOW.fullmatch(option)]
    if any(is_agent_name(arg) or is_shell([arg]) for arg in before):
        return None
    # An `env` in front of the agent.
    first = start - 1
    while re.match(r"\w+=", argv[first]) or argv[first - 1] == "-u":
        first -= 1 if re.match(r"\w+=", argv[first]) else 2
    return first if argv[first] == "env" else start


def runs(program: list[str], running: list[str]) -> bool:
    """Whether running is what program started. A package's script can add options before the ones it
    is given."""
    name = name_agent(running)
    if name is None:
        return False
    if agent_start.is_command(program):
        return True
    given, args = [arg for arg in program[1:] if arg], split_arguments(running)
    is_named = is_agent_name(program[0]) and os.path.basename(program[0]) == name
    return is_named and args[len(args) - len(given) :] == given


def split_environment(program: list[str], agent: int | None) -> tuple[list[str], list[tuple[str, str]]]:
    """What an `env` in front of program sets besides the agent's settings, which are set after it, and
    the settings that program has written in it, so that any user can read them already."""
    if agent_start.is_command(program):
        return [], [parse_assignment(setting) for setting in agent_start.parse(program[4:])[1].settings]
    if program[:1] != ["env"]:
        return [], []
    name = name_agent(proc.read_cmdline(agent) or []) if agent is not None else None
    end, kept = 1, ["env"]
    public: list[tuple[str, str]] = []
    while end < len(program) and (program[end] == "-u" or re.match(r"\w+=", program[end])):
        size = 2 if program[end] == "-u" else 1
        variable, value = parse_assignment(program[end + size - 1])
        if size == 1:
            public.append((variable, value))
        if name is None or not agent_environment.is_setting(name, variable):
            kept += program[end : end + size]
        end += size
    inner = split_environment(program[end:], agent)[1] if agent_start.is_command(program[end:]) else []
    return kept if len(kept) > 1 else [], public + inner


def parse_assignment(arg: str) -> tuple[str, str]:
    name, _, value = arg.partition("=")
    return name, value


def build_start(
    pid: int, otherwise: str, title: str = "", public: Collection[tuple[str, str]] = ()
) -> list[str] | None:
    """What starts the agent pid is again, with everything read from that one process. None when some
    of it cannot be told. public has the settings that can be read on the window's command line."""
    argv = proc.read_arguments(pid)
    # Neither can be trusted of a process that is not like the compositor.
    if not argv or not proc.is_host_process(pid):
        return None
    if agent_start.is_command(argv):
        # Still loading a local model.
        return agent_start.build_command(agent_start.parse(argv[4:])[1], otherwise)
    command = read_command(pid, argv, title)
    if command is None or is_wrapper(argv) or has_other_settings(command[0], pid):
        return None
    name, *args = command
    settings = agent_environment.read_settings(name, pid, public)
    directory, file, script = proc.read_cwd(pid), find_file(pid, argv), find_script(argv)
    if settings is None or directory is None or file is None:
        return None
    program = [file, name] if script is None else [file, *argv[: script + 1]]
    paths = find_paths(name, args, pid, directory)
    settings += keep_link(proc.read_environ(pid).get("PWD", ""), directory)
    agent = agent_start.Agent(name, directory, settings, paths, program + args)
    return agent_start.build_command(agent, otherwise)


def find_paths(name: str, args: list[str], pid: int, directory: str) -> list[str]:
    """The files and directories the agent has its settings and options from."""
    environ = agent_environment.read_own_settings(name, pid)
    paths = agent_options.find_paths(name, args, directory, environ)
    for value in environ.values():
        paths += agent_options.list_existing(value, directory)
    return sorted(set(paths))


def keep_link(shown: str, directory: str) -> list[str]:
    """The name a linked directory was entered by, which Antigravity takes for the project's."""
    is_link = shown != directory and agent_start.is_same_directory(shown, directory)
    return [f"PWD={shown}"] if is_link else []


def read_command(pid: int, argv: list[str], title: str = "") -> list[str] | None:
    """The agent's name, options and conversation."""
    name = name_agent(argv)
    if name is None or is_one_shot(name, argv):
        return None
    args = split_arguments(argv)
    options = agent_options.keep(name, args)
    if options is None:
        return None
    # It starts in the directory it moved to, and a relative one would move it again.
    options = agent_options.drop(options, agent_options.MOVES.get(name, {}))
    options = agent_options.use_own_server(name, options)
    if name not in RESUMABLE:
        return [name, *options]
    return [name, *options, *choose_conversation(name, pid, args, title)]


def choose_conversation(name: str, pid: int, args: list[str], title: str) -> list[str]:
    """The arguments that open what is on screen, or a list to choose from when that cannot be told."""
    session = live_session(name, pid)
    if name == "codex" and session in (None, conversations.SEVERAL):
        is_unknown = session or list_shared_servers(name) or {"fork", "resume"} & set(args)
        session = conversations.codex_thread_from_title(pid, title)
        session = session or (conversations.SEVERAL if is_unknown else conversations.EMPTY)
    if session is None:
        session = explicit_session(name, args)
    if session == conversations.SEVERAL:
        return PICKERS.get(name, [])
    return build_session_arguments(name, session) if session else []


def has_other_settings(agent: str, pid: int) -> bool:
    """Whether a server that windows of agent share runs with other settings than pid was given. Then
    those are the window's, and which server it uses cannot be told."""
    if agent_options.OWN_SERVER.get(agent) in (proc.read_cmdline(pid) or []):
        return False
    own = agent_environment.read_own_settings(agent, pid)
    servers = list_shared_servers(agent)
    return any(agent_environment.read_own_settings(agent, server) != own for server in servers)


def list_shared_servers(agent: str) -> list[int]:
    word = SHARED_SERVERS.get(agent)
    if word is None:
        return []
    servers = [pid for pid in conversations.iter_processes(agent) if word in (proc.read_cmdline(pid) or [])]
    return [pid for pid in servers if is_shared(pid, agent)]


def is_shared(pid: int, agent: str) -> bool:
    """An editor starts a server too, for itself."""
    parent = int((proc.read_stat(pid) or ["", "0"])[1])
    return parent <= 1 or proc.read_comm(parent) in {agent, "systemd"}


def find_file(pid: int, argv: list[str]) -> str | None:
    """The program file pid runs, past any wrapper of its name, whose options and settings it has
    already. By a link that leads there, or to a newer version of it, so that an update of the agent
    does not take it away."""
    file = proc.read_program(pid)
    if file is None or find_script(argv) is not None:
        return file
    path = proc.read_environ(pid).get("PATH", "")
    links = [os.path.join(directory, os.path.basename(argv[0])) for directory in path.split(":") if directory]
    links.append(VERSION.sub(r"\1latest", file))
    return next((link for link in links if link != file and leads_to(link, file)), file)


def leads_to(link: str, file: str) -> bool:
    target = os.path.realpath(link)
    return os.path.exists(target) and VERSION.sub(r"\1", target) == VERSION.sub(r"\1", file)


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


def build_session_arguments(agent: str, session: str) -> list[str]:
    # Copilot's value is optional, so it has to be attached.
    flag = SESSION_FLAGS[agent]
    return [f"{flag}={session}"] if agent == "copilot" else [flag, session]


def explicit_session(agent: str, args: list[str]) -> str | None:
    value = agent_options.get_session(agent, args)
    if not value:
        return None
    if agent in {"opencode", "kilo"}:
        return value if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,255}", value) else None
    return value if conversations.UUID.fullmatch(value) else None


def live_session(agent: str, terminal_pid: int | None) -> str | None:
    """What the agent under this terminal has open now, as its finder says it."""
    finder = conversations.LIVE_FINDERS.get(agent)
    if terminal_pid is None or finder is None:
        return None
    found = map(finder, iter_without_tools(terminal_pid))
    return next((session for session in found if session is not None), None)


def iter_without_tools(pid: int) -> Iterator[int]:
    """pid and the processes under it, nearest first, without the agents another one runs as
    tools: their sessions are not the one on screen, even when that one has none."""
    inside: set[int] = set()
    for current in [pid, *proc.iter_descendants(pid)]:
        argv = proc.read_cmdline(current) or []
        name = name_agent(argv)
        if current in inside:
            if name == "codex" and conversations.is_codex_server(current):
                yield current
            continue
        if name:
            inside.update(proc.iter_descendants(current))
        yield current


def find_in_terminal(pid: int) -> int | None:
    """The nearest agent at or under pid, a terminal or what a pane of one runs, that comes back when
    it was typed: one with a conversation or without a job. One that cannot resume is left out, unless
    the user lists it among the programs to run again."""
    for current in iter_without_tools(pid):
        argv = proc.read_cmdline(current) or []
        name = name_agent(argv)
        if agent_start.is_command(argv):
            return current
        if name is None or not (name in RESUMABLE or name in config.TUI_PROGRAMS):
            continue
        agent = skip_wrapper(current)
        has_job = is_job(proc.read_cmdline(agent) or []) and not live_session(name, agent)
        return None if has_job else agent
    return None


def is_job(argv: list[str]) -> bool:
    args = split_arguments(argv)
    return bool(args) and not args[0].startswith("-") and args[0] != "resume"


def is_one_shot(agent: str, argv: list[str]) -> bool:
    if agent == "codex":
        return "exec" in argv[1:]
    if agent == "opencode":
        return False  # -p is the prompt it opens with, and its jobs have a command of their own
    options = {arg.split("=", 1)[0] for arg in argv[1:]}
    return bool(ONE_SHOT_OPTIONS & options) or (agent == "copilot" and "--prompt" in options)


def split_arguments(argv: list[str]) -> list[str]:
    """What an agent was given, after its own name and that of what runs it."""
    return argv[(find_script(argv) or 0) + 1 :]


def find_script(argv: list[str]) -> int | None:
    """Where the script is in the command line of what interprets it."""
    program = os.path.basename(argv[0]) if argv else ""
    if program in {"bash", "sh"}:
        return 1 if len(argv) > 1 and not argv[1].startswith("-") else None
    if not INTERPRETER.fullmatch(program):
        return None
    script = next((i for i in range(1, len(argv)) if not argv[i].startswith("-")), None)
    return None if script is None or GIVES_PROGRAM & set(argv[1:script]) else script


def name_agent(argv: list[str]) -> str | None:
    """The agent a command line runs, by itself or as a script."""
    if not argv:
        return None
    program = argv[find_script(argv) or 0]
    name = SCRIPT_NAMES.get(program, os.path.basename(program))
    return name if name in AGENTS else None
