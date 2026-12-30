"""Moving a live window to where it was saved, with its floating geometry, pin and fullscreen."""

from __future__ import annotations

from omarchy_last_session import hypr
from omarchy_last_session.session import SavedWindow


def get_saved_offset(win: SavedWindow, origins: hypr.Origins) -> tuple[int, int]:
    """The window's offset into the monitor it was saved on, which is what
    survives that monitor moving in the layout or being unplugged."""
    ox, oy = win.get("monitor_at") or origins.get(win.get("monitor_name", "")) or (0, 0)
    return win["at"][0] - ox, win["at"][1] - oy


def get_live_offset(client: hypr.Client, origins: hypr.Origins) -> tuple[int, int]:
    ox, oy = origins.get(client.get("monitor", -1), (0, 0))
    return client["at"][0] - ox, client["at"][1] - oy


def get_workspace_origin(workspace: hypr.Workspace, origins: hypr.Origins) -> tuple[int, int]:
    """Top-left corner of the monitor a workspace is on right now."""
    selector = hypr.format_workspace_selector(workspace)
    for live in hypr.query("workspaces"):
        if hypr.format_workspace_selector(live) == selector:
            return origins.get(live.get("monitor", ""), (0, 0))
    return (0, 0)


def to_absolute_position(win: SavedWindow, origin: tuple[int, int], origins: hypr.Origins) -> tuple[int, int]:
    """The saved offset, laid out from origin."""
    x, y = get_saved_offset(win, origins)
    return origin[0] + x, origin[1] + y


def is_out_of_place(win: SavedWindow, client: hypr.Client, origins: hypr.Origins) -> bool:
    misplaced = hypr.format_workspace_selector(client["workspace"]) != hypr.format_workspace_selector(
        win["workspace"]
    )
    # A window rule may float a window that was saved tiled, as Omarchy's does
    # to Steam; left floating it cannot rejoin its group.
    floating_off = bool(client.get("floating")) != bool(win["floating"])
    geometry_off = win["floating"] and (
        get_live_offset(client, origins) != get_saved_offset(win, origins)
        or client.get("size", win["size"]) != win["size"]
    )
    return misplaced or floating_off or geometry_off or win["pinned"]


def place_window(win: SavedWindow, address: str, origins: hypr.Origins, floating: bool = False) -> None:
    """Move and shape a live window to match its saved state, but for fullscreen, which
    layout puts back after the sweep. `floating` says whether it floats right now."""
    target = hypr.quote_window(address)
    if win["pinned"]:
        place_pinned_window(win, target, origins)
    else:
        place_on_workspace(win, target, origins, floating)


def apply_fullscreen(win: SavedWindow | hypr.Client, target: str) -> None:
    fullscreen = win.get("fullscreen", 0)
    if fullscreen:
        mode = "fullscreen" if fullscreen & 2 else "maximized"
        hypr.dispatch(f"hl.dsp.window.fullscreen({{ mode = '{mode}', action = 'set', window = {target} }})")


def place_pinned_window(win: SavedWindow, target: str, origins: hypr.Origins) -> None:
    """A pinned window belongs to a monitor rather than a workspace, so it is
    placed by monitor name, or by its workspace when that monitor is gone."""
    monitor = win.get("monitor_name", "")
    origin = origins.get(monitor)
    if origin is None:
        origin = get_workspace_origin(win["workspace"], origins)
    else:
        hypr.dispatch(f"hl.dsp.window.move({{ monitor = {hypr.quote_lua(monitor)}, window = {target} }})")
    hypr.dispatch(f"hl.dsp.window.float({{ action = 'on', window = {target} }})")
    shape_floating_window(win, target, to_absolute_position(win, origin, origins))
    hypr.dispatch(f"hl.dsp.window.pin({{ action = 'on', window = {target} }})")


def place_on_workspace(win: SavedWindow, target: str, origins: hypr.Origins, floating: bool) -> None:
    selector = hypr.quote_lua(hypr.format_workspace_selector(win["workspace"]))
    hypr.dispatch(f"hl.dsp.window.move({{ workspace = {selector}, follow = false, window = {target} }})")
    if not win["floating"]:
        if floating:
            hypr.dispatch(f"hl.dsp.window.float({{ action = 'off', window = {target} }})")
        return
    hypr.dispatch(f"hl.dsp.window.float({{ action = 'on', window = {target} }})")
    # A workspace takes its floating windows along when it changes monitor, so
    # the offset is laid out from wherever the workspace is now.
    origin = get_workspace_origin(win["workspace"], origins)
    shape_floating_window(win, target, to_absolute_position(win, origin, origins))


def shape_floating_window(win: SavedWindow, target: str, at: tuple[int, int]) -> None:
    # Resizing re-centres the window, so the size goes first.
    hypr.dispatch(
        f"hl.dsp.window.resize({{ x = {win['size'][0]}, y = {win['size'][1]}, window = {target} }})"
    )
    hypr.dispatch(f"hl.dsp.window.move({{ x = {at[0]}, y = {at[1]}, window = {target} }})")
