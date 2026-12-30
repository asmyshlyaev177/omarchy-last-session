"""Chromium restores its last session only when it starts, and only after a clean exit. A
browser the power menu killed has recorded an unclean one, so its profiles are marked as cleanly
exited before the relaunch; the session file itself survives the kill. A browser already running
with no window is asked to quit first, so the relaunch starts it."""

from __future__ import annotations

import glob
import json
import os
import shlex
from typing import Any

from omarchy_last_session import config, files, hypr, log, proc, profiles, relaunch, warn
from omarchy_last_session.profiles import PROFILE_FLAG, USER_DATA_DIR_FLAG, read_lock_pid
from omarchy_last_session.profiles import SINGLETON_LOCK as SINGLETON_LOCK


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
    paths = glob.glob(os.path.join(glob.escape(user_data_dir), "*", "Preferences"))
    return sum(map(set_exit_type_normal, paths))


def find_user_data_dir(cls: str, cmd: str) -> str | None:
    """The --user-data-dir the window was launched with, else the default."""
    return get_user_data_dir(cls, split_command(cmd))


def name_profile(cls: str, cmd: str, pid: int) -> str | None:
    """The command with the profile the window belongs to. Without it a browser of several profiles
    can open its profile picker: no tabs come back, and the picker takes the window's place. None for
    a web app whose profile cannot be told, since its page would open under another account."""
    argv = split_command(cmd)
    web_app = relaunch.match_web_app(cls)
    if not argv or not (web_app or cls in config.CHROMIUM_BROWSERS):
        return cmd
    named = name_user_data_dir(cls, argv, pid)
    if web_app:
        profile = profiles.resolve(cls, web_app, named, pid)[1]
        if profile is None:
            return None
        flags = [PROFILE_FLAG + profile]
    else:
        flags = find_profile_flags(cls, named, pid)
    if flags:
        named = [arg for arg in named if not profiles.SELECTS_PROFILE.match(arg)] + flags
    # Unchanged, it keeps what quotes a desktop entry has.
    return cmd if named == argv else shlex.join(named)


def name_user_data_dir(cls: str, argv: list[str], pid: int) -> list[str]:
    """argv with the directory the browser uses, when a variable that the next login may not have told
    it."""
    has_variable = profiles.USER_DATA_DIR_VARIABLE in proc.read_environ(pid)
    usual = profiles.list_user_data_dirs(argv, cls)
    used = profiles.read_loaded(pid, usual).user_data_dir
    if used is None or (used in usual and not has_variable):
        return argv
    return [arg for arg in argv if not arg.startswith(USER_DATA_DIR_FLAG)] + [USER_DATA_DIR_FLAG + used]


def find_profile_flags(cls: str, argv: list[str], pid: int) -> list[str]:
    """What opens the profile of a browser window, or nothing when argv is to stay. Nothing outside the
    browser tells whose a window is unless only one profile is loaded, and Local State can be that of the
    run before. So what the user selected is kept while it is loaded, or the page they opened there came
    up under another account (marketplace review of 58b6542)."""
    loaded = profiles.read_loaded(pid, profiles.list_user_data_dirs(argv, cls))
    selected = profiles.find_selection(argv)
    is_open = selected in {profiles.get_flag(name) for name in loaded.names}
    is_unknown = not loaded.names or (selected or "").startswith(profiles.EMAIL_FLAG)
    if selected and (is_open or is_unknown) and len(loaded.names) != 1:
        return []
    profile = find_only(loaded.names) or find_only(loaded.windowed)
    if profile is None:
        last = find_open_profile(get_user_data_dir(cls, argv))
        profile = last if not loaded.names or last in loaded.names else None
    if profile is None:
        return []
    flag = profiles.get_flag(profile)
    return [flag] if flag == selected else [flag, profiles.CHOSEN_HERE]


def find_only(names: set[str]) -> str | None:
    return next(iter(names)) if len(names) == 1 else None


def find_open_profile(user_data_dir: str | None) -> str | None:
    """The profile with windows open, from the browser's Local State, which it writes some seconds
    late. With several open, the one used last."""
    if user_data_dir is None:
        return None
    try:
        with files.open_regular_file(os.path.join(user_data_dir, "Local State")) as f:
            state: dict[str, Any] = files.parse_json(f.read())["profile"]
        opened: list[Any] = state.get("last_active_profiles") or []
        last: Any = state.get("last_used")
        profile: Any = last if last in opened or not opened else opened[0]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    # It becomes an argument, and names a directory right under this one.
    return (
        profile if profiles.is_name(profile) and os.path.isdir(os.path.join(user_data_dir, profile)) else None
    )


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
            prefs: dict[str, Any] = files.parse_json(f.read())
        profile = prefs.setdefault("profile", {})
        if profile.get("exit_type") == "Normal":
            return False
        profile["exit_type"] = "Normal"
        # Chromium writes the file for the user alone, and the rewrite does too, whatever mode it had.
        files.replace_file(path, json.dumps(prefs, ensure_ascii=False), 0o600)
        return True
    except (OSError, ValueError, AttributeError, RecursionError) as e:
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
    pid = read_lock_pid(user_data_dir)
    if pid is None:
        return None
    argv = relaunch.unflatten_argv(proc.read_cmdline(pid) or [])
    is_same_program = bool(argv) and os.path.basename(argv[0]) == os.path.basename(tokens[0])
    return pid if is_same_program and get_user_data_dir(cls, argv) == user_data_dir else None
