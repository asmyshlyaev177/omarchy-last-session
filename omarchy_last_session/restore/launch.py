"""Launching the saved windows, each with exec rules for its workspace, floating geometry and pin."""

from __future__ import annotations

import glob
import os
import time

from omarchy_last_session import chromium, config, hypr, log, session, warn
from omarchy_last_session.restore import pairing, placement
from omarchy_last_session.session import SavedWindow

# Every launch has a file of its own, so concurrent restores never read or remove another's command.
LAUNCH_PREFIX, LAUNCH_SUFFIX = "launch.", ".cmd"
# A dispatch gives up within hyprctl's 10 s timeout, so an older file is a crashed run's leftover.
STALE_LAUNCH_AGE = 60


def sort_for_launch(windows: list[SavedWindow]) -> list[SavedWindow]:
    """Browsers first, then workspace by workspace, tiled before floating, left
    to right: the closest Hyprland's tiling gets to the old layout."""
    return sorted(
        windows,
        key=lambda w: (
            w["class"] not in config.CHROMIUM_BROWSERS,
            w["workspace"].get("id", 0),
            w["floating"],
            w["at"][0],
            w["at"][1],
        ),
    )


def launch_saved_windows(windows: list[SavedWindow], origins: hypr.Origins, running: set[str]) -> None:
    """Everything is launched before anything is waited for, so a slow app
    overlaps with the rest instead of holding up the queue. The exception is a
    web app of a browser still starting: launched first, it would start the
    browser without --restore-last-session, and Chromium ignores that flag once
    it is running, opening a new tab instead of the session."""
    remove_stale_launch_files()
    starting: set[str] = set()
    for win in windows:
        if not win["spawn"]:
            continue
        program = pairing.get_program_name(win["cmd"])
        if program in starting:
            starting.remove(program)
            wait_for_program(program)
        if win["class"] in config.CHROMIUM_BROWSERS and win["class"] not in running:
            chromium.mark_clean_exit(win["class"], win["cmd"])
            starting.add(program)
        exec_saved_command(win["cmd"], build_exec_rules(win, origins))
        log(f"launched {win['class']} onto workspace {hypr.format_workspace_selector(win['workspace'])}")
        time.sleep(config.SPAWN_STAGGER)


def exec_saved_command(cmd: str, rules: str) -> bool:
    """The compositor reads the command from an owner-only file, so it is in no request:
    hyprctl's arguments are readable by every user, and Hyprland's errors quote the Lua."""
    try:
        path = session.create_private(LAUNCH_PREFIX, LAUNCH_SUFFIX, cmd)
    except OSError as e:
        # Never in the Lua instead: that is the leak the file exists to prevent.
        warn(f"cannot write a launch file in {config.STATE_DIR}, so a window is not launched: {e}")
        return False
    try:
        return hypr.dispatch(f"hl.dsp.exec_cmd(io.open({hypr.quote_lua(path)}):read('a'), {rules})")
    finally:
        os.unlink(path)


def remove_stale_launch_files() -> None:
    cutoff = time.time() - STALE_LAUNCH_AGE
    for path in glob.glob(os.path.join(glob.escape(config.STATE_DIR), f"{LAUNCH_PREFIX}*{LAUNCH_SUFFIX}")):
        try:
            if os.lstat(path).st_mtime < cutoff:
                os.unlink(path)
        except FileNotFoundError:
            pass  # another run removed it first


def wait_for_program(program: str) -> bool:
    """Until a window of `program` maps, which means its process is up and
    takes further launches as its own, or BROWSER_START_TIMEOUT passes. The
    browser was not running, so any such window is the one just launched, or a
    web app of it that was already open and already takes them."""
    deadline = time.time() + config.BROWSER_START_TIMEOUT
    while time.time() < deadline:
        for client in hypr.get_managed_clients().values():
            if pairing.get_program_name_of(pairing.get_client_argv(client)) == program:
                return True
        time.sleep(0.25)
    log(f"{program} opened no window in {config.BROWSER_START_TIMEOUT} s, launching its web apps anyway")
    return False


def build_exec_rules(win: SavedWindow, origins: hypr.Origins) -> str:
    selector = hypr.format_workspace_selector(win["workspace"]) + " silent"
    rules = [f"workspace = {hypr.quote_lua(selector)}"]
    if win["floating"]:
        x, y = placement.get_saved_offset(win, origins)
        rules += ["float = true", f"move = {{{x}, {y}}}", f"size = {{{win['size'][0]}, {win['size'][1]}}}"]
    if win["pinned"]:
        rules.append("pin = true")
    return "{ " + ", ".join(rules) + " }"
