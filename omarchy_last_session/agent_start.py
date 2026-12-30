"""Becomes an agent again exactly as it ran when it was saved, or says why it does not."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from typing import NamedTuple, NoReturn

from omarchy_last_session import agent_environment, agent_options, config

COMMAND = "agent"
SYSTEM_PYTHON = "/usr/bin/python3"
# What follows when the agent is not started: a window of its own would close, and a shell waits
# behind one that was typed.
OPEN_SHELL, EXIT = "or-shell", "or-exit"
# Omarchy's provider name for a model served on this machine.
LOCAL_PROVIDER = "omarchy-local"
# One second and more goes to a slow ~/.bashrc, and one that waits for a key would wait for ever.
SHELL_TIMEOUT = 10


class Agent(NamedTuple):
    name: str
    directory: str
    settings: list[str]
    # What has to be there: several agents start without it, or make a new one with the defaults.
    paths: list[str]
    # The file that runs, its name on the command line, and its arguments.
    program: list[str]


def build_command(agent: Agent, otherwise: str) -> list[str]:
    """-I, so nothing in the login's environment changes what checks it. The system's Python, since an
    update can move another one before the next login."""
    python = SYSTEM_PYTHON if os.access(SYSTEM_PYTHON, os.X_OK) else sys.executable
    command = [python, "-I", config.LAUNCHER, COMMAND, otherwise]
    paths = [f"@{path}" for path in agent.paths]
    return [*command, agent.name, agent.directory, *agent.settings, *paths, "--", *agent.program]


def with_shell(command: list[str]) -> list[str]:
    return [*command[:4], OPEN_SHELL, *command[5:]] if is_command(command) else command


def is_command(argv: list[str]) -> bool:
    if [os.path.basename(arg) for arg in argv[2:4]] != [os.path.basename(config.LAUNCHER), COMMAND]:
        return False
    try:
        parse(argv[4:])
    except ValueError:
        return False
    return True


def parse(args: list[str]) -> tuple[str, Agent]:
    """ValueError for one that build_command did not make, which starts nothing."""
    end = args.index("--")
    otherwise, name, directory, *saved = args[:end]
    if name not in agent_environment.OWN or len(args) < end + 3:
        raise ValueError(f"no agent to start: {name}")
    settings = [arg for arg in saved if not arg.startswith("@")]
    paths = [arg[1:] for arg in saved if arg.startswith("@")]
    return otherwise, Agent(name, directory, settings, paths, args[end + 1 :])


def run(args: list[str]) -> int:
    try:
        otherwise, agent = parse(args)
    except ValueError:
        print("this agent was saved in a way that cannot be read", file=sys.stderr)
        return 1
    # Python ignores both, and the agent and every shell it starts would too.
    for ignored in (signal.SIGPIPE, signal.SIGXFSZ):
        signal.signal(ignored, signal.SIG_DFL)
    try:
        become(agent)
    except OSError as e:
        reason = f"{e.filename}: {e.strerror}" if e.filename else str(e)
    except agent_environment.ChangedError as e:
        reason = str(e)
    print(f"{agent.name} is not started: {reason}", file=sys.stderr)
    if otherwise == OPEN_SHELL:
        shell = os.environ.get("SHELL") or "sh"
        os.execvp(shell, [shell])
    return 1


def become(agent: Agent) -> NoReturn:
    """Raises instead of starting it with anything that differs."""
    os.chdir(agent.directory)
    environ = agent_environment.apply_settings(agent.name, agent.settings, os.environ, read_shell_environment)
    if not is_same_directory(environ.get("PWD", ""), agent.directory):
        environ["PWD"] = agent.directory
    gone = [path for path in agent.paths if not os.path.exists(path)]
    if gone:
        raise agent_environment.ChangedError(f"{gone[0]} is gone")
    file, shown, *args = agent.program
    if agent.name == "pi" and agent_options.get_value(args, "--provider") == LOCAL_PROVIDER:
        start_local_model(agent_options.get_value(args, "--model") or "", environ)
    os.execve(file, [shown, *args], environ)


def is_same_directory(path: str, other: str) -> bool:
    try:
        return os.path.samefile(path, other)
    except OSError:
        return False


def read_shell_environment() -> dict[str, str]:
    """What the user's shell sets for the programs typed in it. In a session of its own, so it does
    not take the terminal."""
    shell = os.environ.get("SHELL") or "sh"
    try:
        done = subprocess.run(
            [shell, "-i", "-c", "printf '\\0'; env -0"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=SHELL_TIMEOUT,
            start_new_session=True,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    entries = (os.fsdecode(entry).partition("=") for entry in done.stdout.split(b"\0"))
    return {name: value for name, _, value in entries}


def start_local_model(model: str, environ: dict[str, str]) -> None:
    """As Omarchy's launcher does before it opens pi. It is not used itself, since it gives an agent
    the permissions, the account and the directory of its own choice."""
    for command in (["omarchy-models-warmup", model], ["omarchy-models", "overlay", "pi", model]):
        if subprocess.run(
            command, env=environ, stdout=None if "warmup" in command[0] else subprocess.DEVNULL
        ).returncode:
            raise agent_environment.ChangedError(f"its model {model} does not run")
