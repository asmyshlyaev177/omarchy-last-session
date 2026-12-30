"""The plugin's own files, which nobody else may read."""

from __future__ import annotations

import fcntl
import os
import stat
import tempfile
from typing import TextIO

from omarchy_last_session import config, files

# How Python hands over a path that is not UTF-8, which a launch file has to hold.
PATH_ERRORS = "surrogateescape"


# A snapshot holds every window's command line and title, so the directory and
# its files stay this user's alone whatever the umask, and no symlink in the
# state directory's place is followed.
def ensure_private_state_dir() -> None:
    """Creates the directory 0700, repairing one an older version left open.
    A symlink or another user's directory is refused."""
    os.makedirs(config.STATE_DIR, mode=0o700, exist_ok=True)
    st = os.lstat(config.STATE_DIR)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
        raise PermissionError(f"{config.STATE_DIR} is not a directory owned by this user")
    if st.st_mode & 0o077:
        os.chmod(config.STATE_DIR, 0o700)


def write_private(path: str, text: str) -> None:
    """Replaces a state file atomically with one of mode 0600."""
    ensure_private_state_dir()
    files.replace_file(path, text, 0o600)


def create_private(prefix: str, suffix: str, text: str) -> str:
    """A new state file of mode 0600, under a name mkstemp makes that no other run holds."""
    ensure_private_state_dir()
    fd, path = tempfile.mkstemp(dir=config.STATE_DIR, prefix=prefix, suffix=suffix)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors=PATH_ERRORS) as f:
            f.write(text)
    except BaseException:
        os.unlink(path)
        raise
    return path


def lock_private(path: str) -> int:
    """The descriptor holding an exclusive flock on a state file, waiting while another process
    holds it. Closing it drops the lock, and so does its holder exiting, however it exits."""
    return flock_private(path, fcntl.LOCK_EX)


def try_lock_private(path: str) -> int | None:
    """As lock_private, but None at once while another process holds the lock."""
    try:
        return flock_private(path, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return None


def flock_private(path: str, operation: int) -> int:
    ensure_private_state_dir()
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, operation)
    except BaseException:
        os.close(fd)
        raise
    return fd


def open_private(path: str, errors: str = "strict") -> TextIO:
    """Opens a state file for reading, repairing one left readable by others."""
    ensure_private_state_dir()
    f = files.open_regular_file(path, errors)
    if os.fstat(f.fileno()).st_mode & 0o077:
        os.fchmod(f.fileno(), 0o600)
    return f
