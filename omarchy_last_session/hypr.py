"""The compositor: hyprctl requests, Lua encoding, and views of its state."""

from __future__ import annotations

import json
import math
import os
import re
import select
import socket
import subprocess
import time
from collections.abc import Mapping
from typing import Any, Literal, NamedTuple, TypedDict, Union, cast, overload

from omarchy_last_session import config, warn

# Events that can move a window, or add or remove one. A title event fires
# several times a second on a page with a live ticker, so titles are left to
# the periodic save.
PLACEMENT_EVENTS = frozenset(
    (
        b"openwindow",
        b"closewindow",
        b"movewindow",
        b"movewindowv2",
        b"changefloatingmode",
        b"fullscreen",
        b"pin",
        b"togglegroup",
        b"moveintogroup",
        b"moveoutofgroup",
        b"moveworkspace",
        b"moveworkspacev2",
        b"monitoradded",
        b"monitoraddedv2",
        b"monitorremoved",
    )
)


class Workspace(TypedDict, total=False):
    id: int
    name: str


# `hyprctl workspaces` also names the monitor each one is on.
class ListedWorkspace(Workspace, total=False):
    monitor: str
    tiledLayout: str


class Monitor(TypedDict, total=False):
    id: int
    name: str
    x: int
    y: int
    focused: bool
    activeWorkspace: Workspace


# "class" is a keyword, so the functional form. hyprctl writes every key here
# for every window, so none is optional.
_ClientKeys = TypedDict(
    "_ClientKeys",
    {
        "address": str,
        "class": str,
        "title": str,
        "pid": int,
        "mapped": bool,
        "workspace": Workspace,
        "monitor": int,
        "at": list[int],
        "size": list[int],
        "floating": bool,
        "pinned": bool,
        "fullscreen": int,
        "grouped": list[str],
    },
)


class Client(_ClientKeys, total=False):
    # Hex, and higher for a window opened later; Hyprland 0.57.2 has it, an older one may not.
    stableId: str


class MonitorPlace(NamedTuple):
    name: str
    at: list[int]
    shown_workspace: int | None


# Top-left corner of every monitor, keyed by name and by id.
Origins = dict[Union[str, int], tuple[int, int]]
# Each managed window's placement fields, by address.
Layout = dict[str, dict[str, object]]


@overload
def query(cmd: Literal["clients"]) -> list[Client]: ...
@overload
def query(cmd: Literal["monitors"]) -> list[Monitor]: ...
@overload
def query(cmd: Literal["workspaces"]) -> list[ListedWorkspace]: ...
@overload
def query(cmd: Literal["activewindow"]) -> Client: ...
def query(cmd: str) -> Any:
    """One `hyprctl -j` request, decoded."""
    return json.loads(_request("-j", cmd))


def read_option(name: str) -> dict[str, object]:
    """`hyprctl getoption`; empty for one this Hyprland does not have."""
    try:
        option: object = json.loads(_request("-j", f"getoption {name}"))
    except ValueError:
        return {}
    return cast("dict[str, object]", option) if isinstance(option, dict) else {}


def dispatch(lua: str) -> bool:
    """One Lua dispatch. A dispatcher missing on this Hyprland fails silently
    otherwise, and the windows just stay where they landed."""
    reply = _request("dispatch", lua)
    # Without the Lua, which can carry a saved command line: the journal is no place for one.
    if not reply.startswith("ok"):
        warn(f"dispatch rejected: {reply or 'no reply'}")
    return reply.startswith("ok")


def eval_lua(lua: str) -> bool:
    """Lua run inside the compositor, which reaches the group object that no
    dispatcher exposes."""
    reply = _request("eval", lua)
    if reply != "ok":
        warn(f"eval rejected: {reply or 'no reply'}")
    return reply == "ok"


# Every group's shown tab, by address. hyprctl's JSON cannot say which it is: while
# another window is fullscreen over a group, it reports all of its tabs as not visible.
SHOWN_TABS = (
    "local shown = {} for _, w in ipairs(hl.get_windows()) do local group = w.group"
    " if group and group.size > 1 and group.current and group.current.address == w.address"
    " then shown[#shown + 1] = w.address end end return table.concat(shown, ' ')"
)
ADDRESS = re.compile(r"0x[0-9a-f]+")


def get_shown_tabs() -> set[str]:
    """Through the REPL, the one request that returns what the Lua returns."""
    reply = _request("repl", SHOWN_TABS)
    words = reply.split()
    if not all(ADDRESS.fullmatch(word) for word in words):
        warn(f"could not read which tab each group shows: {reply}")
        return set()
    return set(words)


class ScrollingSeat(NamedTuple):
    column: int
    row: int
    width: float
    last: bool
    at: tuple[int, int]
    size: tuple[int, int]
    monitor: int
    workspace: str


# One REPL read for all windows; older compositors may lack these layout fields.
SCROLLING_SEATS = (
    "local rows = {} for _, w in ipairs(hl.get_windows()) do "
    "pcall(function() local l = w.layout local c = l.column local ws = w.workspace "
    "if w.mapped and not w.floating and c and ws and not ws.special then "
    "local at, size, mon, last = w.at, w.size, w.monitor, ws.last_window "
    "local selector = ws.id and ws.id > 0 and tostring(ws.id) or 'name:' .. ws.name "
    "rows[#rows + 1] = table.concat({w.address, c.index, l.index_in_column, c.width, "
    "last and last.address == w.address and 1 or 0, at.x, at.y, size.x, size.y, mon.id, selector}, ' ') "
    "end end) "
    "end return table.concat(rows, '\\n')"
)


def get_scrolling_seats() -> dict[str, ScrollingSeat]:
    seats: dict[str, ScrollingSeat] = {}
    for line in _request("repl", SCROLLING_SEATS).splitlines():
        parts = line.split(maxsplit=10)
        if len(parts) != 11 or not ADDRESS.fullmatch(parts[0]) or parts[4] not in ("0", "1"):
            continue
        try:
            column, row, width = int(parts[1]), int(parts[2]), float(parts[3])
            x, y, w, h, monitor = (int(value) for value in parts[5:10])
        except ValueError:
            continue
        if column >= 0 and row >= 0 and math.isfinite(width) and width > 0 and w > 0 and h > 0:
            seats[parts[0]] = ScrollingSeat(
                column, row, width, parts[4] == "1", (x, y), (w, h), monitor, parts[10]
            )
    return seats


def _request(verb: str, payload: str) -> str:
    # Titles are whatever bytes each window set.
    done = subprocess.run(
        ["hyprctl", verb, payload], capture_output=True, text=True, errors="replace", timeout=10
    )
    return done.stdout.strip()


def quote_lua(text: str) -> str:
    """A single-quoted Lua string literal."""
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"


def quote_window(address: str) -> str:
    return quote_lua(f"address:{address}")


def format_workspace_selector(workspace: Workspace) -> str:
    """A hyprctl workspace dict as a selector: its number, name:x, or special:x.
    A numbered workspace goes by its number even when it has been renamed:
    name:x would make a new named workspace, which Hyprland numbers below zero."""
    name, number = workspace.get("name", ""), workspace.get("id", 0)
    if number > 0:
        return str(number)
    if name.startswith("special"):
        return name
    return f"name:{name}"


def get_managed_clients() -> dict[str, Client]:
    """Mapped windows with a class the plugin does not exclude, by address."""
    return {
        c["address"]: c
        for c in query("clients")
        if c.get("mapped") and c.get("class") and c["class"] not in config.EXCLUDE_CLASSES
    }


LAYOUT_FIELDS = ("class", "workspace", "at", "size", "floating", "pinned", "fullscreen", "monitor", "grouped")


CODEX_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
CODEX_TITLE_ID = re.compile(
    rf"(?<![\w-])({CODEX_UUID}|[0-9a-f]{{8}}(?:-[0-9a-f]{{4}}){{3}}-[0-9a-f]{{5}}\.{{3}})$"
)


def get_codex_title_id(title: str) -> str | None:
    """A full or older Codex CLI's shortened thread-id terminal title item."""
    match = CODEX_TITLE_ID.search(title)
    return match[1].removesuffix("...") if match else None


class EventStream:
    """Hyprland's event socket. Reading it costs nothing until the compositor
    has something to say, which is what keeps the daemon off a timer."""

    def __init__(self, connection: socket.socket) -> None:
        self._connection = connection
        self._partial = b""

    def wait(self, timeout: float) -> bool:
        """Block until a window moves, appears or vanishes, or `timeout` passes.
        False means the compositor has gone and the caller should stop."""
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([self._connection], [], [], remaining)[0]:
                return True
            chunk = self._connection.recv(65536)
            if not chunk:
                return False
            if self._has_placement_event(chunk):
                return True

    def _has_placement_event(self, chunk: bytes) -> bool:
        """Events arrive as `name>>payload` lines. A line split across two reads
        is held over, so none is missed at a chunk boundary."""
        lines = (self._partial + chunk).split(b"\n")
        self._partial = lines.pop()
        return any(line.split(b">>", 1)[0] in PLACEMENT_EVENTS for line in lines)


def get_instance_dir() -> str | None:
    """This Hyprland instance's runtime directory; None outside Hyprland."""
    signature = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
    if not signature:
        return None
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return os.path.join(runtime_dir, "hypr", signature)


def read_compositor_pid() -> int | None:
    """The running Hyprland's pid, which its instance's lock file starts with."""
    instance_dir = get_instance_dir()
    if instance_dir is None:
        return None
    try:
        with open(os.path.join(instance_dir, "hyprland.lock")) as f:
            return int(f.readline())
    except (OSError, ValueError):
        return None


def open_event_stream() -> EventStream | None:
    """Hyprland's event socket, or None, which leaves the daemon on its timer."""
    instance_dir = get_instance_dir()
    if instance_dir is None:
        warn("no Hyprland instance to watch, saving on a timer instead")
        return None
    path = os.path.join(instance_dir, ".socket2.sock")
    try:
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.connect(path)
        return EventStream(connection)
    except OSError as e:
        warn(f"could not watch {path}, saving on a timer instead: {e}")
        return None


def wait_for_placement_change(stream: EventStream | None, timeout: float) -> bool:
    """False when the compositor has gone. Without a stream, a plain sleep."""
    if stream is None:
        time.sleep(timeout)
        return True
    return stream.wait(timeout)


def get_layout() -> Layout:
    """Every managed window's placement and any agent thread ID, by address. Titles are left
    out: they change without the window moving. A thread ID is saved by the timed save."""
    return {address: get_placement(client) for address, client in get_managed_clients().items()}


def get_placement(client: Mapping[str, object]) -> dict[str, object]:
    placement = {field: client.get(field) for field in LAYOUT_FIELDS}
    title = client.get("title")
    if client.get("class") in ("org.omarchy.agent", "org.omarchy.codex") and isinstance(title, str):
        placement["codex_title_id"] = get_codex_title_id(title)
    return placement


def get_monitor_layout() -> dict[int, MonitorPlace]:
    """Each monitor by id: its name, which survives a reboot where the id does not,
    its top-left corner and the workspace it shows."""
    try:
        return {
            m["id"]: MonitorPlace(
                m["name"], [m.get("x", 0), m.get("y", 0)], m.get("activeWorkspace", {}).get("id")
            )
            for m in query("monitors")
            if "id" in m and "name" in m
        }
    except (TypeError, ValueError, OSError, subprocess.SubprocessError):
        return {}


def get_monitor_origins() -> Origins:
    origins: Origins = {}
    for monitor_id, place in get_monitor_layout().items():
        origins[place.name] = origins[monitor_id] = (place.at[0], place.at[1])
    return origins
