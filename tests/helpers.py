"""Fixtures shared by the unit tests.

/proc and hyprctl are read through small named functions, so every test patches
those at the module that owns them (proc, hypr, config) and the code under
test sees the fake through the module attribute. Nothing mocks Hyprland itself.
"""

import contextlib
import io
import itertools
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from omarchy_last_session import (
    agent_environment,
    agent_start,
    chromium,
    config,
    conversations,
    hypr,
    notification,
    proc,
    relaunch,
    restore,
    session,
)
from omarchy_last_session.restore import launch, layout

# Brave's real command line, as Chromium reports it: one argument holding the
# whole thing, because it rewrites argv to set the process title.
BRAVE_BLOB = (
    "/opt/brave-bin/brave --ozone-platform=wayland "
    '--password-store=gnome-libsecret --enable-hardware-overlays=""'
)

_addresses = itertools.count(1)


def client(cls, pid=1234, **overrides):
    """A client as hyprctl reports it, with a fresh address."""
    base = {
        "class": cls,
        "pid": pid,
        "mapped": True,
        "title": "",
        "address": f"0x{next(_addresses):x}",
        "grouped": [],
        "workspace": {"id": 2, "name": "2"},
        "at": [0, 0],
        "size": [800, 600],
        "floating": False,
        "pinned": False,
        "fullscreen": 0,
        "monitor": 0,
    }
    base.update(overrides)
    return base


def saved_window(
    cls,
    ws=2,
    spawn=True,
    floating=False,
    at=(0, 0),
    size=(800, 600),
    pinned=False,
    fullscreen=0,
    cmd=None,
    monitor_name="",
):
    """A window entry as save writes it."""
    return {
        "class": cls,
        "title": "",
        "workspace": {"id": ws, "name": str(ws)},
        "at": list(at),
        "size": list(size),
        "floating": floating,
        "pinned": pinned,
        "fullscreen": fullscreen,
        "monitor": 0,
        "monitor_name": monitor_name,
        "cmd": cmd or f"/usr/bin/{cls}",
        "spawn": spawn,
    }


def live_window(cls, ws=2, at=(0, 0), size=(800, 600), members=0):
    """A client as the sweep sees it once restore has launched everything."""
    return {
        "class": cls,
        "workspace": {"id": ws},
        "at": list(at),
        "size": list(size),
        "grouped": ["0x0"] * members,
    }


def grouped_clients(*specs):
    """specs: (class, pid, group_key). Windows sharing a group_key are one
    Hyprland group, which reports every member's address on each member."""
    made = [client(cls, pid=pid) for cls, pid, _ in specs]
    by_group = {}
    for win, (_, _, key) in zip(made, specs):
        if key is not None:
            by_group.setdefault(key, []).append(win["address"])
    for win, (_, _, key) in zip(made, specs):
        win["grouped"] = list(by_group.get(key, []))
    return made


def pretend_runnable():
    """Brave's binary is not on every machine the suite runs on."""
    return mock.patch.object(relaunch, "is_runnable", return_value=True)


def pretend_host_process(test):
    """The suite's fake pids may be real processes of someone else on the
    machine it runs on, so every pid counts as this user's own, outside any sandbox."""
    patcher = mock.patch.object(proc, "is_host_process", return_value=True)
    patcher.start()
    test.addCleanup(patcher.stop)


TEXT_EDITOR_INFO = (
    "[Application]\nname=org.gnome.TextEditor\nruntime=runtime/org.gnome.Platform/x86_64/51\n\n"
    "[Instance]\ninstance-id=3189576737\nbranch=stable\narch=x86_64\n"
)


FLATPAK_CHILD_PID = 2960648


def write_flatpak_instance(
    runtime_dir,
    name="3189576737",
    mnt_namespace=4026533500,
    info=TEXT_EDITOR_INFO,
    child_pid=FLATPAK_CHILD_PID,
):
    """An instance directory as Flatpak 1.18 writes one under $XDG_RUNTIME_DIR/.flatpak; returns its path."""
    instance = os.path.join(runtime_dir, ".flatpak", name)
    os.makedirs(instance)
    with open(os.path.join(instance, "bwrapinfo.json"), "w") as f:
        json.dump(
            {"child-pid": child_pid, "mnt-namespace": mnt_namespace, "net-namespace": 1, "pid-namespace": 2},
            f,
        )
    with open(os.path.join(instance, "info"), "w") as f:
        f.write(info)
    return instance


def start_process(test, cmdline="cat", ignore_term=False):
    """A process whose command line reads `cmdline` in one piece, as Chromium's does, and which
    only the test can end while SIGTERM is ignored. It is killed and reaped when the test ends."""
    script = ('trap "" TERM; ' if ignore_term else "") + 'exec -a "$1" cat'
    process = subprocess.Popen(["bash", "-c", script, "bash", cmdline], stdin=subprocess.PIPE)
    test.addCleanup(process.wait)
    test.addCleanup(process.stdin.close)
    test.addCleanup(process.kill)
    deadline = time.time() + 5
    while proc.read_cmdline(process.pid) != [cmdline] and time.time() < deadline:
        time.sleep(0.01)
    return process


def write_executable(path, script=""):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write("#!/bin/sh\n" + script)
    os.chmod(path, 0o755)


def mode_of(path):
    """Permission bits of the path itself, a symlink included."""
    return stat.S_IMODE(os.lstat(path).st_mode)


def render_ini(sections):
    """Lists become comma separated values."""
    text = ""
    for name, entries in sections.items():
        text += f"[{name}]\n"
        for key, value in entries.items():
            text += f"{key} = {', '.join(value) if isinstance(value, list) else value}\n"
    return text


class ConfigFileCase(unittest.TestCase):
    """A config file of the test's own, absent until written, with the
    defaults back in force afterwards."""

    def setUp(self):
        self.config_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.config_dir.cleanup)
        # Registered before the patch so it runs after the patch is undone.
        self.addCleanup(config.reload)
        path = os.path.join(self.config_dir.name, "last-session.ini")
        patcher = mock.patch.object(config, "CONFIG_FILE", path)
        patcher.start()
        self.addCleanup(patcher.stop)
        config.reload()

    def write_config(self, content):
        """A string is written as it is. In a dict, a dict value is a table
        section of its own and everything else goes under [general]."""
        if not isinstance(content, str):
            general = {key: value for key, value in content.items() if not isinstance(value, dict)}
            tables = {key: value for key, value in content.items() if isinstance(value, dict)}
            content = render_ini({config.SECTION: general, **tables})
        with open(config.CONFIG_FILE, "w") as f:
            f.write(content)

    def reload_with(self, content):
        """Writes and reloads; returns what was warned."""
        self.write_config(content)
        with mock.patch.object(sys, "stderr", io.StringIO()) as err:
            config.reload()
        return err.getvalue()


class StateDirCase(unittest.TestCase):
    """A temporary state directory, patched into config for the test."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.use_state_dir(self.dir.name)
        pretend_host_process(self)
        self.patch(proc, "require_compositor", lambda: None)

    def use_state_dir(self, path):
        """Point every state path at path, which need not exist yet."""
        self.session = os.path.join(path, "session.json")
        self.disabled = os.path.join(path, "disabled")
        self.copy = os.path.join(path, "last-shutdown.json")
        self.restored = os.path.join(path, "last-restore.json")
        self.restored_instance = os.path.join(path, "restored-instance")
        self.patch(config, "STATE_DIR", path)
        self.patch(config, "SESSION_FILE", self.session)
        self.patch(config, "DISABLE_FLAG", self.disabled)
        self.patch(config, "LAST_SHUTDOWN_FILE", self.copy)
        self.patch(config, "LAST_RESTORE_FILE", self.restored)
        self.patch(config, "RESTORED_INSTANCE_FILE", self.restored_instance)
        self.patch(config, "RESTORE_LOCK_FILE", os.path.join(path, "restore.lock"))

    def patch(self, target, name, value):
        patcher = mock.patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_session(self, windows, **fields):
        """A snapshot as this version saves it, with `fields` set over its own."""
        snapshot = {"saved_at": 1, "replay_checks": session.REPLAY_CHECKS, "windows": windows, **fields}
        with open(self.session, "w") as f:
            json.dump({key: value for key, value in snapshot.items() if value is not None}, f)

    def read_session(self, path=None):
        with open(path or self.session) as f:
            return json.load(f)["windows"]

    def save_with(self, clients, cmdline=("/bin/sh",), shown_tabs=()):
        """save_session with hyprctl and /proc faked, Hyprland showing the group
        tabs at the addresses in `shown_tabs`; returns its result."""
        with (
            mock.patch.object(hypr, "query", return_value=clients),
            mock.patch.object(hypr, "get_shown_tabs", return_value=set(shown_tabs)),
            mock.patch.object(hypr, "get_scrolling_seats", return_value={}),
            mock.patch.object(proc, "read_cmdline", return_value=list(cmdline)),
        ):
            return session.save_session()


EXEC_CMD = re.compile(r"hl\.dsp\.exec_cmd\('((?:[^'\\]|\\.)*)'")


def find_launch_argv(lua):
    """The shell command an exec_cmd hands Hyprland, split as its sh -c splits it."""
    match = EXEC_CMD.search(lua)
    if match is None:
        return None
    return shlex.split(re.sub(r"\\(.)", r"\1", match.group(1)))


def read_launch_file(lua):
    """A launch as Hyprland runs it: the launcher takes the saved command from the file its
    handoff names, shown in the handoff's place."""
    argv = find_launch_argv(lua)
    if argv is None:
        return lua
    command = launch.take_launch_file(argv[-1])
    return EXEC_CMD.sub(lambda _: f"hl.dsp.exec_cmd([[{command}]]", lua, count=1)


class RestoreHarness(StateDirCase):
    """restore reaches the compositor through hypr.dispatch, hypr.eval_lua and
    hypr.get_managed_clients, so the whole pass is observable. The first two
    both send Lua and are recorded in one list, so their order is too."""

    def setUp(self):
        super().setUp()
        self.patch(time, "sleep", mock.Mock())
        # restore reports what it did on stdout and what it could not do on
        # stderr; a test that cares captures them itself, the rest keep both
        # out of the run
        self.patch(sys, "stdout", io.StringIO())
        self.patch(sys, "stderr", io.StringIO())
        # one monitor by default: the placement pass stays a no-op
        self.patch(hypr, "query", mock.Mock(return_value=[]))
        # never touch a real browser profile, or quit the browser of the machine the suite runs on
        self.patch(chromium, "prepare_restore", mock.Mock())
        # held workspaces have tests of their own; here they would only shift
        # every other line of Lua along
        self.patch(layout, "hold_workspaces", mock.Mock(return_value=0))
        self.patch(layout, "release_workspaces", mock.Mock())
        # The suite may run inside Hyprland, whose signature would make a test's second restore a repeat.
        environ = mock.patch.dict(os.environ)
        environ.start()
        self.addCleanup(environ.stop)
        os.environ.pop("HYPRLAND_INSTANCE_SIGNATURE", None)

    def run_restore(self, clients_sequence, sweep_timeout=0, is_login=False):
        """Every line of Lua restore sent, dispatched or evaluated, and each
        browser whose profile it prepared for the launch, in order. `timeline` has
        the toast going up and down among them, and `toast_seconds` how long
        the toast asked to stay.

        The sweep polls until it runs out of time, so the clock is faked (one
        second per reading) and the last client view repeats forever. Without
        both, a window that never turns up hangs or exhausts the mock.
        """
        views = list(clients_sequence)

        def next_view():
            return views.pop(0) if len(views) > 1 else views[0]

        sent = self.timeline = []
        self.raw_lua = []

        def record(lua):
            self.raw_lua.append(lua)
            sent.append(read_launch_file(lua))
            return True

        # Stands in for the real one, which would raise a toast on the machine
        # the suite runs on.
        @contextlib.contextmanager
        def toast(summary, body, glyph, seconds):
            sent.append(f"toast up: {summary} {body}")
            self.toast_seconds = seconds
            try:
                yield
            finally:
                sent.append(f"toast down: {summary}")

        with (
            mock.patch.object(notification, "showing", toast),
            mock.patch.object(config, "SWEEP_TIMEOUT", sweep_timeout),
            mock.patch.object(config, "SPAWN_STAGGER", 0),
            mock.patch.object(time, "time", side_effect=itertools.count(1001)),
            mock.patch.object(hypr, "get_managed_clients", side_effect=next_view),
            mock.patch.object(hypr, "dispatch", side_effect=record),
            mock.patch.object(hypr, "eval_lua", side_effect=record),
            mock.patch.object(
                chromium,
                "prepare_restore",
                side_effect=lambda cls, cmd: sent.append(f"prepare_restore {cls} {cmd}"),
            ),
        ):
            restore.restore_session(is_login=is_login)
        return [line for line in sent if not line.startswith("toast ")]


@contextlib.contextmanager
def plain_agents(settings=()):
    """What starts an agent again as its settings and command line alone, for tests of what is around
    it. tests/test_agent_environment.py has the whole."""
    with (
        mock.patch.object(
            agent_start, "build_command", side_effect=lambda agent, _: [*agent.settings, *agent.program[1:]]
        ),
        mock.patch.object(agent_environment, "read_settings", return_value=list(settings)),
        mock.patch.object(proc, "read_program", return_value="/usr/bin/agent"),
        mock.patch.object(conversations, "iter_processes", return_value=[]),
    ):
        yield


class FakeProcCase(unittest.TestCase):
    """Processes in a /proc of the test's own."""

    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.proc = Path(self.root.name) / "proc"
        self.home = Path(self.root.name) / "home"
        for patch in (
            mock.patch.dict(os.environ, {"HOME": str(self.home), "CODEX_HOME": str(self.home / ".codex")}),
            mock.patch.object(proc, "PROC_ROOT", str(self.proc)),
            mock.patch.object(proc, "is_host_process", return_value=True),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def process(
        self,
        pid,
        comm,
        fds=(),
        environ=None,
        children=(),
        cwd=None,
        started_ticks=0,
        argv=(),
        exe=None,
        parent=0,
    ):
        directory = self.proc / str(pid)
        (directory / "fd").mkdir(parents=True)
        (directory / "cmdline").write_bytes(b"".join(arg.encode() + b"\0" for arg in argv))
        (directory / "comm").write_text(comm + "\n")
        (directory / "environ").write_bytes(
            b"\0".join(f"{k}={v}".encode() for k, v in (environ or {}).items())
        )
        (directory / "task" / str(pid)).mkdir(parents=True)
        (directory / "task" / str(pid) / "children").write_text(" ".join(map(str, children)))
        # A session leader on a tty of its own, as what a terminal runs is.
        (directory / "stat").write_text(
            f"{pid} ({comm}) S {parent} 0 {pid} 34816 " + " ".join(["0"] * 14) + f" {started_ticks} 0\n"
        )
        (directory / "exe").symlink_to(exe or "/usr/bin/" + os.path.basename(argv[0] if argv else comm))
        if cwd:
            (directory / "cwd").symlink_to(cwd)
        for number, target in enumerate(fds, 3):
            (directory / "fd" / str(number)).symlink_to(target)
