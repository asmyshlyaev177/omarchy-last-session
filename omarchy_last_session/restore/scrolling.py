"""Best-effort reconstruction of native Scrolling columns."""

from __future__ import annotations

import math

from omarchy_last_session import hypr, log, warn
from omarchy_last_session.restore.pairing import Pairing
from omarchy_last_session.session import SavedWindow


def _selector(win: SavedWindow) -> str:
    return hypr.format_workspace_selector(win["workspace"])


def _valid_metadata(windows: list[SavedWindow]) -> bool:
    columns: dict[int, list[int]] = {}
    widths: dict[int, float] = {}
    for win in windows:
        col, row, width = win.get("scrolling_column"), win.get("scrolling_row"), win.get("scrolling_width")
        if (
            type(col) is not int
            or type(row) is not int
            or not isinstance(width, (int, float))
            or isinstance(width, bool)
            or not math.isfinite(width)
            or width <= 0
            or col < 0
            or row < 0
            or type(win.get("scrolling_last")) is not bool
        ):
            return False
        if col in widths and widths[col] != width:
            return False
        widths[col] = width
        columns.setdefault(col, []).append(row)
    return (
        sorted(columns) == list(range(len(columns)))
        and all(sorted(rows) == list(range(len(rows))) for rows in columns.values())
        and sum(bool(win.get("scrolling_last")) for win in windows) <= 1
    )


def _rightward(seats: list[hypr.ScrollingSeat]) -> bool:
    # Hyprland does not expose workspace direction overrides through hyprctl.
    # Read the effective direction from native column indices and geometry.
    # A single live column gives no evidence of the direction.
    first_rows = sorted((seat for seat in seats if seat.row == 0), key=lambda seat: seat.column)
    return len(first_rows) >= 2 and all(
        a.column < b.column
        and a.at[0] + a.size[0] <= b.at[0]
        and a.at[1] < b.at[1] + b.size[1]
        and b.at[1] < a.at[1] + a.size[1]
        for a, b in zip(first_rows, first_rows[1:])
    )


def restore(windows: list[SavedWindow], placed: list[Pairing]) -> None:
    if not any("scrolling_column" in win for win in windows):
        return
    workspaces = hypr.query("workspaces")
    eligible = {
        hypr.format_workspace_selector(ws) for ws in workspaces if ws.get("tiledLayout") == "scrolling"
    }
    candidates = {_selector(win) for win in windows if not win["floating"]}
    eligible &= {s for s in candidates if not s.startswith("special")}
    if not eligible:
        return
    clients = hypr.query("clients")
    seats = hypr.get_scrolling_seats()
    monitors = hypr.query("monitors")
    focused = next((m.get("name") for m in monitors if m.get("focused")), None)
    shown = [hypr.format_workspace_selector(m.get("activeWorkspace", {})) for m in monitors]
    touched = False
    try:
        for selector in sorted(eligible):
            saved = [w for w in windows if _selector(w) == selector]
            tiled = [w for w in saved if not w["floating"]]
            pairs = [(w, a) for w, a in placed if _selector(w) == selector and not w["floating"]]
            workspace_clients = [
                c
                for c in clients
                if c.get("mapped") and hypr.format_workspace_selector(c.get("workspace", {})) == selector
            ]
            live = [c for c in workspace_clients if not c.get("floating")]
            if (
                any(w.get("group") is not None or w.get("fullscreen") for w in saved)
                or any(c.get("grouped") or c.get("fullscreen") for c in workspace_clients)
                or len({a for _, a in pairs}) != len(tiled)
                or {a for _, a in pairs} != {c["address"] for c in live}
                or not _valid_metadata(tiled)
            ):
                continue
            live_seats = [seats[a] for _, a in pairs if a in seats and seats[a].workspace == selector]
            if len(live_seats) != len(pairs) or not _rightward(live_seats):
                continue
            workspace = next(ws for ws in workspaces if hypr.format_workspace_selector(ws) == selector)
            monitor = next((m for m in monitors if m.get("name") == workspace.get("monitor")), None)
            if monitor is None:
                continue
            touched = True
            if not _rebuild(pairs, monitor.get("x", 0)):
                warn(f"could not restore scrolling layout on workspace {selector}")
    finally:
        if touched:
            for selector in shown:
                hypr.dispatch(f"hl.dsp.focus({{ workspace = {hypr.quote_lua(selector)} }})")
            if focused:
                hypr.dispatch(f"hl.dsp.focus({{ monitor = {hypr.quote_lua(focused)} }})")


def _focus(address: str) -> bool:
    return (
        hypr.dispatch(f"hl.dsp.focus({{ window = {hypr.quote_window(address)} }})")
        and hypr.query("activewindow").get("address") == address
    )


def _action(address: str, command: str) -> bool:
    return _focus(address) and _layout(address, command)


def _lua_on_shown_workspace(selector: str) -> str:
    """Lua that ends the request unless the window's workspace is the one layout messages act on."""
    # Layout messages act on the focused monitor's shown workspace, and the user can switch
    # workspaces between two IPC requests, so the check and the change go in one request.
    return f"""
local window = hl.get_window({selector})
local target = window and window.workspace
local active = hl.get_active_workspace()
assert(target and active and not hl.get_active_special_workspace()
    and active.id == target.id and active.name == target.name, 'Scrolling workspace is no longer active')
"""


def _layout(address: str, command: str) -> bool:
    """One layout message, sent only while the window has focus on the workspace it acts on."""
    return hypr.eval_lua(
        _lua_on_shown_workspace(hypr.quote_window(address))
        + f"""
local focused = hl.get_active_window()
assert(focused and focused.address == window.address, 'Scrolling tile no longer has focus')
local done = hl.dispatch(hl.dsp.layout({hypr.quote_lua(command)}))
assert(done and done.ok, 'Scrolling layout message failed')
"""
    )


def _swap(address: str, target: str) -> bool:
    return hypr.dispatch(
        f"hl.dsp.window.swap({{ window = {hypr.quote_window(address)}, "
        f"target = {hypr.quote_window(target)} }})"
    )


def _reorder(wanted: list[Pairing]) -> bool:
    addresses = [address for _, address in wanted]
    state = hypr.get_scrolling_seats()
    if not all(a in state for a in addresses):
        return False
    desired = [(w.get("scrolling_column"), w.get("scrolling_row")) for w, _ in wanted]
    current = [(state[a].column, state[a].row) for a in addresses]
    if current != desired:
        # Promote every non-first row, checking that each command made progress.
        for _ in range(len(addresses)):
            state = hypr.get_scrolling_seats()
            if not all(a in state for a in addresses):
                return False
            shared = next((a for a in addresses if state[a].row > 0), None)
            if shared is None:
                break
            if not _action(shared, "promote"):
                return False
            after = hypr.get_scrolling_seats()
            if shared not in after or after[shared].row != 0:
                return False
        else:
            return False
        for index, address in enumerate(addresses):
            state = hypr.get_scrolling_seats()
            if not all(a in state for a in addresses):
                return False
            column = state[address].column
            if column == index:
                continue
            target = next((a for a in addresses if state[a].column == index), None)
            if target is None or column < index or not _swap(address, target):
                return False
            after = hypr.get_scrolling_seats()
            if (
                address not in after
                or target not in after
                or (after[address].column != index or after[target].column != column)
            ):
                return False
        anchor = ""
        for win, address in wanted:
            if win.get("scrolling_row") == 0:
                anchor = address
            else:
                if not anchor or not _action(anchor, "consume"):
                    return False
                state = hypr.get_scrolling_seats()
                if (
                    address not in state
                    or anchor not in state
                    or state[address].column != state[anchor].column
                    or state[address].row != win.get("scrolling_row")
                ):
                    return False
    return True


def _row_targets(wanted: list[Pairing]) -> dict[str, int] | None:
    clients = {c["address"]: c for c in hypr.query("clients") if c.get("mapped")}
    columns: dict[int, list[Pairing]] = {}
    for win, address in wanted:
        col = win.get("scrolling_column")
        if col is None or address not in clients:
            return None
        columns.setdefault(col, []).append((win, address))
    targets: dict[str, int] = {}
    for pairs in columns.values():
        if len(pairs) < 2:
            continue
        saved = [win for win, _ in pairs]
        live = [clients[address] for _, address in pairs]
        if any(
            len(c.get("at", [])) != 2 or len(c.get("size", [])) != 2 or c["size"][0] <= 0 or c["size"][1] <= 0
            for c in [*saved, *live]
        ):
            return None
        if any(
            rows[i]["at"][1] + rows[i]["size"][1] > rows[i + 1]["at"][1]
            or abs(rows[i]["at"][0] - rows[i + 1]["at"][0]) > 4
            for rows in (saved, live)
            for i in range(len(rows) - 1)
        ):
            return None
        saved_top, live_top = saved[0]["at"][1], live[0]["at"][1]
        saved_height = saved[-1]["at"][1] + saved[-1]["size"][1] - saved_top
        live_height = live[-1]["at"][1] + live[-1]["size"][1] - live_top
        if saved_height <= 0 or live_height <= 0:
            return None
        for win, address in pairs[1:]:
            targets[address] = live_top + round((win["at"][1] - saved_top) * live_height / saved_height)
    return targets


def _resize_rows(wanted: list[Pairing]) -> bool:
    targets = _row_targets(wanted)
    if targets is None:
        return True
    live_clients = {c["address"]: c for c in hypr.query("clients") if c.get("mapped")}
    if any(a not in live_clients or len(live_clients[a].get("at", [])) < 2 for a in targets):
        return False
    up = [a for _, a in wanted if a in targets and live_clients[a]["at"][1] > targets[a]]
    down = [a for _, a in reversed(wanted) if a in targets and live_clients[a]["at"][1] < targets[a]]
    for address in up + down:
        if not _focus(address):
            return False
        live = next((c for c in hypr.query("clients") if c.get("address") == address), None)
        if not live or len(live.get("at", [])) < 2:
            return False
        target_y = targets[address]
        delta = live["at"][1] - target_y
        if delta and not hypr.dispatch(
            f"hl.dsp.window.resize({{ window = {hypr.quote_window(address)}, "
            f"x = 0, y = {delta}, relative = true }})"
        ):
            return False
        updated = next((c for c in hypr.query("clients") if c.get("address") == address), None)
        if not updated or len(updated.get("at", [])) < 2:
            return False
        if abs(updated["at"][1] - target_y) > 4:
            log(f"scrolling row {address} was clamped, keeping the attainable size")
    return True


def _resize_columns(wanted: list[Pairing]) -> bool:
    for win, address in wanted:
        if win.get("scrolling_row") == 0 and not _action(address, f"colresize {win.get('scrolling_width')}"):
            return False
    state = hypr.get_scrolling_seats()
    if not all(
        address in state
        and state[address].column == win.get("scrolling_column")
        and state[address].row == win.get("scrolling_row")
        and abs(state[address].width - win.get("scrolling_width", 0)) < 0.001
        for win, address in wanted
    ):
        return False
    return True


def _viewport(wanted: list[Pairing], current_x: int) -> bool:
    focused_tile = next((pair for pair in wanted if pair[0].get("scrolling_last")), None)
    if focused_tile is None:
        # A floating window may have had focus. Restore the tiled geometry,
        # but do not guess which tile should take focus or anchor the viewport.
        return True
    anchor_win, anchor = focused_tile
    if not _focus(anchor):
        return False
    target_x = _target_x(wanted, anchor_win, anchor, current_x)
    if target_x is None:
        return True
    if not _move_view(anchor, target_x):
        return False
    if _at_target_x(anchor, target_x):
        return True
    # `move` ends by fitting the column at the screen's center into view (focus_fit_method 1,
    # Hyprland's default), so it misses a view that cut that column. The saved tile then sat against
    # the far edge, and fitting its column from where `move` left it puts it back there.
    return _layout(anchor, "fit_into_view") and _at_target_x(anchor, target_x)


def _target_x(wanted: list[Pairing], anchor_win: SavedWindow, anchor: str, current_x: int) -> int | None:
    """Where the saved tile's left edge goes, or None when there is no view to restore."""
    if len({win.get("scrolling_column") for win, _ in wanted}) < 2:
        return None
    clients = {client["address"]: client for client in hypr.query("clients") if client.get("mapped")}
    if not all(address in clients and len(clients[address].get("at", [])) >= 2 for _, address in wanted):
        return None
    first_rows = [clients[address] for win, address in wanted if win.get("scrolling_row") == 0]
    if any(first_rows[i]["at"][0] >= first_rows[i + 1]["at"][0] for i in range(len(first_rows) - 1)):
        return None
    anchor_client = clients[anchor]
    origin = anchor_win.get("monitor_at") or [0, 0]
    if (
        len(origin) < 2
        or len(anchor_win.get("at", [])) < 2
        or len(anchor_win.get("size", [])) < 2
        or len(anchor_client.get("size", [])) < 2
        or abs(anchor_client["size"][0] - anchor_win["size"][0]) > max(4, anchor_win["size"][0] * 0.02)
    ):
        return None
    return anchor_win["at"][0] - origin[0] + current_x


def _move_view(anchor: str, target_x: int) -> bool:
    client = next((c for c in hypr.query("clients") if c.get("address") == anchor), None)
    if client is None or len(client.get("at", [])) < 2:
        return False
    delta = target_x - client["at"][0]
    if not delta:
        return True
    if not _layout(anchor, f"move {delta}"):
        return False
    # Moving the tape focuses the center column's first row. Focus the
    # saved tile again without letting that focus move the tape back.
    return hypr.query("activewindow").get("address") == anchor or (
        _focus_without_scrolling(anchor) and hypr.query("activewindow").get("address") == anchor
    )


def _focus_without_scrolling(address: str) -> bool:
    selector = hypr.quote_window(address)
    return hypr.eval_lua(
        _lua_on_shown_workspace(selector)
        + f"""
local focus = hl.dsp.focus({{ window = {selector} }})
local inhibit = hl.dsp.layout('inhibit_scroll true')
local release = hl.dsp.layout('inhibit_scroll false')
local inhibited = hl.dispatch(inhibit)
assert(inhibited and inhibited.ok, 'Could not inhibit scrolling')
local called, focused = pcall(hl.dispatch, focus)
local released = hl.dispatch(release)
assert(released and released.ok, 'Could not release scrolling inhibition')
assert(called and focused and focused.ok, 'Could not refocus saved Scrolling tile')
"""
    )


def _at_target_x(address: str, target_x: int) -> bool:
    client = next((c for c in hypr.query("clients") if c.get("address") == address), None)
    return client is not None and bool(client.get("at")) and abs(client["at"][0] - target_x) <= 4


def _rebuild(pairs: list[Pairing], current_x: int) -> bool:
    wanted = sorted(pairs, key=lambda p: (p[0].get("scrolling_column", -1), p[0].get("scrolling_row", -1)))
    return (
        _reorder(wanted) and _resize_rows(wanted) and _resize_columns(wanted) and _viewport(wanted, current_x)
    )
