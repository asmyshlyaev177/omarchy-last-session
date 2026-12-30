"""The sweep: watches the windows that turn up after launch, then pairs and places them."""

from __future__ import annotations

import dataclasses
import time

from omarchy_last_session import config, hypr, log
from omarchy_last_session.restore import pairing, placement, titles
from omarchy_last_session.session import SavedWindow


def sweep(
    pending: list[SavedWindow], seen: set[str], origins: hypr.Origins
) -> tuple[list[pairing.Pairing], list[SavedWindow]]:
    """Place the windows that escaped their exec_cmd rule, which tracks the
    spawned pid and so misses forking and single-instance apps. Returns the
    (entry, address) pairs placed and the entries that never got a window."""
    pending = list(pending)
    placed: list[pairing.Pairing] = []
    watched: dict[str, Sighting] = {}
    deadline = time.time() + config.SWEEP_TIMEOUT
    closed: list[SavedWindow] = []
    while pending:
        time.sleep(1)
        now = time.time()
        if now >= deadline:
            break
        place_arrivals(placed, closed, pending, seen, origins, watched, now, deadline)
    place_arrivals(placed, closed, pending, seen, origins)
    return placed, pending


@dataclasses.dataclass
class Sighting:
    """A window the sweep has yet to pair: when it turned up, its title at the
    last pass, and whether that title had stopped changing by then."""

    first_seen: float
    title: str
    is_settled: bool = False


def place_arrivals(
    placed: list[pairing.Pairing],
    closed: list[SavedWindow],
    pending: list[SavedWindow],
    seen: set[str],
    origins: hypr.Origins,
    watched: dict[str, Sighting] | None = None,
    now: float = 0,
    deadline: float = 0,
) -> None:
    """Reconcile closed splash screens before another app can claim their replacements.
    The last pass takes arrivals even if their titles have not settled."""
    clients = hypr.get_managed_clients()
    closed.extend(entry for entry, address in placed if address not in clients)
    placed[:] = [(entry, address) for entry, address in placed if address in clients]
    candidates = [*pending, *closed]
    ready = {
        address: client
        for address, client in clients.items()
        if address not in seen
        and len(client.get("grouped") or []) <= 1
        and pairing.find_candidates(candidates, client)
    }
    if watched is not None:
        watch_titles(ready, watched, now)
        ready = find_ready_windows(candidates, ready, watched, now, deadline)
    for entry, address in pairing.pair_arrivals(pending, ready, closed):
        source = pending if any(entry is w for w in pending) else closed
        source.pop(next(i for i, w in enumerate(source) if w is entry))
        seen.add(address)
        place_arrival(entry, address, ready[address], origins)
        placed.append((entry, address))


def watch_titles(in_play: dict[str, hypr.Client], watched: dict[str, Sighting], now: float) -> None:
    """Logs each window turning up and each title change after it, never the title itself: the
    journal is readable beyond this user, and a terminal's title is often its command line."""
    for address, client in in_play.items():
        cls, title, before = client.get("class", ""), client.get("title", ""), watched.get(address)
        if before is None:
            log(f"{cls} {address} turned up on workspace {client['workspace'].get('id')}")
            watched[address] = Sighting(now, title)
            continue
        if title != before.title:
            log(f"{cls} {address} changed its title")
        watched[address] = Sighting(before.first_seen, title, titles.has_title_settled(before.title, title))


def find_ready_windows(
    pending: list[SavedWindow],
    in_play: dict[str, hypr.Client],
    watched: dict[str, Sighting],
    now: float,
    deadline: float,
) -> dict[str, hypr.Client]:
    """The windows to pair this pass: all of a class together, once titles can
    tell them apart or TITLE_SETTLE has passed since the last of them turned up."""
    ready: dict[str, hypr.Client] = {}
    for cls, rivals in group_by_class(in_play).items():
        wanted = len(
            {index for client in rivals.values() for index in pairing.find_candidates(pending, client)}
        )
        unsettled = sum(not watched[address].is_settled for address in rivals)
        if can_tell_apart(len(rivals), wanted, unsettled):
            ready.update(rivals)
            continue
        waited = now - max(watched[address].first_seen for address in rivals)
        if waited >= config.TITLE_SETTLE or now >= deadline - 1:
            log(
                f"waited {waited:.0f} s for {cls} windows: {len(rivals)} of {wanted} turned up,"
                f" {unsettled} still changing titles"
            )
            ready.update(rivals)
    return ready


def can_tell_apart(windows: int, entries: int, unsettled: int) -> bool:
    """Once every rival has turned up and its title has settled. A lone window
    with one entry to take has nothing to be told apart from."""
    return (windows == 1 and entries == 1) or (windows >= entries and unsettled == 0)


def group_by_class(clients: dict[str, hypr.Client]) -> dict[str, dict[str, hypr.Client]]:
    classes: dict[str, dict[str, hypr.Client]] = {}
    for address, client in clients.items():
        classes.setdefault(client.get("class", ""), {})[address] = client
    return classes


def place_arrival(entry: SavedWindow, address: str, client: hypr.Client, origins: hypr.Origins) -> None:
    fixing = placement.is_out_of_place(entry, client, origins)
    log(describe_pairing(entry, address, client, fixing))
    if fixing:
        placement.place_window(entry, address, origins, floating=bool(client.get("floating")))


def describe_pairing(entry: SavedWindow, address: str, client: hypr.Client, fixing: bool) -> str:
    command, title, _ = pairing.score_fit(entry, client, pairing.get_client_argv(client))
    return (
        f"{client.get('class', '')} {address} on workspace {client['workspace'].get('id')}"
        f" is the saved window from workspace {entry['workspace'].get('id')}"
        f" (command {command}, title {title:.2f}); {'placing it' if fixing else 'already in place'}"
    )
