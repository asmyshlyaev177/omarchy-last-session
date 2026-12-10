"""Resume the conversation in an Omarchy agent terminal."""

from __future__ import annotations

import os
import re
import shlex

from omarchy_last_session import proc

TITLE_SCRIPT = 'printf "\\033]2;%s\\007" "$1"; shift; exec "$@"'
NATIVE_CODEX = "/usr/lib/openai-codex/bin/codex"
CODEX_THREAD = re.compile(r"([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.lock")
# These are the harnesses that implement Omarchy's --continue.
RESUMABLE = {"agy", "claude", "codex", "kilo", "opencode", "pi"}
SESSION_FLAGS = {
    "agy": "--conversation",
    "claude": "--resume",
    "kilo": "--session",
    "opencode": "--session",
    "pi": "--session",
}


def resume_command(command: str, pid: int | None = None) -> str:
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
    agent = os.path.basename(argv[agent_start])
    if agent not in RESUMABLE or argv[agent_start] not in {agent, NATIVE_CODEX}:
        return command
    args = argv[agent_start + 1 :]
    if agent == "codex":
        session = codex_thread(pid) or option_value(args, "resume")
        binary = NATIVE_CODEX if os.access(NATIVE_CODEX, os.X_OK) else agent
        # The account wrapper is bypassed only when Omarchy already provided
        # an explicit home (including its explicit selection of Main).
        if not any(a.startswith("OMARCHY_AGENT_CODEX_HOME=") for a in argv[start:agent_start]):
            binary = agent
        # Keep Omarchy's approval policy and the account chosen for the window.
        resume = [binary, "--approve-for-me", "resume", session or "--last"]
    else:
        session = option_value(args, SESSION_FLAGS[agent])
        resume = ["omarchy-agent", "--inline", "--agent", agent]
        if session:
            resume += ["--session", session]
        else:
            resume.append("--continue")
        for arg in argv[start:agent_start]:
            if arg.startswith(f"OMARCHY_AGENT_{agent.upper()}_HOME="):
                resume.append("--account-home=" + arg.split("=", 1)[1])
    return shlex.join(argv[:agent_start] + resume)


def option_value(args: list[str], option: str) -> str | None:
    for flag, value in zip(args, args[1:]):
        if flag == "--":
            break
        if flag == option and not value.startswith("-"):
            return value
    return None


def codex_thread(terminal_pid: int | None) -> str | None:
    """Use the terminal's Codex writer lock when it identifies one conversation."""
    if terminal_pid is None:
        return None
    threads: set[str] = set()
    for child in proc.list_children(terminal_pid):
        if proc.read_comm(child) != "codex":
            continue
        directory = f"{proc.PROC_ROOT}/{child}/fd"
        try:
            names = os.listdir(directory)
        except OSError:
            continue
        for name in names:
            try:
                target = os.readlink(f"{directory}/{name}")
            except OSError:
                continue
            if os.path.basename(os.path.dirname(target)) == "thread-writer-locks":
                match = CODEX_THREAD.fullmatch(os.path.basename(target))
                if match:
                    threads.add(match[1])
    return next(iter(threads)) if len(threads) == 1 else None
