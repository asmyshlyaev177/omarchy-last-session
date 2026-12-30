"""The variables an agent ran with that decide which settings it reads and what it may do."""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping

from omarchy_last_session import hypr, proc
from omarchy_last_session.agent_options import SWITCH_WORDS

# Where an agent looks for its settings when no variable of its own says it.
SHARED = {"HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"}
PREFIXES = {
    "agy": ("AGY_", "ANTIGRAVITY_", "GEMINI_"),
    "claude": ("CLAUDE_",),
    "codex": ("CODEX_",),
    "copilot": ("COPILOT_",),
    "grok": ("GROK_",),
    "kilo": ("KILO_", "OPENCODE_"),
    "opencode": ("OPENCODE_",),
    "pi": ("PI_",),
}
# By name and not one by one, so that a variable an update adds counts too (names read from the
# programs of 2026-12-30).
DECIDES = re.compile(
    r"(_HOME|(AGENT|SESSION)_DIR|_ONLY)$"
    r"|ALLOW|APPROV|CONFIG|OFFLINE|PERMISSION|POLICY|RESTRICT|SAFE|SANDBOX|SPAWN|TRUST"
)
# What is kept goes on a command line, which every user can read. Without a key an agent can do less.
SECRET = re.compile(r"AUTH|KEY|PASSWORD|SECRET|TOKEN")
NAMES_A_PATH = re.compile(r"(HOME|DIR|PATH|CONFIG)$")
WORD = re.compile(r"[\w.:-]*")
# Empty after a reboot, and an agent whose settings are gone starts with the default ones.
PER_BOOT = ("/tmp/", "/run/", "/dev/", "/proc/")


def find_changes(agent: str, environ: Mapping[str, str], given: Iterable[str] = ()) -> list[str] | None:
    """What `env` needs to give an agent the settings it has in environ, when the login and given,
    arguments of `env` as well, do not. None when a setting cannot be kept."""
    if not environ:
        return None
    # Hyprland starts the agent again, whoever saves. Its own configuration can add variables,
    # which /proc does not show and the daemon it started has.
    starts = [apply(given, start) for start in (read_login(), os.environ) if start]
    names = {name for variables in (environ, *starts) for name in variables if is_setting(agent, name)}
    changes: list[str] = []
    for name in sorted(names):
        value = environ.get(name)
        if all(start.get(name) == value for start in starts):
            continue
        if value is None:
            changes = ["-u", name, *changes]
        elif can_keep(name, value):
            changes.append(f"{name}={value}")
        else:
            return None
    return changes


def read_login() -> dict[str, str]:
    compositor = hypr.read_compositor_pid()
    return {} if compositor is None else proc.read_environ(compositor)


def apply(arguments: Iterable[str], environ: Mapping[str, str]) -> dict[str, str]:
    """environ as `env` hands it on with these arguments."""
    result = dict(environ)
    is_name = False
    for arg in arguments:
        name, assigns, value = arg.partition("=")
        if is_name:
            result.pop(arg, None)
        elif assigns:
            result[name] = value
        is_name = arg == "-u" and not is_name
    return result


def is_setting(agent: str, name: str) -> bool:
    # What Omarchy's wrapper pins the account with, empty for the main one.
    if name in SHARED or name == f"OMARCHY_AGENT_{agent.upper()}_HOME":
        return True
    return name.startswith(PREFIXES[agent]) and bool(DECIDES.search(name)) and not SECRET.search(name)


def can_keep(name: str, value: str) -> bool:
    if not value or value.lower() in SWITCH_WORDS or is_lasting_path(value):
        return True
    # A relative path would be looked for from another directory.
    return not NAMES_A_PATH.search(name) and WORD.fullmatch(value) is not None


def is_lasting_path(value: str) -> bool:
    return (
        os.path.isabs(value)
        and os.path.exists(value)
        and not (os.path.realpath(value) + "/").startswith(PER_BOOT)
    )
