"""Chromium restores its last session only when it starts, and only after a clean exit. A
browser the power menu killed has recorded an unclean one, so its profiles are marked as cleanly
exited before the relaunch; the session file itself survives the kill. A browser already running
with no window is asked to quit first, so the relaunch starts it."""

from __future__ import annotations

import glob
import json
import os
import re
import shlex
import socket
from typing import Any

from omarchy_last_session import config, files, hypr, log, proc, relaunch, warn

USER_DATA_DIR_FLAG = "--user-data-dir="
# Chromium links this to "<hostname>-<pid>" of the browser that has the profile open, and a
# crash leaves it behind.
SINGLETON_LOCK = "SingletonLock"
LOCK_TARGET = re.compile(r"(?P<host>.+)-(?P<pid>[0-9]+)")


def prepare_restore(cls: str, cmd: str) -> None:
    """A browser still holding the profile rewrites its Preferences itself, from what it read at its
    start, so restore writes them only once no browser holds the profile."""
    quit_hidden_browser(cls, cmd)
    if find_profile_owner(cls, cmd) is None:
        mark_clean_exit(cls, cmd)


def mark_clean_exit(cls: str, cmd: str) -> int:
    user_data_dir = find_user_data_dir(cls, cmd)
    if user_data_dir is None:
        return 0
    return sum(
        set_exit_type_normal(path) for path in glob.glob(os.path.join(user_data_dir, "*", "Preferences"))
    )


def find_user_data_dir(cls: str, cmd: str) -> str | None:
    """The --user-data-dir the window was launched with, else the default."""
    return get_user_data_dir(cls, split_command(cmd))


def split_command(cmd: str) -> list[str]:
    try:
        return shlex.split(cmd)
    except ValueError:
        return []


def get_user_data_dir(cls: str, argv: list[str]) -> str | None:
    flagged = [arg[len(USER_DATA_DIR_FLAG) :] for arg in argv if arg.startswith(USER_DATA_DIR_FLAG)]
    path = flagged[-1] if flagged else os.path.join(config.CONFIG_HOME, config.CHROMIUM_BROWSERS[cls])
    return path if os.path.isdir(path) else None


def set_exit_type_normal(path: str) -> bool:
    try:
        with files.open_regular_file(path) as f:
            prefs: dict[str, Any] = json.load(f)
        profile = prefs.setdefault("profile", {})
        if profile.get("exit_type") == "Normal":
            return False
        profile["exit_type"] = "Normal"
        # Chromium writes the file for the user alone, and the rewrite does too, whatever mode it had.
        files.replace_file(path, json.dumps(prefs, ensure_ascii=False), 0o600)
        return True
    except (OSError, ValueError, AttributeError) as e:
        warn(f"could not mark {path} as cleanly exited: {e}")
        return False


def quit_hidden_browser(cls: str, cmd: str) -> None:
    """Omarchy 4.6 keeps the default browser running with no window from login on. Running, it
    takes the launch as a new window and ignores --restore-last-session. Quit, it leaves its last
    session as it was (checked with Chromium 158, 2026-12-06), for the launch to restore."""
    if not find_hidden_browser(cls, cmd):
        return
    log(f"{cls} is running with no window; quitting it so that its launch restores its session")
    timeout = config.GRACEFUL_QUIT_TIMEOUT
    if proc.terminate(lambda: find_hidden_browser(cls, cmd), timeout):
        warn(f"{cls} did not quit in {timeout} s, so it may open a new window, not its session")


def find_hidden_browser(cls: str, cmd: str) -> set[int]:
    """The profile owner, while it has no window: one with a window of its own or of a web app is in use."""
    pid = find_profile_owner(cls, cmd)
    if pid is None or any(c.get("pid") == pid for c in hypr.query("clients")):
        return set()
    return {pid}


def find_profile_owner(cls: str, cmd: str) -> int | None:
    """The pid of the browser holding the profile `cmd` opens. The lock outlives a crash, and its
    pid can come back as any process, so it counts only while it runs this browser on this profile."""
    tokens = split_command(cmd)
    user_data_dir = get_user_data_dir(cls, tokens)
    if not tokens or user_data_dir is None:
        return None
    try:
        lock = LOCK_TARGET.fullmatch(os.readlink(os.path.join(user_data_dir, SINGLETON_LOCK)))
    except OSError:
        return None
    if lock is None or lock["host"] != socket.gethostname():
        return None
    pid = int(lock["pid"])
    argv = relaunch.unflatten_argv(proc.read_cmdline(pid) or [])
    is_same_program = bool(argv) and os.path.basename(argv[0]) == os.path.basename(tokens[0])
    return pid if is_same_program and get_user_data_dir(cls, argv) == user_data_dir else None
