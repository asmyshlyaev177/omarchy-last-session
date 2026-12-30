"""omarchy-last-session: reopen your last session's windows on login. Omarchy / Hyprland 0.55+.

save     - snapshot every mapped window (workspace, geometry, relaunch command)
shutdown - save, then let session-keeping apps exit cleanly; optional, for a
           power menu action wired to run it first
restore  - relaunch every saved window silently on its original workspace;
           with --login, as the shell runs it, only once per Hyprland session
daemon   - save when Hyprland reports a window moving, so a power button, a
           crash or the power menu costs a few seconds of changes at most
config   - open the config file in your editor; the daemon picks an edit up
           within a minute
menu     - print the rows for ~/.config/omarchy/extensions/omarchy-menu.jsonc:
           the config file under Setup > Config, and Omarchy's own Logout,
           Reboot and Shutdown rows, each running shutdown first
hyprland - print the lines for the end of ~/.config/hypr/hyprland.lua that run
           shutdown first on every omarchy-system call, also from the reboot
           Omarchy offers after an update

Config lives in $XDG_CONFIG_HOME/omarchy/last-session.ini, written with every default
and a comment on each the first time the plugin runs.
State lives in $XDG_STATE_HOME/omarchy-last-session, or the state_dir set there.
Skip the next restore:   touch <state dir>/disabled
"""

from __future__ import annotations

import json
import os
import re
import shlex
import signal
import sys
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from typing import cast

from omarchy_last_session import agent_start, config, hypr, log, restore, session, state, warn
from omarchy_last_session.restore import launch

# Omarchy's own: opens the user's editor and shows a toast, as the Config menu entries do.
CONFIG_EDITOR = "omarchy-launch-config-editor"
MENU_ICON = "󰁯"
# Omarchy's own menu, under OMARCHY_PATH or the path Omarchy itself falls back to.
OMARCHY_MENU = "default/omarchy/omarchy-menu.jsonc"
OMARCHY_DEFAULT_PATH = "/usr/share/omarchy"
# What Omarchy's Logout, Reboot and Shutdown rows run. The rows are found by it,
# since their ids, icons and labels are Omarchy's to change. Omarchy 4.5.0 turned
# omarchy-system-<verb> into omarchy-system <verb>; both match, so `menu` works on either.
POWER_ACTION = re.compile(r"omarchy-system[ -](logout|reboot|shutdown)")
# Passed by Service.qml: the shell runs restore at every start, so only that run
# is held to once per Hyprland session.
LOGIN_OPTION = "--login"


@contextmanager
def snapshot_lock() -> Generator[None, None, None]:
    fd = state.lock_private(config.SESSION_FILE + ".lock")
    try:
        yield
    finally:
        os.close(fd)


def set_shutdown_snapshot_guard(signature: str) -> None:
    path = config.SESSION_FILE + ".shutdown"
    if signature:
        state.write_private(path, signature)
    else:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass


def shutdown_snapshot_is_guarded() -> bool:
    """While this login is shutting down. A cancelled power action leaves the guard behind,
    so it lapses with age rather than stopping the daemon's saves for the rest of the login."""
    signature = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
    if not signature:
        return False
    try:
        with state.open_private(config.SESSION_FILE + ".shutdown") as guard:
            age = time.time() - os.fstat(guard.fileno()).st_mtime
            # A clock set back makes the age negative; saving again is the safe side.
            return guard.read() == signature and 0 <= age < config.SHUTDOWN_GUARD_SECONDS
    except FileNotFoundError:
        return False


def run_save() -> None:
    with snapshot_lock():
        count = session.save_session()
        set_shutdown_snapshot_guard("")
    print(f"saved {count} windows to {config.SESSION_FILE}")


def run_shutdown() -> None:
    """One power action can run this twice, through a menu row and through shim/omarchy-system, and
    a second press runs it again. The apps it quit are gone by then, so only the first one saves."""
    # Looked up under the lock: the first one may still be saving.
    with snapshot_lock():
        if has_shutdown_snapshot():
            # From now on again: the old guard could lapse while the windows close.
            hold_off_daemon()
        else:
            save_shutdown_snapshot()
    quit_apps()


def has_shutdown_snapshot() -> bool:
    try:
        return shutdown_snapshot_is_guarded()
    except (OSError, UnicodeDecodeError) as e:
        warn(f"could not tell whether the desktop is saved already: {e}")
        # The daemon cannot tell either and has stopped saving, so a recent snapshot is most likely
        # from a shutdown just now, and an old one may be from any time.
        return is_recent(config.SESSION_FILE)


def is_recent(path: str) -> bool:
    try:
        return 0 <= time.time() - os.stat(path).st_mtime < config.SHUTDOWN_GUARD_SECONDS
    except OSError:
        return False


def save_shutdown_snapshot() -> None:
    print(f"saved {session.save_session()} windows")
    hold_off_daemon()
    try:
        session.copy_session_to(config.LAST_SHUTDOWN_FILE)
    except OSError as e:
        warn(f"could not keep a copy: {e}")


def hold_off_daemon() -> None:
    # Without the guard the daemon may overwrite the snapshot, but the apps must still quit.
    try:
        set_shutdown_snapshot_guard(os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", ""))
    except OSError as e:
        warn(f"could not hold off the daemon's saves: {e}")


def quit_apps() -> None:
    stubborn = session.quit_session_keeping_apps()
    if stubborn:
        print(f"{len(stubborn)} app(s) did not exit in time")
    else:
        print("session-keeping apps exited cleanly")


def run_restore(options: list[str]) -> int | None:
    if options not in ([], [LOGIN_OPTION]):
        return print_usage()
    restore.restore_session(is_login=options == [LOGIN_OPTION])
    return None


def run_daemon() -> None:
    time.sleep(config.DAEMON_INITIAL_DELAY)
    scheduler = session.SaveScheduler()
    events = hypr.open_event_stream()
    while hypr.wait_for_placement_change(events, save_if_due(scheduler)):
        pass


def run_config() -> int:
    try:
        os.execvp(CONFIG_EDITOR, [CONFIG_EDITOR, config.CONFIG_FILE])
    except FileNotFoundError:
        warn(f"{CONFIG_EDITOR} is not on PATH, so open the file yourself: {config.CONFIG_FILE}")
        return 1


def run_menu() -> int:
    path = os.path.join(os.environ.get("OMARCHY_PATH") or OMARCHY_DEFAULT_PATH, OMARCHY_MENU)
    try:
        power_rows = read_power_rows(path)
    except (OSError, ValueError) as e:
        warn(f"could not read Omarchy's menu {path}: {e}")
        return 1
    if not power_rows:
        warn(f"no row in Omarchy's menu {path} runs omarchy-system logout, reboot or shutdown")
        return 1
    print(render_menu_rows(tilde(config.PLUGIN_DIR), power_rows), end="")
    return 0


def run_hyprland() -> None:
    print(render_hyprland_lines(tilde(config.SHIM_DIR)), end="")


def render_hyprland_lines(shim_dir: str) -> str:
    """Lua for the user's Hyprland config. loadfile returns nil for a missing file, so the
    lines do nothing once the plugin is removed."""
    if shim_dir.startswith("~/"):
        folder = f'os.getenv("HOME") .. {hypr.quote_lua(shim_dir[1:])}'
    else:
        folder = hypr.quote_lua(shim_dir)
    return (
        "-- omarchy-last-session: save before every logout, reboot and shutdown.\n"
        "do\n"
        f"  local shim = {folder}\n"
        "  local put_first = loadfile(shim .. '/path.lua')\n"
        "  if put_first then put_first(shim) end\n"
        "end\n"
    )


def read_power_rows(path: str) -> dict[str, dict[str, object]]:
    """Omarchy's rows that run a power command, by id, read as its menu reads
    them: whole-line comments and trailing commas dropped."""
    with open(path, encoding="utf-8") as f:
        text = re.sub(r"^\s*//[^\n]*(\n|$)", "", f.read(), flags=re.MULTILINE)
    rows = as_json_object(json.loads(re.sub(r",(\s*[}\]])", r"\1", text)))
    if rows is None:
        raise ValueError("not a JSON object")
    power_rows: dict[str, dict[str, object]] = {}
    for row_id, value in rows.items():
        row = as_json_object(value)
        if row is None:
            continue
        action = row.get("action")
        if isinstance(action, str) and POWER_ACTION.fullmatch(action):
            power_rows[row_id] = row
    return power_rows


def as_json_object(value: object) -> dict[str, object] | None:
    """A decoded JSON object, whose keys are always strings; None for any other value."""
    return cast(dict[str, object], value) if isinstance(value, dict) else None


def render_menu_rows(root: str, power_rows: dict[str, dict[str, object]]) -> str:
    """JSONC rows for the user's menu file. The config row hides itself while
    the plugin directory is gone: the directory outlives any move of the
    launcher inside it. The power rows replace Omarchy's own, so they never
    hide; without the plugin they skip straight to powering off."""
    launcher = f"{root}/bin/omarchy-last-session"
    rows: dict[str, dict[str, object]] = {
        "setup.config.last-session": {
            "icon": MENU_ICON,
            "label": "Last Session",
            "when": f"[[ -d {root} ]]",
            "action": f"{launcher} config",
        }
    }
    for row_id, row in power_rows.items():
        # Every other field is copied: Omarchy's menu fills in whatever a row leaves
        # out, with no icon and the row's id as its label.
        rows[row_id] = {**row, "action": f"[[ -x {launcher} ]] && {launcher} shutdown; {row['action']}"}
    return "".join(f"  {format_json(row_id)}: {format_json(row)},\n" for row_id, row in rows.items())


def format_json(value: object) -> str:
    """On one line and with the icons as they are, as Omarchy writes its menu."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def tilde(path: str) -> str:
    """~ for the home directory, which the menu's bash expands, so the rows read
    the same on every machine."""
    home = os.path.expanduser("~")
    return "~" + path[len(home) :] if path == home or path.startswith(home + os.sep) else path


def save_if_due(scheduler: session.SaveScheduler) -> float:
    """Returns how long the daemon may sleep before looking again."""
    try:
        if config.reload_if_changed():
            log(f"reloaded {config.CONFIG_FILE}")
        with snapshot_lock():
            if shutdown_snapshot_is_guarded():
                return config.SAVE_INTERVAL
            # Taken once the lock is held, so a wait for it does not count as quiet.
            now = time.monotonic()
            if scheduler.is_due(hypr.get_layout(), now):
                session.save_session()
                scheduler.mark_saved(now)
        return scheduler.seconds_until_recheck(time.monotonic())
    except Exception as e:
        warn(f"save failed: {e}")
        return config.SAVE_INTERVAL


# Each takes the arguments after its name; only restore has any.
def run_exec(args: list[str]) -> int:
    """Becomes the command a launch file holds, under the pid Hyprland started it with."""
    if len(args) != 1:
        return print_usage()
    try:
        argv = shlex.split(launch.take_launch_file(args[0]))
    except (OSError, UnicodeDecodeError, ValueError) as e:
        warn(f"cannot launch a saved window: {e}")
        return 1
    if not argv:
        warn("cannot launch a saved window: its command is empty")
        return 1
    # Python ignores both, and an ignored signal stays ignored across exec, in the app and
    # every shell it starts.
    for ignored in (signal.SIGPIPE, signal.SIGXFSZ):
        signal.signal(ignored, signal.SIG_DFL)
    try:
        os.execvp(argv[0], argv)
    except OSError as e:
        # Its program's name only: the arguments are the user's own, as private as the snapshot.
        warn(f"cannot launch {os.path.basename(argv[0])}: {e.strerror}")
    return 127


COMMANDS: dict[str, Callable[[list[str]], int | None]] = {
    "save": lambda _: run_save(),
    "shutdown": lambda _: run_shutdown(),
    "restore": run_restore,
    "daemon": lambda _: run_daemon(),
    "config": lambda _: run_config(),
    "menu": lambda _: run_menu(),
    "hyprland": lambda _: run_hyprland(),
    # Not for people: what Hyprland starts for each window restore launches.
    launch.EXEC_COMMAND: run_exec,
    # Nor this one, which a saved command has for an agent.
    agent_start.COMMAND: agent_start.run,
}


def print_usage() -> int:
    print((__doc__ or "").strip(), file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    command = COMMANDS.get(args[0]) if args else None
    if command is None:
        return print_usage()
    config.ensure_file()
    return command(args[1:]) or 0
