"""Match Chromium web apps to profile directories before interpreting their URLs."""

from __future__ import annotations

import glob
import os
import re
import socket

from omarchy_last_session import config

USER_DATA_DIR_FLAG = "--user-data-dir="
PROFILE_FLAG = "--profile-directory="
# A directory Chromium names itself, as a web app's class has it.
NUMBERED_PROFILE = re.compile(r"Profile_[0-9]+")
# Chromium links this to "<hostname>-<pid>" of the browser that has the profile open, and a
# crash leaves it behind.
SINGLETON_LOCK = "SingletonLock"
LOCK_TARGET = re.compile(r"(?P<host>.+)-(?P<pid>[0-9]+)")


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
    flagged = [arg[len(USER_DATA_DIR_FLAG) :] for arg in argv if arg.startswith(USER_DATA_DIR_FLAG)]
    roots = flagged[-1:] or list(
        {os.path.join(config.CONFIG_HOME, path) for path in config.CHROMIUM_BROWSERS.values()}
    )
    roots = [root for root in roots if read_lock_pid(root) == pid] or roots
    found = {
        os.path.basename(os.path.dirname(path))
        for root in roots
        for path in glob.glob(os.path.join(glob.escape(root), "*", ""))
    }
    explicit = [arg[len(PROFILE_FLAG) :] for arg in argv if arg.startswith(PROFILE_FLAG)]
    if explicit and is_name(explicit[-1]):
        found.add(explicit[-1])
    # Never shorten the host or the installed app ID.
    tail = body.partition("__")[2] + "-" + name
    fitting = [
        (directory, directory.replace(" ", "_"))
        for directory in found
        if tail.endswith("-" + directory.replace(" ", "_"))
    ]
    # On ambiguity keep the original flag and use it only to locate the URL boundary.
    if len(fitting) > 1 and explicit:
        for directory, suffix in fitting:
            if directory == explicit[-1]:
                return cls[: -len(suffix)] + "Default", None
    if len(fitting) == 1:
        directory, suffix = fitting[0]
        return cls[: -len(suffix)] + "Default", directory
    if fitting:
        return cls, None
    if NUMBERED_PROFILE.fullmatch(name):
        return cls, name.replace("_", " ")
    return cls, name if name == "Default" else None
