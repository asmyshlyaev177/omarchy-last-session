"""The snapshot: what is open now, written to the state directory."""

from __future__ import annotations

import fcntl
import glob
import hashlib
import json
import os
import re
import shlex
import stat
import tempfile
import time
from typing import Any, NamedTuple, Optional, TextIO, TypedDict, cast

from omarchy_last_session import chromium, config, files, hypr, kitty, log, proc, relaunch, warn

# How Python hands over a path that is not UTF-8, which a launch file has to hold.
PATH_ERRORS = "surrogateescape"

# "class" is a keyword, so the functional form. Every key here has been written
# since the first release.
_SavedWindowKeys = TypedDict(
    "_SavedWindowKeys",
    {
        "class": str,
        "title": str,
        "workspace": hypr.Workspace,
        "at": list[int],
        "size": list[int],
        "floating": bool,
        "pinned": bool,
        "fullscreen": int,
        "monitor": int,
        "monitor_name": str,
        "monitor_at": list[int],
        "cmd": str,
        "spawn": bool,
        "group": Optional[int],
    },
)


class SavedWindow(_SavedWindowKeys, total=False):
    # Written since 2026-09-26, so a snapshot saved before then has none.
    restarted_electron: bool
    workspace_shown: bool
    # Written since 2026-10-17, and only for a window in a group.
    group_position: int
    shown_in_group: bool
    scrolling_column: int
    scrolling_row: int
    scrolling_width: float
    scrolling_last: bool


# The checks of what may be replayed (relaunch, proc.is_host_process) the saver applied. Raised
# whenever they tighten, since a command saved under weaker ones may come from a sandboxed window.
REPLAY_CHECKS = 5


class Snapshot(TypedDict, total=False):
    saved_at: float
    replay_checks: int
    windows: list[SavedWindow]
    restarted: list[SavedWindow]


class GroupSeat(NamedTuple):
    group: int
    position: int
    shown: bool


def save_session() -> int:
    windows = snapshot_windows()
    write_session(windows)
    # Only now: had the write failed, the last snapshot would still need them.
    drop_unused_kitty_sessions(windows)
    return len(windows)


class SaveScheduler:
    """When the daemon writes: at once when windows appear or move, only after
    SETTLE_DELAY of quiet when they vanish, and every SAVE_INTERVAL regardless,
    since titles and floating geometry change without a window event."""

    def __init__(self) -> None:
        self.saved: hypr.Layout | None = None
        self.saved_at = 0.0
        self.current: hypr.Layout | None = None
        self.still_since = 0.0

    def is_due(self, layout: hypr.Layout, now: float) -> bool:
        if layout != self.current:
            self.current, self.still_since = layout, now
        if self.saved is None:
            return True
        only_vanished = set(layout) < set(self.saved)
        if layout != self.saved and not only_vanished:
            return True
        if now - self.still_since < config.SETTLE_DELAY:
            return False
        return layout != self.saved or now - self.saved_at >= config.SAVE_INTERVAL

    def mark_saved(self, now: float) -> None:
        self.saved, self.saved_at = self.current, now

    def seconds_until_recheck(self, now: float) -> float:
        """How long the daemon may sleep if nothing happens."""
        # While windows settle nothing can be saved, so the periodic deadline, which a
        # shutdown guard can leave long past, does not count.
        if self.current != self.saved:
            return max(0.0, self.still_since + config.SETTLE_DELAY - now)
        return max(0.0, self.saved_at + config.SAVE_INTERVAL - now)


# What an app can cause with something no code here expected. One window must not keep the others
# from being saved. Not OSError: that can be Hyprland's or the disk's, and then nothing is saved.
UNREADABLE = (ArithmeticError, AttributeError, LookupError, RecursionError, TypeError, ValueError)

# Addresses of the windows the last snapshot could not save. The daemon saves every minute,
# so each is named in the log once, until it closes or can be saved.
_unsaved_named: set[str] = set()


def snapshot_windows() -> list[SavedWindow]:
    clients = list(hypr.get_managed_clients().values())
    seats = find_group_seats(clients)
    scrolling = hypr.get_scrolling_seats() if any(not c.get("floating") for c in clients) else {}
    layout = hypr.get_monitor_layout()
    sessions = read_kitty_sessions(clients)
    # A failed snapshot must leave the previous generation of each pane file intact.
    paths = {
        pid: os.path.join(
            config.STATE_DIR, f"kitty-{pid}-{hashlib.sha256(text.encode()).hexdigest()}.session"
        )
        for pid, text in sessions.items()
    }
    roots = relaunch.find_window_roots(clients)
    windows: list[SavedWindow] = []
    launched: set[int] = set()
    unsaved: set[str] = set()
    for client in clients:
        pid = client.get("pid", -1)
        if pid <= 0:
            continue
        reason = "no replayable launcher"
        session_file = paths.get(pid)
        restarted = False
        try:
            cmd = build_saved_command(client, session_file, roots.get(client.get("address", "")))
            if not cmd and client["class"] in config.RESTARTED_ELECTRON:
                cmd = relaunch.restarted_electron(pid, client["class"])
                restarted = bool(cmd)
        except UNREADABLE as e:
            # Its type alone: the message can quote the command line.
            cmd, reason = None, f"{type(e).__name__} while reading it"
        if not cmd:
            address = client.get("address", "")
            unsaved.add(address)
            if address not in _unsaved_named:
                workspace = hypr.format_workspace_selector(client["workspace"])
                log(f"could not save {client['class']} on workspace {workspace}: {reason}")
            continue
        once = does_launch_once(client, pid in sessions)
        spawn = pid not in launched or not once
        # Only a launch that brings back the whole process counts for it: a web
        # app window shares its browser's process, and listed first it must not
        # leave the browser unlaunched.
        if once:
            launched.add(pid)
        entry = build_window_entry(client, cmd, spawn, seats.get(client.get("address", "")), layout)
        if restarted:
            entry["restarted_electron"] = True
        scrolling_seat = scrolling.get(client.get("address", ""))
        if (
            scrolling_seat is not None
            and not client.get("floating")
            and scrolling_seat.monitor == client.get("monitor")
            and scrolling_seat.workspace == hypr.format_workspace_selector(client["workspace"])
        ):
            # The seat and geometry came from the same compositor request.
            entry["at"] = list(scrolling_seat.at)
            entry["size"] = list(scrolling_seat.size)
            entry["scrolling_column"] = scrolling_seat.column
            entry["scrolling_row"] = scrolling_seat.row
            entry["scrolling_width"] = scrolling_seat.width
            entry["scrolling_last"] = scrolling_seat.last
        windows.append(entry)
    # Before anything is written: the last snapshot, if it is kept, names the kitty files there now.
    proc.require_compositor()
    write_kitty_sessions({paths[pid]: text for pid, text in sessions.items()})
    _unsaved_named.clear()
    _unsaved_named.update(unsaved)
    return windows


def build_saved_command(
    client: hypr.Client, session_file: str | None, window_root: int | None = None
) -> str | None:
    cmd = relaunch.build_relaunch_command(client, session_file, window_root)
    if not cmd or not proc.is_host_process(client["pid"]):
        return cmd
    return chromium.name_profile(client["class"], cmd, client["pid"])


def does_launch_once(client: hypr.Client, has_session_file: bool) -> bool:
    """Whether one launch of this process serves all of its windows. A kitty
    session file holds every OS window of its instance, so it counts."""
    return has_session_file or client["class"] in config.SINGLE_INSTANCE_CLASSES


def read_kitty_sessions(clients: list[hypr.Client]) -> dict[int, str]:
    """pid -> session text, for each kitty that describes itself."""
    texts: dict[int, str] = {}
    # A kitty taken out of [terminals] is relaunched like any other window.
    known = config.KITTY_CLASS in config.TERMINALS
    pids = sorted(
        {c["pid"] for c in clients if known and c.get("class") == config.KITTY_CLASS and c.get("pid")}
    )
    # A sandboxed process can claim kitty's class and hand over a socket of its own.
    for pid in filter(proc.is_host_process, pids):
        try:
            text = kitty.build_session_text(pid)
        except UNREADABLE as e:
            warn(f"could not read the tabs of kitty {pid}: {type(e).__name__}")
            continue
        if text:
            texts[pid] = text
    return texts


def write_kitty_sessions(texts: dict[str, str]) -> None:
    """One file for each."""
    for path, text in texts.items():
        write_private(path, text)


def drop_unused_kitty_sessions(windows: list[SavedWindow]) -> None:
    """The files of instances that are gone, which no saved window's command names."""
    for path in glob.glob(os.path.join(glob.escape(config.STATE_DIR), "kitty-*.session")):
        if not re.fullmatch(r"kitty-[0-9]+(?:-[a-f0-9]{64})?\.session", os.path.basename(path)):
            continue
        if not any(shlex.quote(path) in window["cmd"] for window in windows):
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            except OSError as e:
                warn(f"could not remove old kitty session: {e}")


def build_window_entry(
    client: hypr.Client, cmd: str, spawn: bool, seat: GroupSeat | None, layout: dict[int, hypr.MonitorPlace]
) -> SavedWindow:
    monitor = layout.get(client.get("monitor", -1), hypr.MonitorPlace("", [0, 0], None))
    entry: SavedWindow = {
        "class": client["class"],
        "title": client.get("title", ""),
        # Only what names it: Hyprland 0.57 adds the workspace's address and type, which
        # a reboot makes meaningless. The defaults are format_workspace_selector's own.
        "workspace": {"id": client["workspace"].get("id", 0), "name": client["workspace"].get("name", "")},
        "at": client["at"],
        "size": client["size"],
        "floating": client.get("floating", False),
        "pinned": client.get("pinned", False),
        "fullscreen": client.get("fullscreen", 0),
        "monitor": client.get("monitor", 0),
        "monitor_name": monitor.name,
        "monitor_at": monitor.at,
        "workspace_shown": client["workspace"].get("id") == monitor.shown_workspace,
        "cmd": cmd,
        "spawn": spawn,
        "group": None if seat is None else seat.group,
    }
    if seat is not None:
        entry["group_position"] = seat.position
        entry["shown_in_group"] = seat.shown
    return entry


def find_group_seats(clients: list[hypr.Client]) -> dict[str, GroupSeat]:
    """address -> a stable id per Hyprland group of two or more, the window's tab in it,
    and whether it is the tab shown. Every member lists its group in tab order."""
    grouped = [c for c in clients if len(c.get("grouped") or []) >= 2 and c["address"] in c["grouped"]]
    shown = hypr.get_shown_tabs() if grouped else set[str]()
    ids: dict[tuple[str, ...], int] = {}
    seats: dict[str, GroupSeat] = {}
    for client in grouped:
        members, address = client["grouped"], client["address"]
        group = ids.setdefault(tuple(sorted(members)), len(ids))
        seats[address] = GroupSeat(group, members.index(address), address in shown)
    return seats


def write_session(windows: list[SavedWindow]) -> None:
    # Older versions accept newer replay stamps. Keep opt-ins out of their launch list.
    snapshot: Snapshot = {
        "saved_at": time.time(),
        "replay_checks": REPLAY_CHECKS,
        "windows": [w for w in windows if not w.get("restarted_electron")],
        "restarted": [w for w in windows if w.get("restarted_electron")],
    }
    write_private(config.SESSION_FILE, json.dumps(snapshot, indent=2))


def keep_restore_copy() -> None:
    """Keeps what restore is about to use, which the daemon soon overwrites."""
    try:
        copy_session_to(config.LAST_RESTORE_FILE)
    except OSError as e:
        warn(f"could not keep a copy of the restored session: {e}")


def copy_session_to(path: str) -> None:
    with open_private(config.SESSION_FILE) as f:
        write_private(path, f.read())


def load_session() -> list[SavedWindow]:
    """The saved windows still worth restoring; empty without a usable snapshot."""
    try:
        with open_private(config.SESSION_FILE) as f:
            raw: object = files.parse_json(f.read())
            if not isinstance(raw, dict):
                raise ValueError("expected a snapshot object")
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as e:
        warn(f"could not read {config.SESSION_FILE}: {e}")
        return []
    snapshot = cast("dict[str, object]", raw)
    if not is_saved_under_current_checks(snapshot):
        warn(
            f"{config.SESSION_FILE} was saved before this version's checks of what may be replayed,"
            " so it is not restored; the next save replaces it"
        )
        return []
    windows: list[SavedWindow] = []
    for restarted, entries in ((False, snapshot.get("windows", [])), (True, snapshot.get("restarted", []))):
        if not isinstance(entries, list):
            warn("ignoring malformed window list")
            continue
        for window in cast("list[SavedWindow]", entries):
            if not valid_window(window) or window.get("restarted_electron", False) is not restarted:
                warn("ignoring malformed saved window")
                continue
            if restarted and relaunch.trusted_electron(window["class"]) != window["cmd"]:
                continue
            if window["class"] not in config.EXCLUDE_CLASSES:
                windows.append(window)
    return windows


def valid_window(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    w = cast("dict[str, Any]", value)
    try:
        if not isinstance(w["workspace"], dict):
            return False
        ws = cast("dict[str, object]", w["workspace"])
        name = ws.get("name", "")
        if type(ws.get("id")) is not int or not isinstance(name, str) or "\0" in name:
            return False
        name.encode()
        for key in ("class", "cmd", "title", "monitor_name"):
            text = w[key] if key in ("class", "cmd") else w.get(key, "")
            if not isinstance(text, str) or "\0" in text:
                return False
            text.encode("utf-8", PATH_ERRORS if key == "cmd" else "strict")
        if not w["class"] or not shlex.split(w["cmd"]):
            return False
        for key in ("at", "size", "monitor_at"):
            pair = w.get(key, [0, 0]) if key == "monitor_at" else w[key]
            if not isinstance(pair, list):
                return False
            coords = cast("list[object]", pair)
            if len(coords) != 2 or not all(type(n) is int and abs(n) < 2**32 for n in coords):
                return False
        return (
            all(type(w[key]) is bool for key in ("floating", "pinned", "spawn"))
            and all(type(w.get(key, 0)) is int for key in ("fullscreen", "group_position", "monitor"))
            and (w.get("group") is None or type(w["group"]) is int)
        )
    except (KeyError, ValueError):
        return False


def is_saved_under_current_checks(snapshot: dict[str, object]) -> bool:
    stamp = snapshot.get("replay_checks")
    # Not isinstance: JSON's true is a bool, which Python counts as an int.
    return type(stamp) is int and stamp >= REPLAY_CHECKS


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


def quit_session_keeping_apps(timeout: float = config.GRACEFUL_QUIT_TIMEOUT) -> set[int]:
    """SIGTERM them so they write their session out, rather than let the power
    menu close their windows. Returns the pids still alive at the timeout."""
    return proc.terminate(find_session_keeping_apps, timeout)


def find_session_keeping_apps() -> set[int]:
    return {
        c["pid"]
        for c in hypr.query("clients")
        if c.get("class") in config.SESSION_KEEPING_CLASSES and c.get("pid", -1) > 0
    }
