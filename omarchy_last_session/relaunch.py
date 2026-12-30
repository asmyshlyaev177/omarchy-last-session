"""Recover the command that reopens a window: from /proc, or failing that from
the app's .desktop entry."""

from __future__ import annotations

import glob
import os
import re
import shlex
import shutil
import urllib.parse
from collections.abc import Iterator

from omarchy_last_session import agent_start, agents, config, hypr, proc, profiles, sandbox

HOME = os.path.expanduser("~")
APP_FLAG = "--app="
APP_ID_FLAG = "--app-id="
# Flags that open one window as an app rather than the browser.
APP_FLAG_PREFIXES = (APP_FLAG, APP_ID_FLAG)
# Omarchy 4.6's omarchy-browser-prewarm starts the browser with no window and opens every window
# through it, so every window reports these; replayed, they reopen no window at all.
HIDDEN_START_FLAGS = ("--no-startup-window", "--keep-alive-for-test")
# The Wayland app id Chromium gives a window opened with --app=<url>: host and
# path joined by "_", every "/" turned into "_", then the profile directory.
WEB_APP_CLASS = re.compile(r"^(?:chrome|chromium|brave|msedge)-(?P<name>[^_/]+__.*)-(?P<profile>[^-]+)$")
# The one it gives a window of an app installed with the Install button, opened
# with --app-id=<id>: the app's 32-letter id, then the profile directory.
INSTALLED_APP_CLASS = re.compile(r"^(?:chrome|chromium|brave|msedge)-(?P<app_id>[a-p]{32})-(?P<profile>.+)$")

# Runs a program, then the shell named first. Both are arguments and never part of the script, so
# no shell reads a file name as code: fish and sh disagree on a backslash in quotes.
THEN_PROMPT = '"$@"; exec "$0"'


def find_launcher(cls: str) -> str | None:
    """The [launchers] program for this class, when it is installed."""
    program = config.LAUNCHERS.get(cls)
    return shutil.which(program) if program else None


def build_relaunch_command(
    client: hypr.Client, session_file: str | None = None, window_root: int | None = None
) -> str | None:
    """The shell command that recreates this window's process, or None. window_root is what this
    one window runs, when its process has others (find_window_roots)."""
    pid, cls = client["pid"], client.get("class", "")
    # A sandboxed process writes its own command line and picks its own class:
    # replayed on the host, either would run code outside the sandbox.
    if not proc.is_host_process(pid):
        return sandbox.build_sandbox_command(pid)
    launcher = find_launcher(cls)
    if launcher:
        return shlex.quote(launcher)
    if session_file:
        return shlex.join([config.TERMINALS[config.KITTY_CLASS][0], config.KITTY_SESSION_FLAG, session_file])
    if cls in config.TERMINALS:
        return build_terminal_command(pid if window_root is None else window_root, cls)
    argv = drop_per_run_args(unflatten_argv(read_relaunch_argv(pid)))
    match = match_web_app(cls)
    app_class, profile = profiles.resolve(cls, match, argv, pid) if match else (cls, None)
    if match and not profiles.is_launch_profile(profile, argv, pid):
        argv = list(map(drop_query, argv))
    argv = fit_launch_flags(argv, app_class)
    cmd = shlex.join(argv) if argv else ""
    if not is_replayable(cmd):
        cmd = find_desktop_command(cls) or ""
    cmd = fit_agent(cmd, client, window_root) or ""
    return add_restore_flag(cmd, cls) if cmd else None


def fit_agent(cmd: str, client: hypr.Client, window_root: int | None) -> str | None:
    """cmd with the agent its window shows as it runs now, or None when it would start one otherwise."""
    try:
        argv = shlex.split(cmd)
    except ValueError:
        return cmd  # a desktop entry's own mistake
    is_omarchys = client.get("class", "").startswith("org.omarchy.") or agents.TITLE_SCRIPT in argv
    if not argv or (is_omarchys and agents.is_installer(argv)):
        return None
    reopened = agents.reopen_window(argv, client["pid"], client.get("title", ""), window_root)
    # Unchanged, it keeps what quotes a desktop entry has.
    if reopened is None or reopened == argv:
        return cmd if reopened else None
    return shlex.join(reopened)


def read_relaunch_argv(pid: int) -> list[str]:
    """argv, with a mounted AppImage's binary swapped for the AppImage file,
    since the mount is gone after a reboot. A window Omarchy opened keeps its
    empty arguments, which an agent's option can have for a value."""
    exact = proc.read_arguments(pid) or []
    if agents.TITLE_SCRIPT in exact:
        return exact
    argv = proc.read_cmdline(pid) or []
    if not argv or not is_in_appimage_mount(argv[0]):
        return argv
    appimage = proc.read_environ(pid).get(config.APPIMAGE_ENV, "")
    if is_appimage_file(appimage):
        return [appimage] + argv[1:]
    return argv


def is_in_appimage_mount(path: str) -> bool:
    return path.startswith(config.APPIMAGE_MOUNT_PREFIX)


def is_appimage_file(path: str) -> bool:
    return os.path.isabs(path) and not is_in_appimage_mount(path) and is_runnable(path)


def fit_launch_flags(argv: list[str], cls: str) -> list[str]:
    """A Chromium browser is one process for all its windows, and its command
    line is that of the launch that started it: a web app's flag, the hidden
    start's, or a page. Every window drops them, and a web app window gets its
    own flag back from its class. The restored session has the page, which
    would open once more at each login, in whatever profile is opened then."""
    own = find_own_app_flag(cls, argv)
    if own is None and cls not in config.CHROMIUM_BROWSERS:
        return argv
    flags = profiles.read_flags(argv)
    kept = [arg for arg in flags if not arg.startswith(APP_FLAG_PREFIXES) and arg not in HIDDEN_START_FLAGS]
    if own is None and any(arg.startswith(APP_FLAG_PREFIXES) for arg in flags):
        # The web app's profile, and not the browser window's.
        kept = [arg for arg in kept if not profiles.SELECTS_PROFILE.match(arg)]
    return argv[:1] + kept + ([own] if own else [])


def find_own_app_flag(cls: str, argv: list[str]) -> str | None:
    """--app-id=<id> for a window of an installed app, --app=<url> for one opened by URL."""
    installed = INSTALLED_APP_CLASS.match(cls)
    if installed:
        return APP_ID_FLAG + installed["app_id"]
    url = find_web_app_url(cls, argv)
    return APP_FLAG + url if url else None


def find_web_app_url(cls: str, argv: list[str]) -> str | None:
    """The --app URL a web app window was opened with: the one on the command
    line when it names this window, else rebuilt from the class, which keeps
    the host and path and loses the scheme and whether a "_" was a "/"."""
    match = WEB_APP_CLASS.match(cls)
    if not match:
        return None
    for arg in argv:
        if arg.startswith(APP_FLAG) and get_web_app_name(arg[len(APP_FLAG) :]) == match["name"]:
            return arg[len(APP_FLAG) :]
    host, _, path = match["name"].partition("__")
    return f"https://{host}/{path.replace('_', '/')}"


def drop_query(arg: str) -> str:
    """A web app's flag without what its address can say of the account it was opened for."""
    return re.split("[?#]", arg)[0] if arg.startswith(APP_FLAG) else arg


def match_web_app(cls: str) -> re.Match[str] | None:
    return WEB_APP_CLASS.match(cls) or INSTALLED_APP_CLASS.match(cls)


def get_web_app_name(url: str) -> str:
    try:
        parts = urllib.parse.urlsplit(url)
        return f"{parts.hostname or ''}_{parts.path}".replace("/", "_")
    except ValueError:
        return ""


def find_window_roots(clients: list[hypr.Client]) -> dict[str, int]:
    """address -> what that window runs, for each window of a terminal process that has several.
    Searched whole, the process gave each of them the same program, and one conversation came back
    in all. Windows and what they run are matched in the order they were opened, so with more tabs
    or splits than windows some are left out, but none comes back twice."""
    windows: dict[int, list[hypr.Client]] = {}
    for client in clients:
        windows.setdefault(client["pid"], []).append(client)
    roots: dict[str, int] = {}
    for pid, shared in windows.items():
        is_terminal = any(client["class"] in config.TERMINALS for client in shared)
        if len(shared) < 2 or not (is_terminal or proc.list_terminal_sessions(pid)):
            continue
        opened = sorted(shared, key=lambda client: int(client.get("stableId", "0"), 16))
        # A sandboxed one keeps its place in the order, and nothing in it is replayed.
        sessions = [
            s if proc.is_host_process(s) else proc.NO_PROCESS for s in proc.list_terminal_sessions(pid)
        ]
        sessions += [proc.NO_PROCESS] * (len(opened) - len(sessions))
        roots.update(zip((client["address"] for client in opened), sessions))
    return roots


def build_terminal_command(pid: int, cls: str) -> str:
    """A terminal's command line says nothing about its contents: relaunch the TUI or agent it
    was running in that one's directory, else reopen in the shell's."""
    tui = proc.find_descendant(pid, config.TUI_PROGRAMS)
    tui_argv = read_tui_argv(tui) if tui is not None else []
    if tui is not None and tui_argv and agents.can_run_again(tui, tui_argv) and not agents.is_tool(tui, pid):
        return build_program_command(pid, cls, tui, tui_argv)
    agent = find_agent(pid)
    if agent is not None:
        return build_program_command(pid, cls, *agent)
    shell = proc.find_descendant(pid, config.SHELLS)
    cwd = (proc.read_cwd(shell) if shell else None) or proc.read_cwd(pid) or HOME
    binary, cwd_flag, _ = config.TERMINALS[cls]
    return shlex.join(build_terminal_argv(binary, cwd_flag, cwd))


def find_agent(top_pid: int) -> tuple[int, list[str]] | None:
    """The pid of the agent at or under top_pid, and what starts it again as it runs."""
    pid = agents.find_in_terminal(top_pid)
    command = None if pid is None else agents.build_start(pid, agent_start.EXIT)
    return None if pid is None or command is None else (pid, command)


def build_program_command(terminal_pid: int, cls: str, program_pid: int, program: list[str]) -> str:
    binary, cwd_flag, exec_flag = config.TERMINALS[cls]
    program = add_prompt(terminal_pid, program_pid, program)
    terminal = build_terminal_argv(binary, cwd_flag, proc.read_cwd(program_pid) or HOME)
    return shlex.join(terminal + ([exec_flag] if exec_flag else []) + program)


def add_prompt(top_pid: int, program_pid: int, program: list[str]) -> list[str]:
    """The program, and then the shell at or under top_pid whose prompt it was started at, so one
    that fails at restore leaves its window or pane, and the layout, in place."""
    for pid in [top_pid, *proc.iter_descendants(top_pid)]:
        shell = proc.read_comm(pid)
        if shell not in config.SHELLS or program_pid not in proc.iter_descendants(pid):
            continue
        argv = proc.read_cmdline(pid) or []
        if argv[1:3] == ["-c", THEN_PROMPT] and any(name in config.SHELLS for name in argv[3:4]):
            shell = argv[3]
        elif "-c" in argv:
            # A launcher's own `sh -c` closes with its program.
            continue
        return ["sh", "-c", THEN_PROMPT, shell, *program]
    return agent_start.with_shell(program)


def read_tui_argv(pid: int) -> list[str]:
    """Empty for a process that is gone, so the terminal falls back to its shell."""
    comm = proc.read_comm(pid)
    return drop_per_run_args(proc.read_cmdline(pid) or ([comm] if comm else []))


def drop_per_run_args(argv: list[str]) -> list[str]:
    """Without the arguments that point at nothing once the process is gone."""
    return [arg for arg in argv if not arg.startswith(config.PER_RUN_ARG_PREFIXES)]


def build_terminal_argv(binary: str, cwd_flag: str, cwd: str) -> list[str]:
    if cwd_flag.endswith("="):
        return [binary, cwd_flag + cwd]
    return [binary, cwd_flag, cwd]


def unflatten_argv(argv: list[str]) -> list[str]:
    """Chromium rewrites argv into one blob to set its process title. Split it
    back only when the first token runs, so real paths with spaces survive."""
    if len(argv) != 1 or " " not in argv[0]:
        return argv
    try:
        tokens = shlex.split(argv[0])
    except ValueError:
        return argv
    return profiles.rejoin_values(tokens) if tokens and is_runnable(tokens[0]) else argv


def is_runnable(path: str) -> bool:
    if os.sep in path:
        return os.path.isfile(path) and os.access(path, os.X_OK)
    return shutil.which(path) is not None


def is_replayable(cmd: str) -> bool:
    """False for what a reboot invalidates: an AppImage's temporary mount, and
    a D-Bus activation, which starts a service rather than a window."""
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        return False
    if not tokens or config.DBUS_SERVICE_FLAG in tokens:
        return False
    return not is_in_appimage_mount(tokens[0]) and is_runnable(tokens[0])


def add_restore_flag(cmd: str, cls: str) -> str:
    flag = config.RESTORE_FLAGS.get(cls)
    if not flag or flag in cmd:
        return cmd
    return f"{cmd} {flag}"


def normalize_class(cls: str) -> str:
    lowered = cls.lower()
    for prefix in config.CLASS_PREFIXES:
        if lowered.startswith(prefix):
            return lowered[len(prefix) :]
    return lowered


def find_desktop_command(cls: str) -> str | None:
    """Exec line of the .desktop entry for a window class, or None. An entry
    named after the class beats one that merely runs a program of that name:
    every game shortcut Steam writes runs steam, with the game's URL. One the menu
    hides comes after one it shows: an app may register a hidden entry of its own
    for its links, which skips the flags its package starts it with."""
    wanted = normalize_class(cls)
    hidden = by_program = None
    for path, entry in iter_desktop_entries():
        if wanted in get_desktop_entry_names(path, entry):
            if entry.get("nodisplay", "").lower() != "true":
                return entry["exec"]
            hidden = hidden or entry["exec"]
        elif by_program is None and wanted == get_desktop_entry_program(entry):
            by_program = entry["exec"]
    return hidden or by_program


def trusted_electron(cls: str) -> str | None:
    program = config.RESTARTED_ELECTRON.get(cls)
    if program and os.path.isabs(program) and is_runnable(program):
        return shlex.quote(program)
    return None


def restarted_electron(pid: int, cls: str) -> str | None:
    command = trusted_electron(cls)
    if (
        command
        and proc.is_restarted_electron(pid)
        and proc.read_program(pid) == config.RESTARTED_ELECTRON[cls]
    ):
        return command
    return None


def iter_desktop_entries() -> Iterator[tuple[str, dict[str, str]]]:
    """(path, entry) for every launchable .desktop file, user directories first. One there replaces
    a later one of its name, as in the menu."""
    seen: set[str] = set()
    for directory in config.DESKTOP_DIRS:
        for path in sorted(glob.glob(os.path.join(os.path.expanduser(directory), "*.desktop"))):
            name = os.path.basename(path)
            entry = read_desktop_entry(path)
            if entry.get("exec") and name not in seen:
                seen.add(name)
                yield path, entry


def get_desktop_entry_names(path: str, entry: dict[str, str]) -> set[str]:
    """The file name and StartupWMClass, either of which can name a class."""
    names = {os.path.basename(path).removesuffix(".desktop").lower()}
    if entry.get("startupwmclass"):
        names.add(entry["startupwmclass"].lower())
    return names


def get_desktop_entry_program(entry: dict[str, str]) -> str | None:
    """Basename of the program Exec runs, lowercased; None when unparsable."""
    try:
        return os.path.basename(shlex.split(entry["exec"])[0]).lower()
    except (ValueError, IndexError):
        return None


def read_desktop_entry(path: str) -> dict[str, str]:
    """Keys of [Desktop Entry], lowercased, with Exec's field codes stripped."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = [line.strip() for line in f]
    except OSError:
        return {}
    entry: dict[str, str] = {}
    in_section = False
    for line in lines:
        if line.startswith("["):
            in_section = line == "[Desktop Entry]"
        elif in_section and "=" in line:
            key, _, value = line.partition("=")
            entry.setdefault(key.strip().lower(), value.strip())
    if entry.get("exec"):
        entry["exec"] = config.DESKTOP_FIELD_CODES.sub("", entry["exec"]).strip()
    return entry
