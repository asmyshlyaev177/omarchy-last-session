"""Match Chromium web apps to profile directories before interpreting their URLs."""

from __future__ import annotations

import glob
import os
import re
import socket
from typing import NamedTuple

from omarchy_last_session import config, proc

USER_DATA_DIR_FLAG = "--user-data-dir="
PROFILE_FLAG = "--profile-directory="
EMAIL_FLAG = "--profile-email="
# A guest window's profile has a directory too, and named by it Chromium opens its profile picker.
GUEST_FLAG, GUEST_PROFILE = "--guest", "Guest Profile"
# Goes with a profile this plugin chose, which is not the user's choice when the next save reads it.
# Chromium takes any flag it does not know, and keeps it when it restarts itself.
CHOSEN_HERE = "--omarchy-last-session-profile"
SELECTS_PROFILE = re.compile(rf"{PROFILE_FLAG}|{EMAIL_FLAG}|({GUEST_FLAG}|{CHOSEN_HERE})$")
USER_DATA_DIR_VARIABLE = "CHROME_USER_DATA_DIR"
# What Chromium keeps open of each profile it has loaded, and of each with a browser window in it. A
# profile is unloaded with its last window (Chromium 158 and Brave, 2026-12-30).
LOADED_FILE = re.compile(r"(?P<profile>/.+/[^/]+)/(History|Sessions(_Encrypted)?/(?P<session>Session_)\d+)")
# A directory Chromium names itself, as a web app's class has it.
NUMBERED_PROFILE = re.compile(r"Profile_[0-9]+")
# Chromium links this to "<hostname>-<pid>" of the browser that has the profile open, and a
# crash leaves it behind.
SINGLETON_LOCK = "SingletonLock"
LOCK_TARGET = re.compile(r"(?P<host>.+)-(?P<pid>[0-9]+)")


class Loaded(NamedTuple):
    """The profiles a running browser has loaded, and those of them with a browser window."""

    user_data_dir: str | None
    names: set[str]
    windowed: set[str]


def read_loaded(pid: int, user_data_dirs: list[str]) -> Loaded:
    """One of user_data_dirs when the profiles are there, which can be links, else where they are."""
    matches = [m for m in map(LOADED_FILE.fullmatch, proc.list_open_files(pid)) if m]
    loaded, windowed = {m["profile"] for m in matches}, {m["profile"] for m in matches if m["session"]}
    if not loaded:
        return Loaded(None, set(), set())
    for user_data_dir in user_data_dirs:
        names = {os.path.realpath(path): os.path.basename(path) for path in list_directories(user_data_dir)}
        if loaded <= names.keys():
            return Loaded(user_data_dir, {names[path] for path in loaded}, {names[path] for path in windowed})
    roots = set(map(os.path.dirname, loaded))
    if len(roots) != 1:
        return Loaded(None, set(), set())
    return Loaded(roots.pop(), set(map(os.path.basename, loaded)), set(map(os.path.basename, windowed)))


def list_directories(parent: str) -> list[str]:
    return [os.path.dirname(path) for path in glob.glob(os.path.join(glob.escape(parent), "*", ""))]


def get_flag(profile: str) -> str:
    return GUEST_FLAG if profile == GUEST_PROFILE else PROFILE_FLAG + profile


def find_selection(argv: list[str]) -> str | None:
    """The flag that chose the profile, in the order Chromium looks for them. None without one, or
    when it was this plugin's choice."""
    if CHOSEN_HERE in argv:
        return None
    for flag in (GUEST_FLAG, PROFILE_FLAG, EMAIL_FLAG):
        found = [arg for arg in argv if (arg == flag if flag == GUEST_FLAG else arg.startswith(flag))]
        if found:
            return found[-1]
    return None


def is_launch_profile(profile: str | None, argv: list[str], pid: int) -> bool:
    """Whether the launch that argv is of was in profile, for all that can be told."""
    names = read_loaded(pid, list_user_data_dirs(argv)).names
    return len(names) == 1 or (profile is not None and PROFILE_FLAG + profile in argv)


def read_flags(argv: list[str]) -> list[str]:
    """The flags of a Chromium's command line, which takes them with one dash too, without its pages."""
    end = argv.index("--") if "--" in argv else len(argv)
    return ["--" + arg.lstrip("-") for arg in argv[1:end] if arg.startswith("-") and arg.strip("-")]


def list_user_data_dirs(argv: list[str], cls: str = "") -> list[str]:
    """The one argv names, else the default of the browser with that class, or of every one."""
    flagged = [arg[len(USER_DATA_DIR_FLAG) :] for arg in argv if arg.startswith(USER_DATA_DIR_FLAG)]
    browsers = config.CHROMIUM_BROWSERS
    defaults = [browsers[cls]] if cls in browsers else sorted(set(browsers.values()))
    return flagged[-1:] or [os.path.join(config.CONFIG_HOME, path) for path in defaults]


def rejoin_values(argv: list[str]) -> list[str]:
    """argv split from the one string that a browser leaves in /proc after it restarted itself: with no
    quotes left, `--profile-directory=Profile 2` became a profile and a page."""
    argv = rejoin_directories(argv, ["/"])
    return rejoin_directories(argv, list_user_data_dirs(argv))


def rejoin_directories(argv: list[str], roots: list[str]) -> list[str]:
    joined: list[str] = []
    while argv:
        end = next((i for i, arg in enumerate(argv) if i and arg.startswith("-")), len(argv))
        size = next((n for n in range(end, 1, -1) if names_directory(" ".join(argv[:n]), roots)), 1)
        joined.append(" ".join(argv[:size]))
        argv = argv[size:]
    return joined


def names_directory(arg: str, roots: list[str]) -> bool:
    flag, _, value = arg.partition("=")
    is_flag = flag.startswith("-") and value != ""
    return is_flag and any(os.path.isdir(os.path.join(root, value)) for root in roots)


def read_lock_pid(user_data_dir: str) -> int | None:
    try:
        lock = LOCK_TARGET.fullmatch(os.readlink(os.path.join(user_data_dir, SINGLETON_LOCK)))
    except OSError:
        return None
    return int(lock["pid"]) if lock and lock["host"] == socket.gethostname() else None


def is_name(name: object) -> bool:
    return isinstance(name, str) and name not in ("", ".", "..") and "/" not in name and "\0" not in name


def resolve(cls: str, match: re.Match[str], argv: list[str], pid: int) -> tuple[str, str | None]:
    """A hyphen can belong to the URL or to the profile. Match the whole suffix first."""
    name = match["profile"]
    if not is_name(name):
        return cls, None
    body = match.groupdict().get("name") or ""
    if name == "Default" and "-" not in body.partition("__")[2]:
        return cls, name
    explicit = [arg[len(PROFILE_FLAG) :] for arg in argv if arg.startswith(PROFILE_FLAG)][-1:]
    found = read_loaded(pid, list_user_data_dirs(argv)).names or list_profiles(argv, pid) | set(
        filter(is_name, explicit)
    )
    # Never shorten the host or the installed app ID.
    tail = body.partition("__")[2] + "-" + name
    fitting = [
        (directory, directory.replace(" ", "_"))
        for directory in found
        if tail.endswith("-" + directory.replace(" ", "_"))
    ]
    # Of several that fit, only the one it was started with can be told from the others.
    is_ambiguous = len(fitting) > 1
    if is_ambiguous:
        fitting = [(directory, suffix) for directory, suffix in fitting if directory in explicit]
    if len(fitting) == 1:
        directory, suffix = fitting[0]
        return cls[: -len(suffix)] + "Default", directory
    if NUMBERED_PROFILE.fullmatch(name) and not is_ambiguous:
        return cls, name.replace("_", " ")
    return cls, name if name == "Default" else None


def list_profiles(argv: list[str], pid: int) -> set[str]:
    """The directories where one of pid's profiles can be, when what it has loaded cannot be read."""
    roots = list_user_data_dirs(argv)
    roots = [root for root in roots if read_lock_pid(root) == pid] or roots
    return {os.path.basename(path) for root in roots for path in list_directories(root)}
