"""A kitty instance's tabs and splits, rendered as a session file. Needs the
instance's remote control on; without it there is nothing to read."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from collections.abc import Iterator
from typing import TypedDict, Union

from omarchy_last_session import agents, config, files, proc, relaunch

LISTEN_ENV = "KITTY_LISTEN_ON"
REMOTE_CONTROL = ["kitten", "@"]
# Names the pane a later directive splits or focuses; kitty's own window ids
# do not survive into the new instance.
PANE_VAR = "ols_pane"
# Kitty's layout names. A session line is read to its end and split on commas,
# so an enabled layout's options ("tall:bias=50;full_size=1") hold neither.
LAYOUT_NAME = re.compile(r"[a-z]+")
ENABLED_LAYOUT = re.compile(r"[a-z]+(?::[A-Za-z0-9_.;=-]+)?")


# What `kitten @ ls` reports, as far as a session file needs it.
class Process(TypedDict, total=False):
    pid: int


# Every kitty that can rebuild splits (0.36 on) lists these for each pane.
class _PaneKeys(TypedDict):
    id: int
    cwd: str
    title: str
    is_active: bool
    foreground_processes: list[Process]


class Pane(_PaneKeys, total=False):
    # What the pane was opened with: its shell, or a program.
    pid: int
    # Listed since kitty 0.47, so an older one reports none.
    title_overridden: bool


# A split: the pane or pair on each side, and whether they sit side by side.
class Pair(TypedDict, total=False):
    one: SplitNode
    two: SplitNode
    horizontal: bool


# A pane's group id, or a pair of subtrees.
SplitNode = Union[int, Pair]


# A pane and the overlays on it, which take one place in the layout.
class Group(TypedDict):
    id: int
    windows: list[int]


class LayoutState(TypedDict, total=False):
    pairs: SplitNode


# Every kitty that can rebuild splits lists these for each tab.
class _TabKeys(TypedDict):
    title: str
    is_active: bool
    enabled_layouts: list[str]
    layout: str
    windows: list[Pane]
    layout_state: LayoutState


class Tab(_TabKeys, total=False):
    groups: list[Group]
    # Listed since kitty 0.47, so an older one reports none.
    title_overridden: bool


class OSWindow(TypedDict, total=False):
    tabs: list[Tab]


def build_session_text(pid: int) -> str | None:
    """A session file replaying this instance, or None when it does not answer."""
    address = find_listen_address(pid)
    if address is None:
        return None
    layout = read_layout(address)
    return render_session(layout) if layout else None


def find_listen_address(pid: int) -> str | None:
    """Kitty exports its socket only to the processes it starts, so the address
    is read from a pane's shell rather than guessed."""
    # A pane running a sandboxed app could export an address of its own choosing.
    for child in filter(proc.is_host_process, proc.list_children(pid)):
        address = proc.read_environ(child).get(LISTEN_ENV)
        if address:
            return address
    return None


def read_layout(address: str) -> list[OSWindow] | None:
    """Every OS window, tab and pane of the instance, as kitty reports them."""
    try:
        done = subprocess.run(
            REMOTE_CONTROL + ["--to", address, "ls"], capture_output=True, text=True, timeout=5
        )
        if done.returncode != 0:
            return None
        layout: list[OSWindow] = files.parse_json(done.stdout)
        return layout
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def render_session(os_windows: list[OSWindow]) -> str:
    lines: list[str] = []
    for index, os_window in enumerate(os_windows):
        if index:
            lines.append("new_os_window")
        lines += render_os_window(os_window)
    return "\n".join(lines) + "\n"


def render_os_window(os_window: OSWindow) -> list[str]:
    tabs = os_window.get("tabs") or []
    lines: list[str] = []
    for tab in tabs:
        lines += render_tab(tab)
    return lines + render_active_tab(tabs)


def render_tab(tab: Tab) -> list[str]:
    """`new_tab` reads the rest of its line as the title, so the title is
    written plain rather than quoted."""
    lines = ["new_tab " + tab["title"] if is_named(tab) else "new_tab"]
    enabled = [name for name in tab.get("enabled_layouts") or [] if ENABLED_LAYOUT.fullmatch(name)]
    if enabled:
        lines.append("enabled_layouts " + ",".join(enabled))
    layout = tab.get("layout", "splits")
    if LAYOUT_NAME.fullmatch(layout):
        lines.append("layout " + layout)
    return lines + render_panes(tab) + render_active_pane(tab)


def render_panes(tab: Tab) -> list[str]:
    """Panes in an order that rebuilds the tab. The splits layout has a tree
    saying which pane to split; every other layout arranges its own."""
    panes = {window["id"]: window for window in tab.get("windows") or []}
    # An overlay takes a pane id and no group id, so after one the two no longer agree.
    groups = tab.get("groups") or [{"id": pane_id, "windows": [pane_id]} for pane_id in panes]
    by_group = {group["id"]: panes[group["windows"][0]] for group in groups if group["windows"]}
    pairs = (tab.get("layout_state") or {}).get("pairs")
    if not pairs:
        return [render_launch(window, None) for window in tab.get("windows") or []]
    lines = [render_launch(by_group[find_head(pairs)], None)]
    for anchor, horizontal, new in iter_splits(pairs):
        lines.append(f"focus_matching_window var:{PANE_VAR}={by_group[anchor]['id']}")
        lines.append(render_launch(by_group[new], "vsplit" if horizontal else "hsplit"))
    return lines


def find_head(node: SplitNode) -> int:
    """The pane a subtree grew from: splitting it made the pair."""
    while not isinstance(node, int):
        side = node.get("one", node.get("two"))
        if side is None:
            raise ValueError("kitty listed a split holding no pane")
        node = side
    return node


def iter_splits(node: SplitNode) -> Iterator[tuple[int, bool, int]]:
    """(pane to split, side by side, pane the split made) for every pair, a
    parent before its children, so each pane exists before it is split. Kitty
    reports a tab that was never split as a pair holding one pane."""
    if isinstance(node, int):
        return
    one, two = node.get("one"), node.get("two")
    if one is not None and two is not None:
        yield find_head(one), node.get("horizontal", True), find_head(two)
    for side in (one, two):
        if side is not None:
            yield from iter_splits(side)


def render_launch(window: Pane, location: str | None) -> str:
    argv = ["launch"]
    if location:
        argv.append("--location=" + location)
    argv += ["--var", f"{PANE_VAR}={window['id']}"]
    program, moved_to = find_program(window)
    cwd = moved_to or window.get("cwd") or ""
    if is_one_line(cwd):
        argv.append("--cwd=" + cwd)
    if is_named(window):
        argv.append("--title=" + window["title"])
    return " ".join(map(quote, argv + program))


def render_active_pane(tab: Tab) -> list[str]:
    """Asked for while this tab is the one being built: it reaches no other."""
    for window in tab.get("windows") or []:
        if window.get("is_active"):
            return [f"focus_matching_window var:{PANE_VAR}={window['id']}"]
    return []


def render_active_tab(tabs: list[Tab]) -> list[str]:
    """Kitty starts on the first tab, so only another one is asked for."""
    for index, tab in enumerate(tabs):
        if tab.get("is_active") and index:
            return ["focus_tab " + str(index)]
    return []


def find_program(window: Pane) -> tuple[list[str], str | None]:
    """The TUI or agent a pane is running, and the directory of the agent, which can be another
    than the pane's. A pane at a prompt is left to kitty, which opens the user's shell in its
    directory."""
    for process in window.get("foreground_processes") or []:
        pid = process.get("pid")
        argv = read_host_program(pid)
        if pid is None or not argv or os.path.basename(argv[0]) not in config.TUI_PROGRAMS:
            continue
        if agents.can_run_again(pid, argv) and not agents.is_tool(pid, window.get("pid", proc.NO_PROCESS)):
            return (argv if all(is_one_line(arg) for arg in argv) else []), None
    return find_agent(window.get("pid"))


def find_agent(pid: int | None) -> tuple[list[str], str | None]:
    agent = relaunch.find_agent(pid) if pid is not None and proc.is_host_process(pid) else None
    if pid is None or agent is None:
        return [], None
    cwd = proc.read_cwd(agent[0])
    if not all(map(is_unicode, agent[1])) or not is_one_line(cwd or "/"):
        return [], None
    return relaunch.add_prompt(pid, *agent), cwd


def quote(arg: str) -> str:
    """For a launch line, where kitty reads $'...' as bash does. An option's value or an account
    directory can hold a line break, which would start another directive."""
    if not arg or is_one_line(arg):
        return shlex.quote(arg)
    escaped = (f"\\u{ord(char):04x}" if needs_escape(char) else char for char in arg)
    return "$'" + "".join(escaped) + "'"


def needs_escape(char: str) -> bool:
    return char in "\\'" or (not char.isprintable() and char <= "\uffff")


def read_host_program(pid: int | None) -> list[str]:
    """Read from /proc, not kitty's reply, and only for a host process: a
    sandboxed program in a pane writes its own command line."""
    if pid is None or not proc.is_host_process(pid):
        return []
    return relaunch.drop_per_run_args(proc.read_cmdline(pid) or [])


def is_named(item: Tab | Pane) -> bool:
    """True for a tab or pane the user titled, not one the shell titled."""
    return bool(item.get("title_overridden")) and is_one_line(item.get("title") or "")


def is_one_line(text: str) -> bool:
    """Kitty reads a session file one directive per line, and a pane's title is
    whatever ran in it printed, so text spanning lines is dropped. So is a path that is not UTF-8."""
    # Kitty splits with str.splitlines(), which also breaks at \v, \f, \x1c-\x1e, \x85 and \u2028.
    return text.splitlines() == [text] and is_unicode(text)


def is_unicode(text: str) -> bool:
    return not any("\ud800" <= char <= "\udfff" for char in text)
