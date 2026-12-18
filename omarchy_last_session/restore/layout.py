"""Workspaces held open through the pass, then after the sweep: groups rebuilt,
workspace names put back, workspaces moved onto their monitors and shown there."""

from __future__ import annotations

from omarchy_last_session import hypr, warn
from omarchy_last_session.restore import placement
from omarchy_last_session.restore.pairing import Pairing
from omarchy_last_session.session import SavedWindow

# The Lua global holding the rules hold_workspaces added, so release_workspaces
# can switch them off: a rule added at runtime has no other handle.
HOLDS = "_G.omarchy_last_session_holds"


def hold_workspaces(windows: list[SavedWindow]) -> int:
    """Makes each saved workspace that does not exist yet persistent until
    release_workspaces. Without it a workspace exists only once a window lands
    on it, in whatever order the apps come up, and a setup that closes gaps in
    the numbering moves workspace 3 into 2 while 2's windows are still loading."""
    held = find_workspaces_to_hold(windows)
    if not held:
        return 0
    # No monitor: each is made on the focused one, as a window landing on it would.
    # Made on its saved monitor, it changed what a monitor fell back to once its workspace moved away.
    selectors = ", ".join(hypr.quote_lua(selector) for selector in held)
    # Each rule is kept as it is made: one Hyprland rejects ends the call, and a rule made
    # before it that is not kept stays on until Hyprland exits.
    hypr.eval_lua(
        f"{HOLDS} = {{}} for _, ws in ipairs({{ {selectors} }}) do"
        f" table.insert({HOLDS}, hl.workspace_rule({{ workspace = ws, persistent = true }})) end"
    )
    return len(held)


def find_workspaces_to_hold(windows: list[SavedWindow]) -> list[str]:
    """Selectors of the saved workspaces yet to exist, numbered ones first and in order."""
    # One that exists is shown or holds a window, so it cannot go. Held, it moved onto
    # the focused monitor, and the monitor it left showed a new empty workspace in
    # front of the restored windows (DP-9 and HDMI-A-1, 2026-09-25).
    existing = {hypr.format_workspace_selector(w) for w in hypr.query("workspaces")}
    saved = {hypr.format_workspace_selector(w["workspace"]) for w in windows}
    # Special workspaces are overlays nothing renumbers.
    missing = (selector for selector in saved - existing if not selector.startswith("special"))
    return sorted(missing, key=get_hold_order)


def get_hold_order(selector: str) -> tuple[int, int, str]:
    """Numbered workspaces in number order, then named ones."""
    return (0, int(selector), "") if selector.isdigit() else (1, 0, selector)


def release_workspaces() -> None:
    """An empty workspace goes once it is no longer held, as it would have."""
    hypr.eval_lua(f"for _, rule in ipairs({HOLDS} or {{}}) do rule:set_enabled(false) end {HOLDS} = nil")


def build_groups(placed: list[Pairing]) -> int:
    members: dict[int, list[Pairing]] = {}
    for win, address in placed:
        group = win.get("group")
        if group is not None:
            members.setdefault(group, []).append((win, address))
    built = 0
    for group in sorted(members):
        # Not by `at`: hidden tabs share the group's box. A snapshot saved before
        # group_position keeps the order the sweep paired the windows in.
        if build_group(sorted(members[group], key=lambda member: member[0].get("group_position", 0))):
            built += 1
    return built


def restore_fullscreen(placed: list[Pairing]) -> None:
    """Once the sweep is over: a window that maps onto a workspace with a fullscreen window
    takes the fullscreen from it, so one that starts slowly would take it from one placed early."""
    for win, address in placed:
        placement.apply_fullscreen(win, hypr.quote_window(address))


def build_group(tabs: list[Pairing]) -> bool:
    """The first tab becomes a group, and the rest join it in their saved order."""
    if len(tabs) < 2:
        return False
    anchor = hypr.quote_window(tabs[0][1])
    hypr.dispatch(f"hl.dsp.group.toggle({{ window = {anchor} }})")
    joined = [tabs[0], *(tab for tab in tabs[1:] if add_to_group(anchor, tab[1]))]
    show_saved_tab(anchor, joined)
    return True


def add_to_group(anchor: str, address: str) -> bool:
    # At the end, not after the current tab: a tab that takes focus while the group
    # is being built becomes the current one.
    window = hypr.quote_window(address)
    return hypr.eval_lua(
        f"local group = hl.get_window({anchor}).group group:add(hl.get_window({window}), group.size + 1)"
    )


def show_saved_tab(anchor: str, joined: list[Pairing]) -> None:
    """Every window that joins a group becomes its shown tab and loses its fullscreen.
    So the saved tab is shown again, then given its fullscreen back."""
    shown = next((i for i, (win, _) in enumerate(joined) if win.get("shown_in_group")), None)
    if shown is None:
        return
    if len(joined) > 1:
        hypr.dispatch(f"hl.dsp.group.active({{ index = {shown + 1}, window = {anchor} }})")
    win, address = joined[shown]
    placement.apply_fullscreen(win, hypr.quote_window(address))


def name_workspaces(windows: list[SavedWindow]) -> int:
    """A numbered workspace is recreated by its number, which comes back with
    no name, so the name it was saved under is put back on it."""
    live = {w.get("id"): w.get("name") for w in hypr.query("workspaces")}
    wanted: dict[int, str] = {}
    for win in windows:
        number, name = win["workspace"].get("id"), win["workspace"].get("name", "")
        if isinstance(number, int) and number > 0 and name and name != str(number) and number in live:
            wanted.setdefault(number, name)
    renamed = 0
    for number, name in wanted.items():
        if live[number] != name:
            selector, quoted = hypr.quote_lua(str(number)), hypr.quote_lua(name)
            hypr.dispatch(f"hl.dsp.workspace.rename({{ workspace = {selector}, name = {quoted} }})")
            renamed += 1
    return renamed


def place_workspaces_on_monitors(windows: list[SavedWindow]) -> int:
    """Workspaces bind to no monitor, so at boot they pile onto the focused
    one. Each moves as a whole onto the monitor it was saved on, by name,
    since Hyprland renumbers monitors across boots."""
    if len(hypr.query("monitors")) < 2:
        return 0
    # By selector, not id: a named workspace is numbered anew on every boot.
    live = {hypr.format_workspace_selector(c["workspace"]) for c in hypr.get_managed_clients().values()}
    wanted: dict[str, str] = {}
    for win in windows:
        selector, monitor = hypr.format_workspace_selector(win["workspace"]), win.get("monitor_name")
        # A special workspace shows on whichever monitor toggles it.
        if monitor and selector in live and not selector.startswith("special"):
            wanted.setdefault(selector, monitor)
    for selector, monitor in wanted.items():
        target = f"workspace = {hypr.quote_lua(selector)}, monitor = {hypr.quote_lua(monitor)}"
        hypr.dispatch(f"hl.dsp.workspace.move({{ {target} }})")
    return len(wanted)


def show_saved_workspaces(windows: list[SavedWindow]) -> int:
    """A workspace moved onto a monitor is not the one it shows, and the monitor it
    left falls back to a new empty workspace, so each monitor is switched back to
    the workspace it showed when saved."""
    monitors = hypr.query("monitors")
    shown = {m.get("name"): hypr.format_workspace_selector(m.get("activeWorkspace", {})) for m in monitors}
    focused = next((m.get("name") for m in monitors if m.get("focused")), None)
    wanted: dict[str, str] = {}
    for win in windows:
        if win.get("workspace_shown") and win.get("monitor_name") in shown:
            wanted.setdefault(win["monitor_name"], hypr.format_workspace_selector(win["workspace"]))
    # Focusing a workspace focuses its monitor too, so the focused monitor goes last.
    switches = sorted((m for m in wanted if shown[m] != wanted[m]), key=lambda m: m == focused)
    for monitor in switches:
        hypr.dispatch(f"hl.dsp.focus({{ workspace = {hypr.quote_lua(wanted[monitor])} }})")
    if switches and focused is not None and switches[-1] != focused:
        hypr.dispatch(f"hl.dsp.focus({{ monitor = {hypr.quote_lua(focused)} }})")
    return len(switches)


def restore_dwindle(windows: list[SavedWindow], placed: list[Pairing]) -> None:
    """Assign matched windows to their saved seats when the Dwindle layout matches."""
    workspaces = [
        hypr.format_workspace_selector(ws)
        for ws in hypr.query("workspaces")
        if ws.get("tiledLayout") == "dwindle"
    ]
    if not workspaces:
        return
    clients = hypr.query("clients")
    for selector in workspaces:
        if selector.startswith("special"):
            continue
        saved = [w for w in windows if hypr.format_workspace_selector(w["workspace"]) == selector]
        tiles = [w for w in saved if not w["floating"]]
        if len(tiles) < 2 or any(w.get("group") is not None or w.get("fullscreen") for w in saved):
            continue
        mapped = [
            c
            for c in clients
            if c.get("mapped") and hypr.format_workspace_selector(c["workspace"]) == selector
        ]
        if any(c.get("grouped") or c.get("fullscreen") for c in mapped):
            continue
        live = {c["address"]: c for c in mapped if not c.get("floating")}
        pairs = [(w, address) for w, address in placed if w in tiles]
        if len(pairs) != len(tiles) or {address for _, address in pairs} != live.keys():
            continue
        wanted, occupants = dwindle_orders(pairs, live)
        if wanted and not swap_dwindle_seats(wanted, occupants):
            warn(f"could not restore Dwindle order on workspace {selector}")


def dwindle_orders(pairs: list[Pairing], live: dict[str, hypr.Client]) -> tuple[list[str], list[str]]:
    if len(pairs) == 2:
        (first, a), (second, b) = pairs
        axis = split_axis(first["at"], first["size"], second["at"], second["size"])
        if axis is None or axis != split_axis(live[a]["at"], live[a]["size"], live[b]["at"], live[b]["size"]):
            return [], []
        return (
            [address for _, address in sorted(pairs, key=lambda p: p[0]["at"][axis])],
            sorted(live, key=lambda address: live[address]["at"][axis]),
        )
    saved_seats = dwindle_seats({address: (win["at"], win["size"]) for win, address in pairs})
    live_seats = dwindle_seats({address: (c["at"], c["size"]) for address, c in live.items()})
    if len(saved_seats) != len(pairs) or saved_seats.keys() != live_seats.keys():
        return [], []
    return list(saved_seats.values()), [live_seats[seat] for seat in saved_seats]


def dwindle_seats(
    tiles: dict[str, tuple[list[int], list[int]]],
) -> dict[tuple[int, int, int, int], str]:
    """Describe each tile by the order of its edges. Ratios and monitor origins can differ."""
    boxes = {a: (at[0], at[1], at[0] + size[0], at[1] + size[1]) for a, (at, size) in tiles.items()}
    x = sorted({edge for left, _, right, _ in boxes.values() for edge in (left, right)})
    y = sorted({edge for _, top, _, bottom in boxes.values() for edge in (top, bottom)})
    return {
        (x.index(left), y.index(top), x.index(right), y.index(bottom)): address
        for address, (left, top, right, bottom) in boxes.items()
    }


def swap_dwindle_seats(wanted: list[str], occupants: list[str]) -> bool:
    for seat, address in enumerate(wanted):
        if occupants[seat] == address:
            continue
        other = occupants.index(address)
        a, b = hypr.quote_window(address), hypr.quote_window(occupants[seat])
        if not hypr.dispatch(f"hl.dsp.window.swap({{ window = {a}, target = {b} }})"):
            return False
        occupants[seat], occupants[other] = occupants[other], occupants[seat]
    return True


def split_axis(a: list[int], a_size: list[int], b: list[int], b_size: list[int]) -> int | None:
    """The shared split axis, when the two rectangles lie next to one another."""
    for axis in (0, 1):
        other = 1 - axis
        if max(a[axis], b[axis]) >= min(a[axis] + a_size[axis], b[axis] + b_size[axis]) and max(
            a[other], b[other]
        ) < min(a[other] + a_size[other], b[other] + b_size[other]):
            return axis
    return None
