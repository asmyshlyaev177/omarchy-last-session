"""Putting a Dwindle workspace's tiles back where they were. Dwindle splits the tile a window opens
on, so the arrangement follows the order the windows turned up in, which no two logins share. The
saved rectangles alone give the splits, whatever the windows are, and the workspace is split again."""

from __future__ import annotations

from collections.abc import Iterator
from typing import NamedTuple, Union

from omarchy_last_session import config, hypr, log, warn
from omarchy_last_session.restore import placement
from omarchy_last_session.restore.pairing import Pairing
from omarchy_last_session.session import SavedWindow

# Left, top, right, bottom.
Box = tuple[int, int, int, int]
# Dwindle's own bounds for a split's ratio, where 1 is half and half.
MIN_RATIO, MAX_RATIO = 0.1, 1.9
# A ratio this close is the same one: gaps and borders round to whole pixels.
RATIO_SLACK = 0.02
# Rectangles saved in the middle of an animation can overlap by a little.
OVERLAP_SLACK = 4
# Gaps this close are the same one, rounded.
GAP_SLACK = 2


class Options(NamedTuple):
    """The Hyprland settings that say how an area is shared out."""

    # How far a tile's box lies inside the area Dwindle gave it. The outer gap is taken off the
    # monitor before the first split, so it is not part of that area.
    border: int = 0
    width_multiplier: float = 1


DEFAULTS = Options()


class Split(NamedTuple):
    """Two parts side by side (axis 0) or one above the other (axis 1)."""

    axis: int
    ratio: float
    first: Tree
    second: Tree


class Line(NamedTuple):
    axis: int
    at: int
    gap: int
    ratio: float
    before: frozenset[Box]


# Stands for the address of a saved window that did not come back.
MISSING = "missing "
# A tile is the address of its window; a group is one tile, under its shown tab's.
Tree = Union[str, Split]
# How many of a tree's splits Dwindle would change, and the tree.
Fit = tuple[int, Tree]


def restore(windows: list[SavedWindow], placed: list[Pairing], protected: set[str] | None = None) -> None:
    listed = [ws for ws in hypr.query("workspaces") if ws.get("tiledLayout") == "dwindle"]
    selectors = [hypr.format_workspace_selector(ws) for ws in listed]
    if not selectors:
        return
    clients = {c["address"]: c for c in hypr.query("clients") if c.get("mapped")}
    options = read_options()
    for selector in selectors:
        # Focusing a window of a special workspace would open it over the desktop.
        if not selector.startswith("special"):
            if any(
                is_tile_on(c, selector)
                and (address in (protected or ()) or c.get("class") in config.EXCLUDE_CLASSES)
                for address, c in clients.items()
            ):
                log(f"leaving workspace {selector} alone because it contains a protected tile")
                continue
            saved = [w for w in windows if is_tile_on(w, selector)]
            restore_workspace(selector, saved, placed, clients, options)


def is_tile_on(window: SavedWindow | hypr.Client, selector: str) -> bool:
    return not window.get("floating") and hypr.format_workspace_selector(window["workspace"]) == selector


def restore_workspace(
    selector: str,
    saved: list[SavedWindow],
    placed: list[Pairing],
    clients: dict[str, hypr.Client],
    options: Options,
) -> None:
    live = {address: c for address, c in clients.items() if is_tile_on(c, selector)}
    pairs = [(win, address) for win, address in placed if address in live and win in saved]
    # A window that did not come back still tells where the others were.
    seats = pairs + [
        (win, f"{MISSING}{i}") for i, win in enumerate(saved) if all(win is not p[0] for p in pairs)
    ]
    boxes = find_saved_boxes(seats)
    if len(boxes) < 2:
        return
    tree = build_tree(boxes, options)
    if tree is None:
        log(f"the tiles saved on workspace {selector} were not split in two; leaving them as they are")
        return
    tree = keep_tiles(tree, set(live))
    if tree is None or isinstance(tree, str):
        return
    if not any(c.get("fullscreen") for c in live.values()) and is_same_tree(
        tree, build_tree(find_live_boxes(live, set(list_tiles(tree))), options)
    ):
        return
    log(f"splitting workspace {selector} again, as it was saved")
    try:
        rebuild(tree, live)
    finally:
        for win, address in pairs:
            placement.apply_fullscreen(win, hypr.quote_window(address))
        paired = {address for _, address in pairs}
        for address, c in live.items():
            if not paired.intersection([address, *(c.get("grouped") or [])]):
                placement.apply_fullscreen(c, hypr.quote_window(address))


def find_saved_boxes(seats: list[Pairing]) -> dict[str, Box]:
    """A fullscreen window's rectangle is the monitor's, not its tile's, so it has no box."""
    boxes: dict[str, Box] = {}
    groups: dict[int, str] = {}
    for win, address in seats:
        if win.get("fullscreen"):
            continue
        group = win.get("group")
        if group is not None and group in groups:
            if not win.get("shown_in_group"):
                continue
            if address.startswith(MISSING):
                address = groups[group]
            else:
                del boxes[groups[group]]
        if group is not None:
            groups[group] = address
        boxes[address] = to_box(win["at"], win["size"])
    return boxes


def find_live_boxes(live: dict[str, hypr.Client], known: set[str]) -> dict[str, Box]:
    """Every tab of a group reports the group's one box, which goes by its first here: a known tile's."""
    ordered = sorted(live, key=lambda address: address not in known)
    return {address: to_box(live[address]["at"], live[address]["size"]) for address in ordered}


def to_box(at: list[int], size: list[int]) -> Box:
    return at[0], at[1], at[0] + size[0], at[1] + size[1]


def build_tree(boxes: dict[str, Box], options: Options = DEFAULTS) -> Tree | None:
    """The splits that give these boxes, or None when no straight line parts them. Boxes that
    coincide are one tile, and each lies inside its share of the area by the border."""
    border = options.border
    tiles: dict[Box, str] = {}
    for address, box in boxes.items():
        tiles.setdefault(box, address)
    left, top, right, bottom = (pick(box[i] for box in tiles) for i, pick in enumerate((min, min, max, max)))
    fit = split_tiles(tiles, (left - border, top - border, right + border, bottom + border), options, {})
    return fit[1] if fit else None


def split_tiles(
    tiles: dict[Box, str], area: Box, options: Options, seen: dict[frozenset[Box], Fit | None]
) -> Fit | None:
    if len(tiles) == 1:
        return 0, next(iter(tiles.values()))
    key = frozenset(tiles)
    if key not in seen:
        seen[key] = min(find_splits(tiles, area, options, seen), key=lambda fit: fit[0], default=None)
    return seen[key]


def find_splits(
    tiles: dict[Box, str], area: Box, options: Options, seen: dict[frozenset[Box], Fit | None]
) -> Iterator[Fit]:
    """Every way to split the area in two, the most even first. A grid can be split either way."""
    lines = list(find_lines(set(tiles), area))
    # Tiles on both sides of the split all end a whole gap apart. Past ends that only nearly
    # line up, less than that is clear.
    widest = max((line.gap for line in lines), default=0)
    for line in sorted(lines, key=lambda line: abs(line.ratio - 1)):
        if line.gap < widest - GAP_SLACK:
            continue
        rest = {box: name for box, name in tiles.items() if box not in line.before}
        before = {box: tiles[box] for box in line.before}
        first = split_tiles(before, cut(area, line.axis + 2, line.at), options, seen)
        second = split_tiles(rest, cut(area, line.axis, line.at), options, seen)
        if first is not None and second is not None:
            ratio = min(MAX_RATIO, max(MIN_RATIO, line.ratio))
            changed = (ratio != line.ratio) + (line.axis != get_own_axis(area, options.width_multiplier))
            yield first[0] + second[0] + changed, Split(line.axis, ratio, first[1], second[1])


def get_own_axis(area: Box, width_multiplier: float) -> int:
    """How Dwindle splits this area itself, at every change, unless preserve_split is on."""
    return int((area[3] - area[1]) * width_multiplier > area[2] - area[0])


def find_lines(boxes: set[Box], area: Box) -> Iterator[Line]:
    """Every straight line across the area that no box lies on."""
    for axis in (0, 1):
        ordered = sorted(boxes, key=lambda box: (box[axis], box))
        for count in range(1, len(ordered)):
            before = ordered[:count]
            end, start = max(box[axis + 2] for box in before), ordered[count][axis]
            if start - end >= -OVERLAP_SLACK:
                at = (end + start) // 2
                ratio = 2 * (at - area[axis]) / max(1, area[axis + 2] - area[axis])
                yield Line(axis, at, start - end, ratio, frozenset(before))


def cut(area: Box, edge: int, line: int) -> Box:
    edges = list(area)
    edges[edge] = line
    return edges[0], edges[1], edges[2], edges[3]


def keep_tiles(tree: Tree, addresses: set[str]) -> Tree | None:
    """Without the tiles that are not there: Dwindle gives a closed tile's room to its neighbour."""
    if isinstance(tree, str):
        return tree if tree in addresses else None
    first, second = keep_tiles(tree.first, addresses), keep_tiles(tree.second, addresses)
    if first is None or second is None:
        return second if first is None else first
    return tree._replace(first=first, second=second)


def is_same_tree(a: Tree | None, b: Tree | None) -> bool:
    if isinstance(a, Split) and isinstance(b, Split):
        return (
            a.axis == b.axis
            and abs(a.ratio - b.ratio) <= RATIO_SLACK
            and is_same_tree(a.first, b.first)
            and is_same_tree(a.second, b.second)
        )
    return a == b


def list_tiles(tree: Tree) -> list[str]:
    return [tree] if isinstance(tree, str) else list_tiles(tree.first) + list_tiles(tree.second)


def get_corner_tile(tree: Tree) -> str:
    """The top left one, which holds the whole of `tree` until it is split."""
    while not isinstance(tree, str):
        tree = tree.first
    return tree


def list_splits(tree: Tree) -> Iterator[tuple[str, str, Split]]:
    """(tile to split, tile to open on it, split), the outermost first."""
    if isinstance(tree, str):
        return
    yield get_corner_tile(tree.first), get_corner_tile(tree.second), tree
    yield from list_splits(tree.first)
    yield from list_splits(tree.second)


def rebuild(tree: Split, live: dict[str, hypr.Client]) -> None:
    """In one request, so nothing is drawn in between: every tile but the first is lifted off the
    layout, then set down on the tile it was split from. A tile of no saved place goes down last."""
    splits = list(list_splits(tree))
    corner = get_corner_tile(tree)
    known = set(list_tiles(tree))
    # Floating one tab of a group floats the group.
    tabs = {tab for address in known for tab in live[address].get("grouped") or []}
    others = [a for a in live if a not in known | tabs]
    others = [a for i, a in enumerate(others) if not set(live[a].get("grouped") or []) & set(others[:i])]
    lines = [unset_fullscreen(address) for address, c in live.items() if c.get("fullscreen")]
    lines += [set_floating(address, True) for address in (*(known - {corner}), *others)]
    for target, opened, split in splits:
        lines += [
            focus(target),
            f"hl.dsp.layout('preselect {'rd'[split.axis]}')",
            set_floating(opened, False),
            f"hl.dsp.layout('splitratio {split.ratio:.4f} exact')",
        ]
    lines += [set_floating(address, False) for address in others]
    # pcall: one Hyprland rejects must not keep the rest from being set down again.
    calls = ", ".join(f"function() hl.dispatch({line}) end" for line in lines)
    try:
        hypr.eval_lua(f"for _, step in ipairs({{ {calls} }}) do pcall(step) end")
    finally:
        retile_lifted(live)


def retile_lifted(live: dict[str, hypr.Client]) -> None:
    lifted = [c for c in hypr.query("clients") if c["address"] in live and c.get("floating")]
    for client in lifted:
        warn(f"{client['class']} {client['address']} was left floating; tiling it")
        hypr.dispatch(set_floating(client["address"], False))


def focus(address: str) -> str:
    return f"hl.dsp.focus({{ window = {hypr.quote_window(address)} }})"


def set_floating(address: str, on: bool) -> str:
    action = "on" if on else "off"
    return f"hl.dsp.window.float({{ action = '{action}', window = {hypr.quote_window(address)} }})"


def unset_fullscreen(address: str) -> str:
    window = hypr.quote_window(address)
    return (
        f"hl.dsp.window.fullscreen_state({{ internal = 0, client = 0, action = 'set', window = {window} }})"
    )


def read_options() -> Options:
    border = hypr.read_option("general:border_size").get("int")
    multiplier = hypr.read_option("dwindle:split_width_multiplier").get("float")
    return Options(
        border if isinstance(border, int) else DEFAULTS.border,
        multiplier if isinstance(multiplier, (int, float)) else DEFAULTS.width_multiplier,
    )
