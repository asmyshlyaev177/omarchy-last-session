"""Resume the conversation in an Omarchy agent terminal."""

from __future__ import annotations

import glob
import os
import re
import shlex

from omarchy_last_session import hypr, proc

TITLE_SCRIPT = 'printf "\\033]2;%s\\007" "$1"; shift; exec "$@"'
NATIVE_CODEX = "/usr/lib/openai-codex/bin/codex"
CODEX_THREAD = re.compile(rf"({hypr.CODEX_UUID})\.lock")
# Harnesses with exact session selection in the Omarchy launcher.
RESUMABLE = {"agy", "claude", "codex", "kilo", "opencode", "pi"}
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
        return shlex.join(
            argv[: agent_start + 2] + [arg for arg in argv[agent_start + 2 :] if arg != "--continue"]
        )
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
    else:
        session = option_value(args, SESSION_FLAGS[agent])
        resume = ["omarchy-agent", "--inline", "--agent", agent]
        if session:
            resume += ["--session", session]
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
