"""Which live window is which saved entry, by command line, then title, then workspace."""

from __future__ import annotations

import os
import shlex
from collections.abc import Sequence

from omarchy_last_session import config, hypr, proc, relaunch
from omarchy_last_session.restore import titles
from omarchy_last_session.session import SavedWindow

# A saved entry and the address of the live window it turned out to be.
Pairing = tuple[SavedWindow, str]
# Command, title, then workspace: compared in that order, the first that differs decides.
Fit = tuple[int, float, bool]


def pair_arrivals(
    pending: list[SavedWindow], arrivals: dict[str, hypr.Client], closed: Sequence[SavedWindow] = ()
) -> list[Pairing]:
    """(entry, address) pairs, the closest fit first: paired in the order Hyprland
    listed them, a window that barely fitted an entry took it from one that fitted it well.
    A closed entry had its window already, and only another of the same app replaces that."""
    entries = [*pending, *closed]
    fits: list[tuple[Fit, str, int]] = []
    for address, client in arrivals.items():
        live_argv, cls = get_client_argv(client), client.get("class", "")
        candidates = find_candidates(pending, client)
        replaced = [i for i in find_candidates(closed, client) if is_same_app(closed[i]["class"], cls)]
        if replaced:
            # Rather its own app's closed entry than another app's that shares its program.
            candidates = [i for i in candidates if is_same_app(pending[i]["class"], cls)]
        candidates += [len(pending) + i for i in replaced]
        fits += [(score_fit(entries[i], client, live_argv), address, i) for i in candidates]
    pairs: list[Pairing] = []
    paired_addresses: set[str] = set()
    paired_entries: set[int] = set()
    for _, address, index in sorted(fits, key=lambda fit: fit[0], reverse=True):
        if address in paired_addresses or index in paired_entries:
            continue
        paired_addresses.add(address)
        paired_entries.add(index)
        pairs.append((entries[index], address))
    return pairs


def find_candidates(pending: Sequence[SavedWindow], client: hypr.Client) -> list[int]:
    """Indexes of the entries a window may be: of its class, or else of its program,
    since Chromium reports chromium-browser when relaunched from a command line. A web app's
    class names the app, and its program is the browser's, which every other one shares."""
    cls = client.get("class", "")
    by_class = [i for i, win in enumerate(pending) if win["class"] == cls]
    if by_class or relaunch.match_web_app(cls):
        return by_class
    program = get_program_name_of(get_client_argv(client))
    # On the shared runtime a matching binary says nothing about app identity.
    if program == "electron" or (program.startswith("electron") and program[8:].isdigit()):
        return []
    return [
        i
        for i, win in enumerate(pending)
        if program
        and not relaunch.match_web_app(win["class"])
        and get_program_name(win.get("cmd", "")) == program
    ]


def is_same_app(cls: str, other: str) -> bool:
    """By class alone, where a Chromium browser has several: a program can be one that many apps
    run on, such as electron."""
    browser = config.CHROMIUM_BROWSERS.get(cls)
    return cls == other or (browser is not None and browser == config.CHROMIUM_BROWSERS.get(other))


def score_fit(win: SavedWindow, client: hypr.Client, live_argv: list[str]) -> Fit:
    """Command first, so two browsers on different profiles stay apart, then
    title, then workspace. A browser opens its windows wherever it likes, so
    trusting the workspace sooner fills two into each other's places."""
    return (
        score_command_match(win.get("cmd", ""), live_argv),
        titles.score_title_likeness(win.get("title", ""), client.get("title", "")),
        win["workspace"].get("id") == client["workspace"].get("id"),
    )


def score_command_match(cmd: str, live_argv: list[str]) -> int:
    """2 for the same command line, 1 for the same program, else 0. The restore
    flag is the plugin's own addition and is ignored."""
    try:
        saved = shlex.split(cmd)
    except ValueError:
        saved = []
    if not saved or not live_argv:
        return 0
    ours = set(config.RESTORE_FLAGS.values())
    if set(saved) - ours == set(live_argv) - ours:
        return 2
    return int(os.path.basename(saved[0]) == os.path.basename(live_argv[0]))


def get_program_name(cmd: str) -> str:
    """The executable a command line starts with, without its path: an AppImage
    mounts somewhere new on every launch, and a desktop entry names no path."""
    try:
        return os.path.basename(shlex.split(cmd)[0]).lower()
    except (ValueError, IndexError):
        return ""


def get_program_name_of(argv: list[str]) -> str:
    return os.path.basename(argv[0]).lower() if argv else ""


def get_client_argv(client: hypr.Client) -> list[str]:
    """The window's process command line, unflattened the way save does."""
    return relaunch.unflatten_argv(proc.read_cmdline(client.get("pid", -1)) or [])
