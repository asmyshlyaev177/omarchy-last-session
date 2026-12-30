"""Live tests: a real Hyprland with two headless monitors, real windows, and
the plugin driven through its command line. Nothing is mocked.

Run them with tests/integration/run.sh. They need OLS_LIVE_TESTS=1 plus
Hyprland, labwc and foot on PATH, so discovery from the repository root skips
them. Hyprland's backend needs a DRM device, so it runs nested in a headless
labwc on the host's render node, or drives the display-only card OLS_DRM_CARD
names, which vm-run.sh sets up in run.sh's VM.
"""

import fcntl
import functools
import glob
import http.server
import json
import os
import pathlib
import random
import select
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zlib
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, REPO)

from omarchy_last_session.restore import dwindle  # noqa: E402

SCRIPT = os.path.join(REPO, "bin", "omarchy-last-session")
CONFIG = os.path.join(HERE, "hyprland.lua")
DRM_CARD = os.environ.get("OLS_DRM_CARD")
LIVE = os.environ.get("OLS_LIVE_TESTS") == "1" and all(
    shutil.which(binary) for binary in ("Hyprland", "labwc", "foot")
)
MONITORS = ("MON-A", "MON-B")
# A laptop docked to two monitors, which Hyprland gives workspaces 1, 2 and 3 in this order.
DOCKED = ("eDP-1", "DP-9", "HDMI-A-1")
# Kitty appends its pid, so every instance answers on its own socket.
KITTY_SOCKET = "olskitty"
# The real browser; bin/chromium, first on PATH, is the stand-in the other tests use.
CHROMIUM = "/usr/bin/chromium"
# The container has no setuid sandbox, GPU or keyring, and a /dev/shm too small
# for it. Wayland is forced so it is a native client, as on the desktop.
CHROMIUM_FLAGS = (
    "--no-sandbox --disable-gpu --disable-dev-shm-usage --password-store=basic"
    " --no-first-run --no-default-browser-check --ozone-platform=wayland"
)
# How Omarchy 4.6's omarchy-browser-prewarm starts the browser at login: with no window, and
# kept running after its last window closes.
HIDDEN_START_FLAGS = "--no-startup-window --keep-alive-for-test"
# Pages shaped like the ones that swapped monitors on the desktop.
BROWSER_PAGES = {
    # Bybit titles its page with the site's name until the price loads, then
    # with a price that changes every second.
    "trade.html": "<title>Bybit</title><script>let price = 84388.9;"
    " setTimeout(function tick() { price += 0.1; document.title = '▲ ' + price.toFixed(1)"
    " + ' | Trade BTCUSDT | Bybit Perpetual Contracts'; setTimeout(tick, 1000); }, 2000);</script>",
    "dashboard.html": "<title>JobBot Dashboard</title>",
    # Moves on to another page after the save, so the snapshot is out of date
    # for this window, as it can be by up to a minute.
    "home.html": "<title>Home / X</title>"
    "<script>setTimeout(() => location.href = 'article.html', 6000);</script>",
    "article.html": "<title>Brent oil - Price - Chart - Historical Data - News</title>",
}
# A word each page's title keeps, however the rest of it moves.
PAGE_WORDS = (("Bybit", "trade"), ("JobBot", "dashboard"), ("Home / X", "news"), ("Brent oil", "news"))
# make-test-flatpak.sh builds and installs the test Flatpak here once for the whole run, shared by
# every test through FLATPAK_USER_DIR. It takes 1.0 s, timed by install_test_flatpak (2026-10-20).
# The uid keeps a second user's run on the same host out of the first one's directory.
FLATPAK_CACHE = f"/tmp/ols-flatpak-{os.getuid()}"
FLATPAK_USER_DIR = os.path.join(FLATPAK_CACHE, "user")
FLATPAK_APP = "org.test.Hello"
FLATPAK_BRANCH = "master"
# The stand-in sets APPIMAGE with readlink -f, so a symlink on the way to the repo is resolved.
# setpriv with the capabilities to drop groups and capabilities, which vm-run.sh gives the tester.
PRIVILEGED_SETPRIV = "/run/ols-setpriv"
APPIMAGE = os.path.realpath(os.path.join(HERE, "bin", "hello.AppImage"))


def make_png(size, rgb):
    """A square PNG of one colour."""
    rows = b"".join(b"\0" + bytes(rgb) * size for _ in range(size))

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


# A web app to install as the browser's Install button does, named and titled as Brave's
# WhatsApp Web is. Chromium refuses to install one whose manifest has no icon.
INSTALLABLE_APP = {
    "chat.html": b'<meta charset="utf-8"><title>WhatsApp Web</title>'
    b'<link rel="manifest" href="manifest.json">',
    "manifest.json": json.dumps(
        {
            "name": "WhatsApp Web",
            "short_name": "WhatsApp",
            "id": "/chat.html",
            "start_url": "/chat.html",
            "display": "standalone",
            "icons": [{"src": "icon.png", "sizes": "192x192", "type": "image/png"}],
        }
    ).encode(),
    "icon.png": make_png(192, (37, 211, 102)),
}


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass  # one line per request would bury the test's own output


# The language each account's profile is set to. Chromium names it in every request, from the first
# one on, where a login's cookie was lost when the browser quit soon after.
ACCOUNTS = {"work": "fr", "home": "de"}


class AccountSite(QuietHandler):
    """Titles each page with the account of the profile it was opened in. The server's `visits` has
    each page and account."""

    def do_GET(self):
        page, language = self.path[1:], self.headers.get("Accept-Language", "")
        if page == "favicon.ico":
            self.send_error(404)
            return
        account = next((name for name, tag in ACCOUNTS.items() if language.startswith(tag)), "nobody")
        self.server.visits.append((page, account))
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        # A restored tab would be shown from the profile's cache, and not be a visit.
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(f"<title>{page} of {account}</title>".encode())


def wait_for(probe, what, timeout=20, log=lambda: ""):
    deadline = time.time() + timeout
    while time.time() < deadline:
        found = probe()
        if found:
            return found
        time.sleep(0.2)
    raise AssertionError(f"timed out waiting for {what}\n{log()}")


def address(client):
    return f"'address:{client['address']}'"


def read_devtools_answer(answers, number, pending):
    """The answer to DevTools command `number`, and what was read past it. Chromium ends
    each message it writes to the pipe with a NUL."""
    while select.select([answers], [], [], 30)[0]:
        chunk = os.read(answers, 1 << 16)
        if not chunk:
            break
        *messages, pending = (pending + chunk).split(b"\0")
        answer = next((m for m in map(json.loads, messages) if m.get("id") == number), None)
        if answer is not None:
            return answer, pending
    raise AssertionError(f"Chromium gave no answer to DevTools command {number}")


class Compositor:
    """Hyprland nested in labwc, or on DRM_CARD by itself. boot() can follow
    shutdown() for the next login; labwc, if used, stays up throughout."""

    def __init__(self, workdir):
        self.home = os.path.join(workdir, "home")
        os.makedirs(self.home)
        # Hyprland's socket path is the runtime dir plus a 60-character
        # instance signature, and a Unix socket path holds 107 bytes.
        self.runtime_dir = tempfile.mkdtemp(prefix="ols", dir="/tmp")
        # A script of an agent's name that no package installed is taken for a wrapper of it.
        self.packages = os.path.join(self.home, "node_modules", ".bin")
        os.makedirs(self.packages, exist_ok=True)
        shutil.copy(os.path.join(HERE, "bin", "agy"), self.packages)
        # What the next login sets, as a user's session environment can.
        self.login = {}
        self.parent = None
        self.hypr = None
        self.env = None
        self.logs = []

    def _base_env(self):
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("WAYLAND_DISPLAY", "DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE")
        }
        env.update(
            HOME=self.home,
            XDG_RUNTIME_DIR=self.runtime_dir,
            XDG_CONFIG_HOME=os.path.join(self.home, ".config"),
            XDG_STATE_HOME=os.path.join(self.home, ".local", "state"),
            PATH=":".join((self.packages, os.path.join(HERE, "bin"), env.get("PATH", "/usr/bin"))),
            FLATPAK_USER_DIR=FLATPAK_USER_DIR,
        )
        return env

    def _log(self, name):
        self.logs.append(open(os.path.join(self.home, f"{name}.log"), "a"))
        return self.logs[-1]

    def requests(self):
        """Every hyprctl request the script sent, recorded by bin/hyprctl."""
        try:
            with open(os.path.join(self.home, "hyprctl.log")) as f:
                return "".join(line for line in f if not line.startswith("-j "))
        except OSError:
            return ""

    def log_tail(self, name, lines=40):
        try:
            with open(os.path.join(self.home, f"{name}.log")) as f:
                return "".join(f.readlines()[-(lines or 0) :])
        except OSError:
            return ""

    def _start_parent(self):
        env = dict(
            self._base_env(), WLR_BACKENDS="headless", WLR_RENDERER="gles2", WLR_LIBINPUT_NO_DEVICES="1"
        )
        self.parent = subprocess.Popen(
            ["labwc"], env=env, stdout=self._log("labwc"), stderr=subprocess.STDOUT
        )
        wait_for(
            lambda: os.path.exists(os.path.join(self.runtime_dir, "wayland-0")),
            "labwc's socket",
            log=lambda: self.log_tail("labwc"),
        )

    def _open_backend(self):
        """Hyprland's environment for what it draws on: DRM_CARD, or labwc, started on first use."""
        if DRM_CARD:
            # No seat manager runs in the VM; libseat's noop backend opens the card directly.
            return {"AQ_DRM_DEVICES": DRM_CARD, "LIBSEAT_BACKEND": "noop"}
        if self.parent is None:
            self._start_parent()
        return {"WAYLAND_DISPLAY": "wayland-0"}

    def boot(self, monitors):
        backend = self._open_backend()
        shutil.rmtree(os.path.join(self.runtime_dir, "hypr"), ignore_errors=True)
        env = dict(
            self._base_env(),
            **self.login,
            **backend,
            HYPRLAND_NO_SD_NOTIFY="1",
            HYPRLAND_NO_SD_VARS="1",
            HYPRLAND_NO_CRASHREPORTER="1",
            HYPRLAND_NO_RT="1",
        )
        self.hypr = subprocess.Popen(
            ["Hyprland", "--config", CONFIG], env=env, stdout=self._log("hyprland"), stderr=subprocess.STDOUT
        )
        self.env = dict(
            env,
            HYPRLAND_INSTANCE_SIGNATURE=wait_for(
                self._signature, "Hyprland's socket", log=lambda: self.log_tail("hyprland")
            ),
        )
        wait_for(
            lambda: self.hyprctl("version", check=False),
            "hyprctl to answer",
            log=lambda: self.log_tail("hyprland"),
        )
        # A client the harness starts itself, such as the Chromium that installs a web app,
        # connects to Hyprland as a desktop's clients do. On DRM_CARD there is no other display.
        (instance,) = self.json("instances")
        self.env["WAYLAND_DISPLAY"] = instance["wl_socket"]
        for name in monitors:
            self.hyprctl("output", "create", "headless", name)
        wait_for(
            lambda: {m["name"] for m in self.json("monitors")} == set(monitors),
            "the monitors",
            log=lambda: self.log_tail("hyprland"),
        )
        return self

    def _signature(self):
        sockets = glob.glob(os.path.join(self.runtime_dir, "hypr", "*", ".socket.sock"))
        return os.path.basename(os.path.dirname(sockets[0])) if sockets else None

    def hyprctl(self, *args, check=True):
        done = subprocess.run(["hyprctl", *args], env=self.env, capture_output=True, text=True, timeout=20)
        if check and done.returncode != 0:
            raise AssertionError(f"hyprctl {' '.join(args)} failed: {done.stdout}{done.stderr}")
        return done.stdout.strip() if done.returncode == 0 else ""

    def json(self, cmd):
        return json.loads(self.hyprctl("-j", cmd))

    def dispatch(self, lua):
        reply = self.hyprctl("dispatch", lua)
        if not reply.startswith("ok"):
            raise AssertionError(f"dispatch rejected: {reply}\n  {lua}")

    def lua(self, code):
        reply = self.hyprctl("eval", code)
        if reply != "ok":
            raise AssertionError(f"eval rejected: {reply}\n  {code}")

    def clients(self):
        return [c for c in self.json("clients") if c.get("mapped") and c.get("class")]

    def shown_workspaces(self):
        return {m["name"]: m["activeWorkspace"]["name"] for m in self.json("monitors")}

    def window_places(self):
        """Each window's workspace and monitor, by name: a named workspace's number changes."""
        monitors = {m["id"]: m["name"] for m in self.json("monitors")}
        return {c["class"]: (c["workspace"]["name"], monitors.get(c["monitor"])) for c in self.clients()}

    def window(self, client):
        return next(c for c in self.clients() if c["address"] == client["address"])

    def open_windows(self, cmd, count=1, log=lambda: ""):
        """exec cmd on the focused workspace and wait for its windows."""
        before = {c["address"] for c in self.clients()}
        self.dispatch(f"hl.dsp.exec_cmd([[{cmd}]])")

        def arrived():
            new = [c for c in self.clients() if c["address"] not in before]
            return new if len(new) >= count else None

        return wait_for(arrived, f"{count} window(s) for {cmd}", log=log)

    def open_window(self, cmd, log=lambda: ""):
        return self.open_windows(cmd, log=log)[0]

    def kitten(self, pid, *args, check=True):
        """One remote control request to the kitty running as `pid`. A kitty
        that is still starting has no socket yet, so a caller that is waiting
        for one asks with check=False."""
        address = "unix:@{}-{}".format(KITTY_SOCKET, pid)
        done = subprocess.run(
            ["kitten", "@", "--to", address, *args], env=self.env, capture_output=True, text=True, timeout=30
        )
        if check and done.returncode != 0:
            raise AssertionError("kitten {} failed: {}{}".format(" ".join(args), done.stdout, done.stderr))
        return done.stdout if done.returncode == 0 else ""

    def install_web_app(self, url):
        """Installs the web app at url as the browser's Install button does, in a Chromium run
        of its own driven over DevTools, and returns the command of the .desktop entry it writes."""
        commands_in, commands = os.pipe()
        answers, answers_out = os.pipe()
        # --remote-debugging-pipe takes DevTools commands on fd 3 and answers on fd 4.
        redirect = f'exec 3<&{commands_in} 4>&{answers_out}; exec "$@"'
        browser = subprocess.Popen(
            ["bash", "-c", redirect, "bash", CHROMIUM, "--remote-debugging-pipe"],
            pass_fds=(commands_in, answers_out),
            env=self.env,
            stdout=self._log("chromium"),
            stderr=subprocess.STDOUT,
        )
        os.close(commands_in)
        os.close(answers_out)
        pending = b""
        calls = (
            ("PWA.install", {"manifestId": url, "installUrlOrBundleUrl": url}),
            # Installed this way it opens in a tab; the Install button makes it open in its own window.
            ("PWA.changeAppUserSettings", {"manifestId": url, "displayMode": "standalone"}),
            ("Browser.close", {}),
        )
        for number, (method, params) in enumerate(calls, 1):
            os.write(
                commands, json.dumps({"id": number, "method": method, "params": params}).encode() + b"\0"
            )
            answer, pending = read_devtools_answer(answers, number, pending)
            if "error" in answer:
                raise AssertionError(f"{method} failed: {answer['error']}")
        browser.wait(20)
        os.close(commands)
        os.close(answers)
        apps = os.path.join(self.home, ".local", "share", "applications", "chrome-*.desktop")
        (entry,) = wait_for(lambda: glob.glob(apps), "the app's .desktop entry")
        with open(entry) as f:
            return next(line[len("Exec=") :] for line in f.read().splitlines() if line.startswith("Exec="))

    def config_file(self):
        return os.path.join(self.home, ".config", "omarchy", "last-session.ini")

    def run_script(self, action, state_dir=None, settings="", env=None, options=()):
        """The state directory reaches the script the way it does on a
        desktop: through the config file under XDG_CONFIG_HOME, with any other
        `settings` lines after it. Without one the file is left as it is, or as
        the script itself writes it. `env` is added to the script's environment,
        `options` to its command line."""
        script = self.start_script(action, state_dir, settings, env, options)
        stdout, stderr = script.communicate(timeout=180)
        return subprocess.CompletedProcess(script.args, script.returncode, stdout, stderr)

    def start_script(self, action, state_dir=None, settings="", env=None, options=()):
        """run_script without waiting for it."""
        if state_dir is not None:
            os.makedirs(os.path.dirname(self.config_file()), exist_ok=True)
            with open(self.config_file(), "w") as f:
                f.write(f"[general]\nstate_dir = {state_dir}\n{settings}")
        env = dict(self.env, OLS_HYPRCTL_LOG=os.path.join(self.home, "hyprctl.log"), **(env or {}))
        return subprocess.Popen(
            [sys.executable, SCRIPT, action, *options],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def shutdown(self):
        """The compositor exiting closes every client, as a logout does."""
        if self.hypr is None:
            return
        if self.hypr.poll() is None:
            self.hyprctl("dispatch", "hl.dsp.exit()", check=False)
            try:
                self.hypr.wait(15)
            except subprocess.TimeoutExpired:
                self.hypr.kill()
                self.hypr.wait()
        self.hypr = None
        self.env = None
        for sock in glob.glob(os.path.join(self.runtime_dir, "foot-*.sock")):
            pathlib.Path(sock).unlink(missing_ok=True)

    def close(self):
        self.shutdown()
        if self.parent is not None and self.parent.poll() is None:
            self.parent.terminate()
            try:
                self.parent.wait(10)
            except subprocess.TimeoutExpired:
                self.parent.kill()
        for log in self.logs:
            log.close()
        shutil.rmtree(self.runtime_dir, ignore_errors=True)


def editor_windows(session):
    """Each of the editor's windows, by title and workspace. A spare launched
    on top of the running instance shows up here with no project in its
    title."""
    return {w["title"]: w["workspace"]["id"] for w in session["windows"] if w["class"] == "code"}


def tabs_by_monitor(session):
    """Which monitor each of the browser's windows came back on, keyed by the
    tab number in its title, which survives the title drifting around it."""
    return {
        w["title"].split()[1]: w["monitor_name"]
        for w in session["windows"]
        if app_name(w["class"]) == "chromium"
    }


def kitty_shape(listing):
    """Every OS window, tab and split of a kitty instance, with each pane named
    by its working directory so two instances compare. Of the titles only those
    the user gave: a shell sets its own some time after it starts."""
    return [
        [
            (
                tab["title_overridden"] and tab["title"],
                tab["layout"],
                name_panes((tab.get("layout_state") or {}).get("pairs"), tab),
            )
            for tab in os_window["tabs"]
        ]
        for os_window in json.loads(listing)
    ]


def kitty_directories(listing):
    """Each pane's, by tab, whatever the layout: only `splits` lists its panes in a shape."""
    return [
        [window["cwd"] for window in tab["windows"]]
        for os_window in json.loads(listing)
        for tab in os_window["tabs"]
    ]


def name_panes(node, tab):
    """The split tree, with group ids replaced by the directory each pane is in:
    ids are assigned in the order panes open and say nothing across restarts."""
    panes = {window["id"]: window["cwd"] for window in tab["windows"]}
    cwds = {group["id"]: panes[group["windows"][0]] for group in tab["groups"]}
    if node is None or isinstance(node, int):
        return cwds.get(node)
    named = {side: name_panes(node[side], tab) for side in ("one", "two") if side in node}
    named["side_by_side"] = node.get("horizontal", True)
    return named


def app_name(cls):
    """The browser comes back under its other app id, chromium-browser rather
    than chromium, exactly as the real one does. Everything else about the
    window still has to match."""
    return "chromium" if cls.startswith("chromium") else cls


def browser_windows(session):
    """The workspace and monitor of each browser window, by the page it shows.
    A window showing none of the pages is keyed by its whole title."""
    return {
        next((page for word, page in PAGE_WORDS if word in w["title"]), w["title"]): (
            w["workspace"]["id"],
            w["monitor_name"],
        )
        for w in session["windows"]
        if app_name(w["class"]) == "chromium"
    }


def windows_by_page(session):
    """Every window's app and workspace, by the page it shows."""
    return sorted((w["title"], app_name(w["class"]), w["workspace"]["id"]) for w in session["windows"])


def list_open_files(pid):
    links = glob.glob(f"/proc/{pid}/fd/*")
    return [os.path.realpath(link) for link in links]


def is_running(pid):
    """A zombie has exited, whatever /proc still shows for it."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return False


def install_test_flatpak():
    """Builds and installs the test Flatpak on the first call of the run, and returns the command
    its window is saved with. Tests run in processes of their own, so a lock keeps it to one build."""
    os.makedirs(FLATPAK_CACHE, exist_ok=True)
    failed = pathlib.Path(FLATPAK_CACHE, "failed")
    with open(os.path.join(FLATPAK_CACHE, "lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # A failed build fails every later test at once, rather than each spending 300 s on it again.
        if failed.exists():
            raise AssertionError(failed.read_text())
        if not os.path.exists(os.path.join(FLATPAK_CACHE, "installed")):
            started = time.monotonic()
            problem = build_test_flatpak()
            if problem:
                failed.write_text(problem)
                raise AssertionError(problem)
            print(f"built the test Flatpak in {time.monotonic() - started:.1f} s", file=sys.stderr)
            pathlib.Path(FLATPAK_CACHE, "installed").touch()
    arch = subprocess.run(["flatpak", "--default-arch"], capture_output=True, text=True, check=True)
    return f"flatpak run --branch={FLATPAK_BRANCH} --arch={arch.stdout.strip()} {FLATPAK_APP}"


def build_test_flatpak():
    """Runs make-test-flatpak.sh, and returns why it failed with its output, or None."""
    try:
        built = subprocess.run(
            [os.path.join(HERE, "make-test-flatpak.sh"), FLATPAK_CACHE, FLATPAK_BRANCH],
            env=dict(os.environ, FLATPAK_USER_DIR=FLATPAK_USER_DIR),
            # Bytes, since a timeout's partial output is bytes whatever run() is asked for.
            capture_output=True,
            timeout=300,
        )
    except subprocess.TimeoutExpired as timeout:
        return f"the test Flatpak did not build in {timeout.timeout} s:\n{decode_output(timeout)}"
    if built.returncode != 0:
        return f"the test Flatpak did not build, status {built.returncode}:\n{decode_output(built)}"
    return None


def decode_output(done):
    return b"".join(part or b"" for part in (done.stdout, done.stderr)).decode(errors="replace")


def read_mount_namespace(pid):
    return os.readlink(f"/proc/{pid}/ns/mnt")


def is_sandboxed(pid):
    """Whether the process sees another filesystem than this one, as everything in a Flatpak does."""
    return read_mount_namespace(pid) != read_mount_namespace("self")


def read_status_field(pid, field):
    with open(f"/proc/{pid}/status") as f:
        return next(line.split(":\t", 1)[1].strip() for line in f if line.startswith(f"{field}:\t"))


def read_argv(pid):
    with open(f"/proc/{pid}/cmdline", "rb") as f:
        return f.read().decode(errors="surrogateescape").split("\0")[:-1]


def find_host_processes(argv):
    """Pids of the processes outside any sandbox whose command line is argv."""
    found = []
    for entry in glob.glob("/proc/[0-9]*"):
        pid = os.path.basename(entry)
        try:
            if read_argv(pid) == argv and not is_sandboxed(pid):
                found.append(int(pid))
        except OSError:
            continue
    return found


def shape(session):
    """What restore must reproduce, in a form that survives a reboot: no
    addresses, pids, titles, or tiled geometry. The command carries a
    terminal's working directory."""
    rows = []
    for w in session["windows"]:
        geometry = (tuple(w["at"]), tuple(w["size"])) if w["floating"] else None
        rows.append(
            (
                app_name(w["class"]),
                w["workspace"]["id"],
                w["monitor_name"],
                w["floating"],
                geometry,
                w["pinned"],
                w["fullscreen"],
                w["cmd"],
            )
        )
    return sorted(rows)


def group_shapes(session):
    """Each group's workspace, its windows in tab order, and the one it showed."""
    members = {}
    for w in session["windows"]:
        if w.get("group") is not None:
            members.setdefault(w["group"], []).append(w)
    shapes = []
    for rows in members.values():
        tabs = sorted(rows, key=lambda w: w["group_position"])
        shown = [app_name(w["class"]) for w in tabs if w["shown_in_group"]]
        shapes.append((rows[0]["workspace"]["id"], tuple(app_name(w["class"]) for w in tabs), shown))
    return sorted(shapes)


def describe_groups(clients):
    """Each group as Hyprland holds it: its workspace, then each tab in order with
    whether it is the one shown and its fullscreen mode. Groups are told apart by
    their members' addresses, so two groups of the same apps stay two."""
    by_address = {c["address"]: c for c in clients}
    groups = {tuple(c["grouped"]) for c in clients if len(c["grouped"]) >= 2}
    return sorted(
        (
            by_address[members[0]]["workspace"]["name"],
            tuple(
                (app_name(by_address[a]["class"]), by_address[a]["visible"], by_address[a]["fullscreen"])
                for a in members
            ),
        )
        for members in groups
    )


@unittest.skipUnless(LIVE, "live tests need OLS_LIVE_TESTS=1, Hyprland, labwc and foot")
class LiveRestore(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="ols-live-")
        self.addCleanup(shutil.rmtree, self.work, ignore_errors=True)
        self.comp = Compositor(self.work)
        self.addCleanup(self.comp.close)
        self.project = os.path.join(self.work, "project")
        os.makedirs(self.project)

    def build_session(self):
        """What a user had open across two monitors: a terminal in a project,
        a maximized window, tiled, floating and pinned windows, a group, and a
        browser whose second window sits in that group."""
        c = self.comp
        # workspace 1, on MON-A
        c.dispatch("hl.dsp.focus({ workspace = 1 })")
        c.open_window(f"foot -D {self.project}")
        big = address(c.open_window("foot --app-id=big"))
        c.dispatch(f"hl.dsp.window.fullscreen({{ mode = 'maximized', action = 'set', window = {big} }})")

        # workspace 2, on MON-B
        c.dispatch("hl.dsp.focus({ workspace = 2 })")
        c.open_window("foot --app-id=notes")
        calc = c.open_window("foot --app-id=calc")
        c.dispatch(f"hl.dsp.window.float({{ action = 'on', window = {address(calc)} }})")
        c.dispatch(f"hl.dsp.window.resize({{ x = 500, y = 300, window = {address(calc)} }})")
        c.dispatch(f"hl.dsp.window.move({{ x = 2020, y = 100, window = {address(calc)} }})")
        wait_for(lambda: c.window(calc)["at"] == [2020, 100], "the floating window to settle on MON-B")
        assert c.window(calc)["size"] == [500, 300], c.window(calc)

        pip = address(c.open_window("foot --app-id=pip"))
        c.dispatch(f"hl.dsp.window.float({{ action = 'on', window = {pip} }})")
        c.dispatch(f"hl.dsp.window.resize({{ x = 400, y = 200, window = {pip} }})")
        c.dispatch(f"hl.dsp.window.move({{ x = 3000, y = 600, window = {pip} }})")
        c.dispatch(f"hl.dsp.window.pin({{ action = 'on', window = {pip} }})")

        # workspace 3 is created on the focused monitor, so go through 1
        c.dispatch("hl.dsp.focus({ workspace = 1 })")
        c.dispatch("hl.dsp.focus({ workspace = 3 })")
        alpha = address(c.open_window("foot --app-id=alpha"))
        c.dispatch(f"hl.dsp.group.toggle({{ window = {alpha} }})")
        c.open_window("foot --app-id=beta")

        # the browser reopens its own second window, which belongs to the group
        with open(os.path.join(c.home, ".fakebrowser-windows"), "w") as f:
            f.write("2\n")
        c.dispatch("hl.dsp.focus({ workspace = 2 })")
        tab = address(c.open_windows("chromium", count=2)[1])
        c.dispatch(f"hl.dsp.window.move({{ workspace = 3, follow = false, window = {tab} }})")
        c.lua(f"hl.get_window({alpha}).group:add(hl.get_window({tab}))")
        c.dispatch("hl.dsp.focus({ workspace = 2 })")

    def write_desktop_entry(self, name, exec_line):
        apps = os.path.join(self.comp.home, ".local", "share", "applications")
        os.makedirs(apps, exist_ok=True)
        with open(os.path.join(apps, name), "w") as f:
            f.write(f"[Desktop Entry]\nExec={exec_line}\n")

    def write_kitty_config(self):
        """Remote control is what lets a kitty describe its own tabs and
        splits; it is off until the user turns it on, as it is on a desktop."""
        path = os.path.join(self.comp.home, ".config", "kitty", "kitty.conf")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write("allow_remote_control socket-only\nlisten_on unix:@{}\n".format(KITTY_SOCKET))
            # The first one is in use, and only splits has a tree to compare: kitty's own first is fat.
            f.write("enabled_layouts splits,tall\n")

    def write_browser_pages(self):
        for name, html in BROWSER_PAGES.items():
            with open(os.path.join(self.comp.home, name), "w", encoding="utf-8") as f:
                f.write(f'<meta charset="utf-8">{html}\n')

    def write_chromium_flags(self):
        """Omarchy gives the browser its flags in ~/.config/<browser>-flags.conf, which Arch's
        launcher puts on the command line restore saves. The proxy, where nothing listens,
        keeps a web app off the network and titled with its host, as the real WhatsApp is."""
        path = os.path.join(self.comp.home, ".config", "chromium-flags.conf")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write("\n".join(CHROMIUM_FLAGS.split() + ["--proxy-server=127.0.0.1:9"]) + "\n")

    def has_chromium_saved(self, pages, profile="Default"):
        """Whether Chromium wrote what its next launch reads: Preferences, without which it takes the
        profile for a new one and restores nothing, and a session file holding every page's URL."""
        profile = os.path.join(self.comp.home, ".config", "chromium", profile)
        sessions = glob.glob(os.path.join(profile, "Sessions", "Session_*"))
        if not sessions or not os.path.exists(os.path.join(profile, "Preferences")):
            return False
        with open(max(sessions, key=os.path.getmtime), "rb") as f:
            saved = f.read()
        return all(page.encode() in saved for page in pages)

    def start_hidden_browser(self):
        """Starts Chromium with no window, as Omarchy 4.6's omarchy-browser-prewarm does at
        login, and returns its pid once it holds its profile and takes other launches' windows."""
        c = self.comp
        c.dispatch(f"hl.dsp.exec_cmd([[{CHROMIUM} {CHROMIUM_FLAGS} {HIDDEN_START_FLAGS}]])")
        lock = os.path.join(c.home, ".config", "chromium", "SingletonLock")

        def hidden_pid():
            # A browser that quit can leave its lock behind, naming a process that is gone.
            try:
                pid = int(os.readlink(lock).rpartition("-")[2])
                return pid if is_running(pid) and "--no-startup-window" in " ".join(read_argv(pid)) else None
            except (OSError, ValueError):
                return None

        return wait_for(
            hidden_pid, "the hidden browser to hold its profile", log=lambda: c.log_tail("hyprland")
        )

    def wait_for_pages(self, pages):
        """Until windows show every one of `pages`, named as browser_windows names them. A restored
        page takes its title after its window maps, and in CI's VM that came after restore had
        exited: the windows were saved as 'dashboard.html - Chromium' (2026-12-06)."""

        def shown():
            return {page for w in self.comp.clients() for word, page in PAGE_WORDS if word in w["title"]}

        wait_for(lambda: set(pages) <= shown(), f"the windows to show {sorted(pages)}")

    def restore_after_reboot(self, state, pages, profile="Default"):
        """Logs out once Chromium has written `pages` to that profile's session file, then logs back
        in and restores from `state`."""
        c = self.comp
        pids = {w["pid"] for w in c.clients()}
        # Chromium writes its session file 2.5 s after a change, and later on a busy machine:
        # a fixed 3 s wait lost both pages once in a full run of the suite.
        wait_for(lambda: self.has_chromium_saved(pages, profile), "Chromium to write its profile")
        c.shutdown()
        wait_for(lambda: not any(is_running(pid) for pid in pids), "every app to exit with its compositor")
        c.boot(MONITORS)
        restored = c.run_script("restore", os.path.join(self.work, state))
        self.assertEqual(restored.stderr, "", restored.stdout + "\n" + c.log_tail("hyprland"))

    def serve(self, files):
        """Serves files over HTTP from this process, so the site outlives every login of the test."""
        site = os.path.join(self.work, "site")
        os.makedirs(site)
        for name, data in files.items():
            with open(os.path.join(site, name), "wb") as f:
                f.write(data)
        server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), functools.partial(QuietHandler, directory=site)
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}"

    def serve_accounts(self):
        """Starts the desktop and a site with an account for each of the browser's two profiles. Returns
        the site's address and its visits. Local State is that of a run before, which used Default last,
        as Chromium leaves it for the first seconds of the next one."""
        c = self.comp
        c.boot(MONITORS)
        self.write_chromium_flags()
        user_data = os.path.join(c.home, ".config", "chromium")
        self.write_profile(os.path.join(user_data, "Default"), "home")
        self.write_profile(os.path.join(user_data, "Profile 2"), "work")
        with open(os.path.join(user_data, "Local State"), "w") as f:
            json.dump({"profile": {"last_used": "Default", "last_active_profiles": ["Default"]}}, f)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), AccountSite)
        server.visits = []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}", server.visits

    def write_profile(self, directory, account):
        os.makedirs(directory)
        language = ACCOUNTS[account]
        with open(os.path.join(directory, "Preferences"), "w") as f:
            json.dump({"intl": {"accept_languages": language, "selected_languages": language}}, f)

    def open_as(self, profile, page):
        return self.comp.open_window(f"{CHROMIUM} '--profile-directory={profile}' --new-window {page}")

    def wait_for_last_profile(self, name):
        """Until Chromium has written down that two profiles have windows, and that this was used last."""
        path = os.path.join(self.comp.home, ".config", "chromium", "Local State")

        def is_written():
            with open(path) as f:
                state = json.load(f)["profile"]
            return state["last_used"] == name and len(state["last_active_profiles"]) == 2

        wait_for(is_written, f"Chromium to write down that {name} was used last")

    def wait_for_titles(self, *titles):
        """Until the windows are those with these pages, and no other."""

        def shown():
            return sorted(w["title"].removesuffix(" - Chromium") for w in self.comp.clients())

        wait_for(
            lambda: shown() == sorted(titles), f"windows with {titles}", log=lambda: f"there are {shown()}"
        )

    def assert_web_app_comes_back_beside_its_browser(self, app_command, app_title, app_flag):
        """The web app is opened first, so it starts the browser, then a browser window beside it
        and one on workspace 2. The first login restores what the web app started, the second
        what restore started: the browser, with the web app joining it."""
        c = self.comp
        c.dispatch("hl.dsp.focus({ workspace = 1 })")
        app = c.open_window(app_command)
        dashboard = c.open_window(f"{CHROMIUM} --new-window file://{c.home}/dashboard.html")
        c.dispatch("hl.dsp.focus({ workspace = 2 })")
        news = c.open_window(f"{CHROMIUM} --new-window file://{c.home}/article.html")
        wait_for(lambda: c.window(app)["title"] == app_title, "the web app's page")
        wait_for(lambda: c.window(dashboard)["title"].startswith("JobBot"), "the dashboard")
        wait_for(lambda: c.window(news)["title"].startswith("Brent oil"), "the news page")

        saved = self.snapshot("save", "state")
        with self.subTest("one launch reopens the browser and one the web app"):
            launches = sorted(
                (app_name(w["class"]), app_flag in w["cmd"]) for w in saved["windows"] if w["spawn"]
            )
            self.assertEqual(launches, [(app["class"], True), ("chromium", False)])

        pages = ("dashboard.html", "article.html")
        titles = {w["title"] for w in saved["windows"]}
        for state, state_after in (("state", "state-1"), ("state-1", "state-2")):
            self.restore_after_reboot(state, pages)
            # A window maps titled with its URL and its page's title comes later: the web app's
            # always, and in CI's VM a browser window's after restore had exited (2026-12-06).
            wait_for(lambda: titles <= {w["title"] for w in c.clients()}, "every window's page")
            restored = self.snapshot("save", state_after)
            self.assertEqual(windows_by_page(restored), windows_by_page(saved), c.requests())

    def snapshot(self, action, name):
        state = os.path.join(self.work, name)
        done = self.comp.run_script(action, state)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        with open(os.path.join(state, "session.json")) as f:
            return json.load(f)

    def test_dwindle_pair_returns_to_saved_sides_after_a_reboot(self):
        c = self.comp
        c.boot(MONITORS)
        c.lua("hl.config({ dwindle = { force_split = 2 } })")
        c.dispatch("hl.dsp.focus({ workspace = 1 })")
        c.open_window("foot --app-id=left")
        c.open_window("foot --app-id=right")
        before = self.boxes()
        self.assertLess(before["left"][1][0], before["right"][1][0])
        self.snapshot("shutdown", "state")

        c.shutdown()
        c.boot(MONITORS)
        c.lua("hl.config({ dwindle = { force_split = 1 } })")
        restored = c.run_script("restore", os.path.join(self.work, "state"), options=("--login",))
        self.assertEqual(restored.stderr, "", restored.stdout + c.log_tail("hyprland"))
        self.assertEqual(self.boxes(), before, c.requests())

    def test_three_dwindle_windows_round_trip_across_a_reboot(self):
        c = self.comp
        c.boot(MONITORS)
        c.lua("hl.config({ dwindle = { force_split = 2 } })")
        c.dispatch("hl.dsp.focus({ workspace = 1 })")
        for name in ("editor", "notes", "chat"):
            opened = address(c.open_window(f"foot --app-id={name}"))
            c.dispatch(f"hl.dsp.focus({{ window = {opened} }})")
        before = self.boxes()
        saved = self.snapshot("shutdown", "state")
        self.assertEqual(len(saved["windows"]), 3)

        c.shutdown()
        c.boot(MONITORS)
        c.lua("hl.config({ dwindle = { force_split = 2 } })")
        restored = c.run_script("restore", os.path.join(self.work, "state"), options=("--login",))
        self.assertEqual(restored.stderr, "", restored.stdout + c.log_tail("hyprland"))
        self.assertEqual(self.boxes(), before, c.requests())

    def assert_boxes_match(self, boxes, wanted, slack=3):
        """Splits round to whole pixels."""
        self.assertEqual(boxes.keys(), wanted.keys(), self.comp.requests())
        for name, (workspace, at, size) in boxes.items():
            self.assertEqual(workspace, wanted[name][0], name)
            off = [abs(x - y) for x, y in zip(at + size, wanted[name][1] + wanted[name][2])]
            self.assertLessEqual(max(off), slack, f"{name}: {boxes} is not {wanted}")

    def tile_boxes(self):
        return {c["class"]: (c["workspace"]["id"], c["at"], c["size"]) for c in self.comp.clients()}

    def open_uneven_tiles(self):
        """Eight tiles split by hand in an order no login repeats, two of them resized."""
        c = self.comp
        c.dispatch("hl.dsp.focus({ workspace = 5 })")
        opened = {"a": address(c.open_window("foot --app-id=a"))}
        for parent, side, name in ("arb", "bdc", "brd", "cre", "ddf", "erg", "adh"):
            c.dispatch(f"hl.dsp.focus({{ window = {opened[parent]} }})")
            c.dispatch(f"hl.dsp.layout('preselect {side}')")
            opened[name] = address(c.open_window(f"foot --app-id={name}"))
        c.dispatch(f"hl.dsp.window.resize({{ x = 700, y = 300, window = {opened['a']} }})")
        return opened

    def reboot_to_restore_tiles(self, settings=""):
        c = self.comp
        c.shutdown()
        c.boot(MONITORS)
        if settings:
            c.lua(settings)
        return c.run_script("restore", os.path.join(self.work, "state"), options=("--login",))

    def check_eight_tiles_come_back(self, **dwindle):
        c = self.comp
        c.boot(MONITORS)
        options = ", ".join(f"{name} = {value}" for name, value in dwindle.items())
        settings = f"hl.config({{ dwindle = {{ {options} }} }})"
        c.lua(settings)
        self.open_uneven_tiles()
        before = self.tile_boxes()
        self.snapshot("shutdown", "state")
        restored = self.reboot_to_restore_tiles(settings)
        self.assertEqual(restored.stderr, "", restored.stdout + c.log_tail("hyprland"))
        self.assert_boxes_match(self.tile_boxes(), before)

    def test_dwindle_rebuilds_two_monitors_independently(self):
        c = self.comp
        c.boot(MONITORS)
        c.lua("hl.config({ dwindle = { force_split = 2 } })")
        shown = c.shown_workspaces()
        for monitor in MONITORS:
            c.dispatch(f"hl.dsp.focus({{ monitor = '{monitor}' }})")
            for name in ("left", "top", "bottom"):
                opened = address(c.open_window(f"foot --app-id={monitor}-{name}"))
                c.dispatch(f"hl.dsp.focus({{ window = {opened} }})")
        before = self.tile_boxes()
        places = c.window_places()
        self.assertEqual({monitor for _, monitor in places.values()}, set(MONITORS))
        self.snapshot("shutdown", "state")
        restored = self.reboot_to_restore_tiles("hl.config({ dwindle = { force_split = 1 } })")
        self.assertEqual(restored.stderr, "", restored.stdout + c.log_tail("hyprland"))
        self.assertEqual((c.shown_workspaces(), c.window_places()), (shown, places))
        self.assert_boxes_match(self.tile_boxes(), before)

    def test_eight_dwindle_tiles_come_back_in_their_places_and_sizes(self):
        self.check_eight_tiles_come_back(preserve_split="true")

    def test_dwindle_tiles_come_back_when_hyprland_turns_the_splits_itself(self):
        """Its default; Omarchy sets preserve_split."""
        self.check_eight_tiles_come_back(preserve_split="false")

    def test_dwindle_tiles_come_back_at_another_split_width_multiplier(self):
        self.check_eight_tiles_come_back(preserve_split="false", split_width_multiplier="2.0")

    def test_dwindle_tiles_keep_their_places_around_a_group_and_a_missing_window(self):
        c = self.comp
        c.boot(MONITORS)
        opened = self.open_uneven_tiles()
        c.dispatch(f"hl.dsp.focus({{ window = {opened['f']} }})")
        c.dispatch(f"hl.dsp.group.toggle({{ window = {opened['f']} }})")
        c.open_window("foot --app-id=tab")
        before = self.tile_boxes()
        self.assertEqual(before["tab"], before["f"])
        self.snapshot("shutdown", "state")
        state = os.path.join(self.work, "state", "session.json")
        with open(state) as f:
            saved = json.load(f)
        next(w for w in saved["windows"] if w["class"] == "g")["cmd"] = "true"
        with open(state, "w") as f:
            json.dump(saved, f)
        restored = self.reboot_to_restore_tiles()
        self.assertIn("no window turned up for g", restored.stderr)
        after = self.tile_boxes()
        # g's half goes to e, the tile it was split from.
        e_at, e_size = before["e"][1:]
        g_at, g_size = before["g"][1:]
        before["e"] = (5, e_at, [g_at[0] + g_size[0] - e_at[0], e_size[1]])
        del before["g"]
        # A group's bar is not part of the box it reports, so its split can be off by its height.
        self.assert_boxes_match(after, before, slack=30)

    def test_a_terminal_whose_program_fails_at_restore_keeps_its_tile(self):
        """An agent typed at a prompt: started again at one login, failing at the next."""
        c = self.comp
        c.boot(MONITORS)
        opened = self.open_uneven_tiles()
        prompt = os.path.join(self.work, "prompt")
        with open(prompt, "w") as f:
            f.write("AGY_SANDBOX=strict agy --mode plan\n")
        starts = os.path.join(c.home, ".agy-starts")

        def count_starts():
            with open(starts) as f:
                return len(f.readlines())

        c.dispatch(f"hl.dsp.focus({{ window = {opened['d']} }})")
        c.open_window(f"foot -D {self.project} bash --rcfile {prompt} -i")
        wait_for(lambda: os.path.exists(starts), "the agent to start")
        before = self.tile_boxes()
        self.snapshot("shutdown", "state")
        # The next login has other settings for it, which it must not come back with.
        c.login = {"AGY_SANDBOX": "off", "AGY_NEW_PERMISSION": "all"}
        self.assertEqual(self.reboot_to_restore_tiles().stderr, "")
        self.assertEqual(count_starts(), 2)
        self.assert_boxes_match(self.tile_boxes(), before)

        saved = self.snapshot("shutdown", "state")
        command = next(w["cmd"] for w in saved["windows"] if w["class"] == "foot")
        self.assertEqual(shlex.split(command)[-3:], ["--no-server", "--mode", "plan"])
        with open(starts) as f:
            typed, restored = (line.split() for line in f)
        self.assertEqual(typed, ["AGY_SANDBOX=strict", "--mode", "plan"])
        self.assertEqual(restored, ["AGY_SANDBOX=strict", "--no-server", "--mode", "plan"])
        with open(os.path.join(c.home, ".agy-fails"), "w"):
            pass
        self.assertEqual(self.reboot_to_restore_tiles().stderr, "")
        self.assertEqual(count_starts(), 3)
        self.assert_boxes_match(self.tile_boxes(), before)

    def test_any_dwindle_arrangement_can_be_split_again(self):
        """Random ones, one after another, in one compositor that has to live through them."""
        c = self.comp
        c.boot(MONITORS)
        c.dispatch("hl.dsp.focus({ workspace = 5 })")
        for name in "abcdefg":
            c.open_window(f"foot --app-id={name}")
        c.dispatch("hl.dsp.focus({ workspace = 1 })")
        pick = random.Random(9)

        def random_tree(tiles):
            if len(tiles) == 1:
                return tiles[0]
            at = pick.randrange(1, len(tiles))
            ratio = pick.uniform(0.7, 1.3)
            return dwindle.Split(pick.randrange(2), ratio, random_tree(tiles[:at]), random_tree(tiles[at:]))

        def arrange(tree):
            dwindle.rebuild(tree, {client["address"]: client for client in c.clients()})
            return self.tile_boxes()

        def shuffled():
            return pick.sample([client["address"] for client in c.clients()], 7)

        with mock.patch.dict(os.environ, c.env):
            options = dwindle.read_options()
            for number in range(25):
                with self.subTest(number):
                    wanted = arrange(random_tree(shuffled()))
                    boxes = {
                        client["address"]: dwindle.to_box(client["at"], client["size"])
                        for client in c.clients()
                    }
                    arrange(random_tree(shuffled()))
                    self.assert_boxes_match(arrange(dwindle.build_tree(boxes, options)), wanted)
        self.assertIsNone(c.hypr.poll(), c.log_tail("hyprland"))
        self.assertFalse(any(client["floating"] for client in c.clients()))

    def test_session_round_trips_across_a_reboot(self):
        self.comp.boot(MONITORS)
        self.build_session()
        saved = self.snapshot("shutdown", "state")
        self.assertEqual(len(saved["windows"]), 9)
        states = {w["class"]: (w["floating"], w["pinned"], w["fullscreen"]) for w in saved["windows"]}
        self.assertEqual(states["pip"], (True, True, 0))
        self.assertEqual(states["big"], (False, False, 1))
        self.assertEqual(group_shapes(saved), [(3, ("alpha", "beta", "chromium"), ["chromium"])])

        self.comp.shutdown()
        self.comp.boot(tuple(reversed(MONITORS)))
        ids = {m["name"]: m["id"] for m in self.comp.json("monitors")}
        self.assertLess(ids["MON-B"], ids["MON-A"], "ids should swap as across a real reboot")

        # A browser Omarchy killed has recorded a crash, after which Chromium
        # refuses to restore its session; restore clears the mark before the
        # relaunch. The stand-in has no profile, so plant one.
        prefs = os.path.join(self.comp.home, ".config", "chromium", "Default", "Preferences")
        os.makedirs(os.path.dirname(prefs))
        with open(prefs, "w") as f:
            json.dump({"profile": {"exit_type": "Crashed"}}, f)

        restored = self.comp.run_script("restore", os.path.join(self.work, "state"))
        self.assertEqual(restored.stderr, "", restored.stdout + "\n" + self.comp.log_tail("hyprland"))
        self.assertIn("is the saved", restored.stdout, "each placement should be accounted for")
        after = self.snapshot("save", "state-after")

        with self.subTest("windows on their workspaces, monitors and geometry"):
            self.assertEqual(shape(after), shape(saved), self.comp.requests())
        with self.subTest("groups"):
            self.assertEqual(group_shapes(after), group_shapes(saved))
        with self.subTest("the browser is one process again"):
            pids = {c["pid"] for c in self.comp.clients() if app_name(c["class"]) == "chromium"}
            self.assertEqual(len(pids), 1)
        with self.subTest("the browser's crashed exit was marked clean before its relaunch"):
            with open(prefs) as f:
                self.assertEqual(json.load(f)["profile"]["exit_type"], "Normal")
        launched = [w["cmd"] for w in saved["windows"] if w["spawn"]]
        with self.subTest("no saved command in hyprctl's arguments, which every user can read"):
            self.assertEqual([cmd for cmd in launched if cmd in self.comp.requests()], [])
            self.assertEqual(self.comp.requests().count("exec_cmd"), len(launched))
        with self.subTest("no saved command in Hyprland's log, which logs what exec_cmd runs"):
            hyprland_log = self.comp.log_tail("hyprland", lines=None)
            self.assertEqual([cmd for cmd in launched if cmd in hyprland_log], [])
        with self.subTest("each launcher took its launch file"):
            self.assertEqual(glob.glob(os.path.join(self.work, "state", "launch.*.cmd")), [])

    def test_the_config_file_is_written_on_first_run_and_an_edit_is_honoured(self):
        """A fresh login has no config file: the first run writes one holding
        every default with a comment on each, and a class added to its exclude
        line is neither saved nor restored from then on. The whole path runs
        as it does on a desktop: the launcher, a real home, the shipped
        template read back by the interpreter the desktop has."""
        c = self.comp
        c.boot(MONITORS)
        c.dispatch("hl.dsp.focus({ workspace = 1 })")
        c.open_window("foot --app-id=notes")
        c.open_window("foot --app-id=keep")
        state = os.path.join(c.home, ".local", "state", "omarchy-last-session", "session.json")

        first = c.run_script("save")
        self.assertEqual((first.returncode, first.stderr), (0, ""), first.stdout + first.stderr)
        with open(c.config_file()) as f:
            template = f.read()
        for expected in (
            "[general]\n",
            "\nexclude =\n",
            "\n[terminals]\n",
            "\nfoot = foot, -D\n",
            "\n[chromium-browsers]\n",
        ):
            self.assertIn(expected, template)
        self.assertGreater(template.count("\n# "), 20, "every setting should come with its comment")
        with open(state) as f:
            before = json.load(f)
        self.assertEqual({w["class"] for w in before["windows"]}, {"notes", "keep"})

        with open(c.config_file(), "w") as f:
            f.write(template.replace("\nexclude =\n", "\nexclude = notes\n", 1))
        second = c.run_script("save")
        self.assertEqual((second.returncode, second.stderr), (0, ""), second.stdout + second.stderr)
        with open(state) as f:
            self.assertEqual({w["class"] for w in json.load(f)["windows"]}, {"keep"})

        # An older snapshot still holds the window; restore leaves it out too.
        with open(state, "w") as f:
            json.dump(before, f)
        c.shutdown()
        c.boot(MONITORS)
        restored = c.run_script("restore")
        self.assertEqual(
            (restored.returncode, restored.stderr), (0, ""), restored.stdout + c.log_tail("hyprland")
        )
        wait_for(lambda: {w["class"] for w in c.clients()} == {"keep"} or None, "the kept window alone")
        time.sleep(2)
        self.assertEqual({w["class"] for w in c.clients()}, {"keep"})

    def test_restore_runs_once_per_login_and_not_on_a_shell_restart(self):
        """A shell restart, such as the one `omarchy update` ends with, runs restore again in the
        same Hyprland: a window closed by hand stays closed until the next login or a manual restore."""
        c = self.comp
        c.boot(MONITORS)
        c.dispatch("hl.dsp.focus({ workspace = 1 })")
        for app_id in ("notes", "keep", "calc"):
            c.open_window(f"foot --app-id={app_id}")
        self.snapshot("save", "state")
        state = os.path.join(self.work, "state")
        everything = {"notes", "keep", "calc"}

        def classes():
            return {w["class"] for w in c.clients()}

        def close_notes():
            notes = next(w for w in c.clients() if w["class"] == "notes")
            c.dispatch(f"hl.dsp.window.close({{ window = {address(notes)} }})")
            wait_for(lambda: "notes" not in classes(), "notes to close")

        c.shutdown()
        c.boot(MONITORS)
        login = c.run_script("restore", state, options=["--login"])
        self.assertEqual(login.stderr, "", login.stdout + c.log_tail("hyprland"))
        wait_for(lambda: classes() == everything, "the three windows")

        close_notes()
        shell_restart = c.run_script("restore", state, options=["--login"])
        self.assertEqual(shell_restart.returncode, 0, shell_restart.stdout + shell_restart.stderr)
        self.assertIn("already ran", shell_restart.stderr)
        time.sleep(2)
        self.assertEqual(classes(), {"keep", "calc"})

        manual = c.run_script("restore", state)
        self.assertEqual(manual.stderr, "", manual.stdout + c.log_tail("hyprland"))
        wait_for(lambda: classes() == everything, "notes back from a manual restore")

        close_notes()
        after_manual = c.run_script("restore", state, options=["--login"])
        self.assertIn("already ran", after_manual.stderr)
        time.sleep(2)
        self.assertEqual(classes(), {"keep", "calc"})

        c.shutdown()
        c.boot(MONITORS)
        next_login = c.run_script("restore", state, options=["--login"])
        self.assertEqual(next_login.stderr, "", next_login.stdout + c.log_tail("hyprland"))
        wait_for(lambda: classes() == everything, "the three windows again")

    def save_and_reboot(self, *commands):
        """Opens each command's window on workspace 1, saves to `state`, and logs out and back in;
        returns the snapshot."""
        c = self.comp
        c.boot(MONITORS)
        c.dispatch("hl.dsp.focus({ workspace = 1 })")
        for command in commands:
            c.open_window(command)
        saved = self.snapshot("save", "state")
        c.shutdown()
        c.boot(MONITORS)
        return saved

    def classes(self):
        return sorted(w["class"] for w in self.comp.clients())

    def test_two_restores_at_once_open_each_window_once(self):
        """A manual restore can start during the login one, and a shell restart starts a second."""
        self.save_and_reboot("foot --app-id=notes", "foot --app-id=keep")
        state = os.path.join(self.work, "state")
        first, second = (self.comp.start_script("restore", state) for _ in range(2))
        outputs = [script.communicate(timeout=120) for script in (first, second)]
        self.assertEqual(sum("another restore is running" in err for _, err in outputs), 1, outputs)
        wait_for(lambda: self.classes() == ["keep", "notes"], "both windows")
        time.sleep(3)
        self.assertEqual(self.classes(), ["keep", "notes"], "no window should open twice")

    def test_a_stopped_restore_lets_go_of_the_workspaces_it_held(self):
        """A held workspace stays until Hyprland exits unless restore switches its rule off. SIGTERM,
        as systemd stops the shell with, lets restore do so; after SIGKILL the next restore does."""
        c = self.comp
        c.boot(MONITORS)
        # Workspace 3 is created on the focused monitor, so go through 1.
        c.dispatch("hl.dsp.focus({ workspace = 1 })")
        c.dispatch("hl.dsp.focus({ workspace = 3 })")
        c.open_window("foot --app-id=slow")
        c.dispatch("hl.dsp.focus({ workspace = 1 })")
        saved = self.snapshot("save", "state")
        # An app that never shows its window, so restore holds workspace 3 until it gives up.
        for window in saved["windows"]:
            window["cmd"] = "sleep 40"
        state = os.path.join(self.work, "state")
        with open(os.path.join(state, "session.json"), "w") as f:
            json.dump(saved, f)
        c.shutdown()
        c.boot(MONITORS)

        def is_held():
            return any(w["id"] == 3 for w in c.json("workspaces"))

        self.assertFalse(is_held(), "a fresh login should have no workspace 3")
        for stop, options in ((signal.SIGKILL, ["--login"]), (signal.SIGTERM, [])):
            with self.subTest(signal.Signals(stop).name):
                restore = c.start_script("restore", state, options=options)
                wait_for(is_held, "restore to hold workspace 3")
                restore.send_signal(stop)
                restore.communicate(timeout=30)
                if stop == signal.SIGKILL:
                    time.sleep(2)
                    self.assertTrue(is_held(), "nothing is left to switch the hold off")
                    login_again = c.run_script("restore", state, options=["--login"])
                    self.assertIn("already ran", login_again.stderr)
                wait_for(lambda: not is_held(), "workspace 3 to go", log=lambda: c.log_tail("hyprland"))

    def test_a_snapshot_saved_before_the_replay_checks_is_not_restored(self):
        """Its commands may come from a sandboxed window that today's checks would not save."""
        saved = self.save_and_reboot("foot --app-id=notes")
        del saved["replay_checks"]
        state = os.path.join(self.work, "state")
        with open(os.path.join(state, "session.json"), "w") as f:
            json.dump(saved, f)
        restored = self.comp.run_script("restore", state)
        self.assertIn("saved before", restored.stderr)
        time.sleep(3)
        self.assertEqual(self.classes(), [])

    def test_restore_logs_no_window_title(self):
        """The journal is readable beyond this user, and a terminal's title is often its command line."""
        secret = "mysql -uroot -pS3cret"
        saved = self.save_and_reboot(f"foot --app-id=db --title={shlex.quote(secret)} sleep 600")
        self.assertEqual([w["title"] for w in saved["windows"]], [secret])
        restored = self.comp.run_script("restore", os.path.join(self.work, "state"))
        wait_for(lambda: self.classes() == ["db"], "the window")
        self.assertIn("is the saved window", restored.stdout)
        self.assertNotIn("S3cret", restored.stdout + restored.stderr)

    def test_a_state_dir_written_with_a_trailing_slash_still_restores(self):
        """The launcher Hyprland runs reads the config itself and checks each launch file's directory."""
        self.save_and_reboot("foot --app-id=notes")
        restored = self.comp.run_script("restore", os.path.join(self.work, "state") + "/")
        self.assertEqual(restored.stderr, "", restored.stdout)
        wait_for(lambda: self.classes() == ["notes"], "the window")

    def test_two_windows_of_one_browser_keep_their_own_monitors(self):
        """One process, two windows, the same class: only their titles say
        which is which. Swap them and each comes back on the other's monitor."""
        c = self.comp
        c.boot(MONITORS)
        with open(os.path.join(c.home, ".fakebrowser-windows"), "w") as f:
            f.write("2\n")
        c.dispatch("hl.dsp.focus({ workspace = 1 })")
        opened = c.open_windows("chromium", count=2)
        stray = next(w for w in opened if c.window(w)["title"].startswith("tab 2"))
        other = c.shown_workspaces()["MON-B"]
        c.dispatch(
            f"hl.dsp.window.move({{ workspace = {other}, follow = false, window = {address(stray)} }})"
        )
        wait_for(lambda: c.window(stray)["workspace"]["name"] == other, "the second window to reach MON-B")

        saved = self.snapshot("shutdown", "state")
        before = tabs_by_monitor(saved)
        self.assertEqual(
            len(set(before.values())), 2, f"the two windows should start on different monitors: {before}"
        )

        c.shutdown()
        c.boot(MONITORS)
        restored = c.run_script("restore", os.path.join(self.work, "state"))
        self.assertEqual(restored.stderr, "", restored.stdout + "\n" + c.log_tail("hyprland"))
        after = self.snapshot("save", "state-after")
        self.assertEqual(tabs_by_monitor(after), before, c.requests())

    def test_real_browser_windows_come_back_on_their_own_monitors(self):
        """Brave windows came back on each other's monitors in 4 of 12 boots in
        September 2026. Chromium reopens its windows all at once, each titled
        with whatever its page shows so far, and a window whose page had moved
        on since the save, or still showed only the site's name, was paired
        with another window's entry. Here a real Chromium reopens pages whose
        titles arrive after the page, as the real sites' do."""
        c = self.comp
        c.boot(MONITORS)
        other = int(c.shown_workspaces()["MON-B"])
        self.write_browser_pages()

        def open_page(name):
            return c.open_window(f"{CHROMIUM} {CHROMIUM_FLAGS} --new-window file://{c.home}/{name}")

        # Started bare, as from the app launcher, so its command line names no
        # page; its first window is closed once the others are open.
        c.dispatch("hl.dsp.focus({ workspace = 1 })")
        blank = c.open_window(f"{CHROMIUM} {CHROMIUM_FLAGS}")
        trade = open_page("trade.html")
        # workspace 3 is created on the focused monitor, MON-A
        c.dispatch("hl.dsp.focus({ workspace = 3 })")
        dashboard = open_page("dashboard.html")
        c.dispatch(f"hl.dsp.focus({{ workspace = {other} }})")
        news = open_page("home.html")
        c.dispatch(f"hl.dsp.window.close({{ window = {address(blank)} }})")
        wait_for(
            lambda: blank["address"] not in {w["address"] for w in c.clients()}, "the blank window to close"
        )
        wait_for(lambda: "Trade BTCUSDT" in c.window(trade)["title"], "the price to load")
        wait_for(lambda: c.window(dashboard)["title"].startswith("JobBot"), "the dashboard")
        wait_for(lambda: c.window(news)["title"].startswith("Home / X"), "the news page")

        saved = self.snapshot("save", "state")
        before = browser_windows(saved)
        self.assertEqual(before, {"trade": (1, "MON-A"), "dashboard": (3, "MON-A"), "news": (other, "MON-B")})
        wait_for(lambda: c.window(news)["title"].startswith("Brent oil"), "the news window to move on")
        wait_for(
            lambda: self.has_chromium_saved(("trade.html", "dashboard.html", "article.html")),
            "Chromium to write its profile",
        )
        c.shutdown()
        wait_for(lambda: not is_running(trade["pid"]), "Chromium to exit with its compositor")

        c.boot(MONITORS)
        restored = c.run_script("restore", os.path.join(self.work, "state"))
        self.assertEqual(restored.stderr, "", restored.stdout + "\n" + c.log_tail("hyprland"))
        self.wait_for_pages(before)
        after = self.snapshot("save", "state-after")
        self.assertEqual(browser_windows(after), before, restored.stdout)

    def test_a_browser_omarchy_keeps_running_hidden_comes_back_with_its_windows(self):
        """Omarchy 4.6 starts the browser with no window at login and opens every window through
        it. Saved with that launch's --no-startup-window, Brave's windows reopened nothing, and at
        the next login restore's launch went to that login's hidden Brave, which ignores
        --restore-last-session and opened one New Tab window (2026-12-06)."""
        c = self.comp
        c.boot(MONITORS)
        other = int(c.shown_workspaces()["MON-B"])
        self.write_browser_pages()
        hidden = self.start_hidden_browser()
        c.dispatch("hl.dsp.focus({ workspace = 1 })")
        dashboard = c.open_window(f"{CHROMIUM} {CHROMIUM_FLAGS} --new-window file://{c.home}/dashboard.html")
        c.dispatch(f"hl.dsp.focus({{ workspace = {other} }})")
        news = c.open_window(f"{CHROMIUM} {CHROMIUM_FLAGS} --new-window file://{c.home}/article.html")
        self.assertEqual(
            {dashboard["pid"], news["pid"]}, {hidden}, "the windows should be the hidden browser's"
        )
        wait_for(lambda: c.window(dashboard)["title"].startswith("JobBot"), "the dashboard")
        wait_for(lambda: c.window(news)["title"].startswith("Brent oil"), "the news page")

        pages = ("dashboard.html", "article.html")
        wait_for(lambda: self.has_chromium_saved(pages), "Chromium to write its profile")
        # What the plugin's Logout row runs: the browser quits with its windows written down.
        saved = self.snapshot("shutdown", "state")
        before = browser_windows(saved)
        self.assertEqual(before, {"dashboard": (1, "MON-A"), "news": (other, "MON-B")})
        wait_for(lambda: not is_running(hidden), "the hidden browser to quit")
        self.assertTrue(self.has_chromium_saved(pages))
        c.shutdown()

        c.boot(MONITORS)
        self.start_hidden_browser()
        restored = c.run_script("restore", os.path.join(self.work, "state"))
        self.assertEqual(restored.stderr, "", restored.stdout + "\n" + c.log_tail("hyprland"))
        self.wait_for_pages(before)
        after = self.snapshot("save", "state-after")
        self.assertEqual(browser_windows(after), before, restored.stdout)

    def test_a_web_app_and_its_browser_come_back_as_themselves(self):
        """A web app is a window of its browser's process, and /proc shows the command line
        of whichever launch started that process. WhatsApp started Chrome, so every Chrome
        window was saved as WhatsApp and restore brought back WhatsApp alone (2026-09-25).
        The second login is the usual one: restore starts the browser and the web app joins it."""
        self.comp.boot(MONITORS)
        self.write_browser_pages()
        self.write_chromium_flags()
        self.assert_web_app_comes_back_beside_its_browser(
            "omarchy-launch-webapp https://web.whatsapp.com/", "web.whatsapp.com", "--app="
        )

    def test_an_installed_web_app_and_its_browser_come_back_as_themselves(self):
        """An app installed with the browser's Install button opens with --app-id, in the
        browser's process as well. Saved with the browser's command line, Brave's WhatsApp Web
        came back as a blank browser window (2026-09-25). Installed here the same way, it gets
        a class and a .desktop entry shaped as Brave's are."""
        self.comp.boot(MONITORS)
        self.write_browser_pages()
        self.write_chromium_flags()
        app_command = self.comp.install_web_app(self.serve(INSTALLABLE_APP) + "/chat.html")
        self.assert_web_app_comes_back_beside_its_browser(app_command, "WhatsApp Web", "--app-id=")

    def test_a_browser_comes_back_in_the_profile_and_with_the_page_it_was_started_with(self):
        """The page of the command line opened under another account: the profile was taken from Local
        State, which names that of the run before for some seconds (marketplace review of 58b6542). The
        session has the page as well, so launched with it, each login added one more tab."""
        site, visits = self.serve_accounts()
        self.open_as("Profile 2", f"{site}/mail")
        self.wait_for_titles("mail of work")
        self.snapshot("save", "state")
        for state, state_after in (("state", "state-1"), ("state-1", "state-2")):
            with self.subTest(state):
                visits.clear()
                self.restore_after_reboot(state, ("/mail",), "Profile 2")
                self.wait_for_titles("mail of work")
                self.assertEqual(visits, [("mail", "work")])
                self.snapshot("save", state_after)

    def test_with_two_profiles_open_no_page_moves_to_the_other_account(self):
        site, visits = self.serve_accounts()
        c = self.comp
        self.open_as("Profile 2", f"{site}/mail")
        self.open_as("Default", f"{site}/feed")
        self.wait_for_titles("mail of work", "feed of home")
        self.wait_for_last_profile("Default")
        self.snapshot("save", "state")
        c.shutdown()
        c.boot(MONITORS)
        visits.clear()
        # Chromium restores the session of one profile only, so the sweep waits for the other's window.
        c.run_script("restore", os.path.join(self.work, "state"), "sweep_timeout = 6\n")
        self.wait_for_titles("mail of work")
        self.assertEqual(visits, [("mail", "work")])

    def test_the_profile_restore_chose_gives_way_to_the_one_the_user_changed_to(self):
        """Restore's own launch names a profile, which the next save took for the user's choice."""
        site, visits = self.serve_accounts()
        c = self.comp
        c.open_window(f"{CHROMIUM} {site}/feed")
        self.wait_for_titles("feed of home")
        self.snapshot("save", "state")
        self.restore_after_reboot("state", ("/feed",))
        self.wait_for_titles("feed of home")
        self.open_as("Profile 2", f"{site}/mail")
        self.wait_for_titles("feed of home", "mail of work")
        self.wait_for_last_profile("Profile 2")
        self.snapshot("save", "state-1")
        wait_for(lambda: self.has_chromium_saved(("/mail",), "Profile 2"), "Chromium to write its profile")
        c.shutdown()
        c.boot(MONITORS)
        visits.clear()
        c.run_script("restore", os.path.join(self.work, "state-1"), "sweep_timeout = 6\n")
        self.wait_for_titles("mail of work")
        self.assertEqual(visits, [("mail", "work")])

    def test_a_browser_comes_back_in_the_profile_that_is_left_open(self):
        """Its command line still names the profile and the page of its first window, closed since."""
        site, visits = self.serve_accounts()
        c = self.comp
        first = self.open_as("Profile 2", f"{site}/mail")
        self.wait_for_titles("mail of work")
        self.open_as("Default", f"{site}/feed")
        c.dispatch(f"hl.dsp.window.close({{ window = {address(first)} }})")
        self.wait_for_titles("feed of home")
        # Chromium unloads a profile once its last window has closed.
        history = os.path.join(c.home, ".config", "chromium", "Profile 2", "History")
        wait_for(lambda: history not in list_open_files(first["pid"]), "Chromium to unload the first profile")
        self.snapshot("save", "state")
        visits.clear()
        self.restore_after_reboot("state", ("/feed",))
        self.wait_for_titles("feed of home")
        self.assertEqual(visits, [("feed", "home")])

    def test_a_web_app_and_its_browser_come_back_in_a_profile_each(self):
        """The web app started the browser, so its profile is on the command line of both windows."""
        site, visits = self.serve_accounts()
        self.comp.open_window(f"{CHROMIUM} '--profile-directory=Profile 2' --app={site}/chat")
        self.open_as("Default", f"{site}/feed")
        self.wait_for_titles("chat of work", "feed of home")
        self.snapshot("save", "state")
        visits.clear()
        self.restore_after_reboot("state", ("/feed",))
        self.wait_for_titles("chat of work", "feed of home")
        self.assertEqual(sorted(visits), [("chat", "work"), ("feed", "home")])

    def test_a_browser_told_its_directory_by_a_variable_comes_back_in_it(self):
        """The next login does not have the variable, and the default directory has another account."""
        site, visits = self.serve_accounts()
        c = self.comp
        self.write_profile(os.path.join(c.home, "other browser", "Default"), "work")
        c.open_window(f"env 'CHROME_USER_DATA_DIR={c.home}/other browser' {CHROMIUM} {site}/mail")
        self.wait_for_titles("mail of work")
        self.snapshot("save", "state")
        visits.clear()
        self.restore_after_reboot("state", ("/mail",), "../../other browser/Default")
        self.wait_for_titles("mail of work")
        self.assertEqual(visits, [("mail", "work")])

    def test_an_editor_is_launched_once_for_all_of_its_windows(self):
        """One process serves every window of the editor and it reopens them
        itself, so launching it once per window adds a spare with no project in
        it and leaves the real one unaccounted for."""
        c = self.comp
        c.boot(MONITORS)
        with open(os.path.join(c.home, ".fakeeditor-windows"), "w") as f:
            f.write("2\n")
        c.dispatch("hl.dsp.focus({ workspace = 1 })")
        opened = c.open_windows("code", count=2)
        stray = next(w for w in opened if c.window(w)["title"].startswith("project 2"))
        c.dispatch(f"hl.dsp.window.move({{ workspace = 2, follow = false, window = {address(stray)} }})")
        wait_for(lambda: c.window(stray)["workspace"]["id"] == 2, "the second window to reach workspace 2")

        saved = self.snapshot("shutdown", "state")
        with self.subTest("one launch serves both windows"):
            self.assertEqual([w["spawn"] for w in saved["windows"] if w["class"] == "code"], [True, False])
        before = editor_windows(saved)
        self.assertEqual(sorted(before.values()), [1, 2], before)

        c.shutdown()
        c.boot(MONITORS)
        restored = c.run_script("restore", os.path.join(self.work, "state"))
        self.assertEqual(restored.stderr, "", restored.stdout + "\n" + c.log_tail("hyprland"))
        after = self.snapshot("save", "state-after")
        with self.subTest("both projects back, and nothing spare"):
            self.assertEqual(editor_windows(after), before, c.requests())

    def test_an_office_suite_is_launched_once_for_all_of_its_windows(self):
        """One process serves every window, and a second launch joins it rather
        than opening one, so launching per saved window would only race a
        second instance. It reopens nothing itself, so one window returns and
        the sweep waits its full time before reporting the rest."""
        c = self.comp
        c.boot(MONITORS)
        c.dispatch("hl.dsp.focus({ workspace = 1 })")
        doc = c.open_window(f"libreoffice --writer {self.project}/notes.odt")
        centre = c.open_window("libreoffice")
        self.assertEqual(doc["pid"], centre["pid"], "both windows should belong to one process")

        saved = self.snapshot("shutdown", "state")
        office = sorted(saved["windows"], key=lambda w: w["class"])
        self.assertEqual([w["class"] for w in office], ["libreoffice-writer", "soffice"])
        with self.subTest("one launch serves every window of the instance"):
            self.assertEqual([w["spawn"] for w in office], [True, False])

        c.shutdown()
        c.boot(MONITORS)
        # The start centre never comes back, so the sweep runs to its end. The window that
        # does come back maps within a second, well inside 10 s.
        restored = c.run_script("restore", os.path.join(self.work, "state"), "sweep_timeout = 10\n")
        with self.subTest("launched once, not once per saved window"):
            self.assertEqual(c.requests().count("exec_cmd"), 1, c.requests())
        with self.subTest("one instance, and it is the only thing running"):
            self.assertEqual(len({w["pid"] for w in c.clients()}), 1, c.clients())
        with self.subTest("the window it cannot reopen is reported"):
            self.assertIn("no window turned up", restored.stderr)

    def test_steam_comes_back_without_the_game_it_was_started_for(self):
        """Steam's window belongs to a helper whose relative path cannot be
        replayed, so restore goes to a .desktop entry, and every game shortcut
        Steam writes is also an entry that runs steam. Omarchy floats Steam by
        rule, so it comes back floating and has to be tiled to rejoin its
        group."""
        c = self.comp
        c.boot(MONITORS)
        self.write_desktop_entry("steam.desktop", "steam %U")
        self.write_desktop_entry("Warhammer 40,000 Boltgun.desktop", "steam steam://rungameid/2005010")
        c.dispatch("hl.dsp.focus({ workspace = 1 })")
        opened = c.open_windows("steam steam://rungameid/2005010", count=2)
        game = next(w for w in opened if w["class"].startswith("steam_app_"))
        os.kill(game["pid"], signal.SIGTERM)
        wait_for(
            lambda: all(not w["class"].startswith("steam_app_") for w in c.clients()), "the game to close"
        )
        steam = next(w for w in opened if w["class"] == "steam")
        notes = address(c.open_window("foot --app-id=notes"))
        c.dispatch(f"hl.dsp.window.float({{ action = 'off', window = {address(steam)} }})")
        c.dispatch(f"hl.dsp.group.toggle({{ window = {notes} }})")
        c.lua(f"hl.get_window({notes}).group:add(hl.get_window({address(steam)}))")
        wait_for(lambda: len(c.window(steam)["grouped"]) == 2, "Steam to join the group")

        saved = self.snapshot("shutdown", "state")
        self.assertEqual(
            sorted((w["class"], w["cmd"]) for w in saved["windows"]),
            [("notes", "foot --app-id=notes"), ("steam", "steam")],
        )
        self.assertEqual(group_shapes(saved), [(1, ("notes", "steam"), ["steam"])])

        c.shutdown()
        c.boot(MONITORS)
        restored = c.run_script("restore", os.path.join(self.work, "state"))
        self.assertEqual(restored.stderr, "", restored.stdout + "\n" + c.log_tail("hyprland"))
        time.sleep(1)  # a game started by mistake maps moments after the client
        self.assertEqual(sorted(w["class"] for w in c.clients()), ["notes", "steam"], c.requests())
        after = self.snapshot("save", "state-after")
        with self.subTest("tiled again, and back in its group"):
            self.assertEqual(shape(after), shape(saved), c.requests())
            self.assertEqual(group_shapes(after), group_shapes(saved), c.requests())

    def make_group(self, tabs, shown=None, fullscreen=None):
        """Groups the windows at the addresses in `tabs`, in that order, then shows the
        one at `shown` by focusing it, and sets it `fullscreen` or `maximized` if asked."""
        c = self.comp
        first, *rest = tabs
        c.dispatch(f"hl.dsp.group.toggle({{ window = {first} }})")
        for tab in rest:
            c.lua(f"hl.get_window({first}).group:add(hl.get_window({tab}))")
        if shown is not None:
            c.dispatch(f"hl.dsp.focus({{ window = {shown} }})")
        if fullscreen is not None:
            target = f"mode = '{fullscreen}', action = 'set', window = {shown}"
            c.dispatch(f"hl.dsp.window.fullscreen({{ {target} }})")

    def open_scrambled_group(self):
        """Four windows on workspace 1, grouped in neither the order they opened in
        nor its reverse. The last one to join is the one shown."""
        c = self.comp
        c.dispatch("hl.dsp.focus({ workspace = 1 })")
        opened = {
            name: address(c.open_window(f"foot --app-id={name}")) for name in ("one", "two", "three", "four")
        }
        self.make_group([opened[name] for name in ("three", "one", "four", "two")])
        groups = describe_groups(c.clients())
        tabs = (("three", False, 0), ("one", False, 0), ("four", False, 0), ("two", True, 0))
        self.assertEqual(groups, [("1", tabs)])
        return groups

    def reboot_and_restore(self, settings="", env=None):
        """Logs out and back in, then restores the snapshot saved to the state directory
        `state`, with `settings` added to the config file and `env` to restore's environment."""
        c = self.comp
        c.shutdown()
        c.boot(MONITORS)
        restored = c.run_script("restore", os.path.join(self.work, "state"), settings, env)
        self.assertEqual(restored.stderr, "", restored.stdout + "\n" + c.log_tail("hyprland"))

    def test_a_group_comes_back_with_its_tabs_in_their_order(self):
        """Tabs came back in the order their windows turned up, which follows the
        order restore launched them in, so only the saved order passes here."""
        self.comp.boot(MONITORS)
        before = self.open_scrambled_group()
        self.snapshot("shutdown", "state")
        self.reboot_and_restore()
        self.assertEqual(describe_groups(self.comp.clients()), before, self.comp.requests())

    def test_tabs_keep_their_order_when_a_tab_takes_focus_while_its_group_is_built(self):
        """group:add puts a window after the current tab, and a tab that takes focus
        becomes the current one. bin/hyprctl focuses the first tab before each window
        restore adds, as an app asking for focus at that moment would."""
        self.comp.boot(MONITORS)
        before = self.open_scrambled_group()
        self.snapshot("shutdown", "state")
        self.reboot_and_restore(env={"OLS_FOCUS_BEFORE_GROUP_ADD": "1"})
        self.assertEqual(describe_groups(self.comp.clients()), before, self.comp.requests())

    def test_each_group_comes_back_showing_its_tab_in_its_fullscreen_mode(self):
        """Each window that joins a group becomes its shown tab, and joining clears its
        fullscreen. Three groups of the same apps: one shown first and maximized, one
        shown last, and one shown in the middle, fullscreen, on a workspace no monitor shows."""
        c = self.comp
        c.boot(MONITORS)
        for workspace, tabs, mode in (
            (1, ("one", "two", "three"), "maximized"),
            (2, ("two", "three", "one"), None),
            (3, ("three", "one", "two"), "fullscreen"),
        ):
            # Through 1, so that 3 is made on MON-A, where 1 then hides it.
            c.dispatch("hl.dsp.focus({ workspace = 1 })")
            c.dispatch(f"hl.dsp.focus({{ workspace = {workspace} }})")
            opened = {name: address(c.open_window(f"foot --app-id={name}")) for name in sorted(tabs)}
            self.make_group([opened[name] for name in tabs], opened["one"], mode)
        c.dispatch("hl.dsp.focus({ workspace = 1 })")
        before = describe_groups(c.clients())
        self.assertEqual(
            before,
            [
                ("1", (("one", True, 1), ("two", False, 0), ("three", False, 0))),
                ("2", (("two", False, 0), ("three", False, 0), ("one", True, 0))),
                ("3", (("three", False, 0), ("one", True, 2), ("two", False, 0))),
            ],
        )
        self.snapshot("shutdown", "state")
        self.reboot_and_restore()
        self.assertEqual(describe_groups(c.clients()), before, c.requests())

    def test_groups_that_lost_a_window_come_back_without_it(self):
        """The shown tab's app is left out at restore, so its group has no tab to show
        again and no fullscreen to put back. A group left with one window is no group,
        and that window keeps the maximized state its group was shown in."""
        c = self.comp
        c.boot(MONITORS)
        c.dispatch("hl.dsp.focus({ workspace = 1 })")
        first = {name: address(c.open_window(f"foot --app-id={name}")) for name in ("one", "two", "three")}
        self.make_group(list(first.values()), first["two"], "maximized")
        c.dispatch("hl.dsp.focus({ workspace = 2 })")
        second = {name: address(c.open_window(f"foot --app-id={name}")) for name in ("four", "five")}
        self.make_group(list(second.values()), second["five"], "maximized")
        self.assertEqual(
            describe_groups(c.clients()),
            [
                ("1", (("one", False, 0), ("two", True, 1), ("three", False, 0))),
                ("2", (("four", False, 0), ("five", True, 1))),
            ],
        )
        self.snapshot("shutdown", "state")
        self.reboot_and_restore(settings="exclude = two, four\n")
        left = [("1", (("one", False, 0), ("three", True, 0)))]
        self.assertEqual(describe_groups(c.clients()), left, c.requests())
        five = next(w for w in c.clients() if w["class"] == "five")
        self.assertEqual((five["grouped"], five["fullscreen"]), ([], 1), c.requests())

    def test_a_group_behind_a_fullscreen_window_comes_back_showing_its_tab(self):
        """While another window is fullscreen over a group, hyprctl reports none of the
        group's tabs as visible, as with a game over a group holding Steam (2026-10-17)."""
        c = self.comp
        c.boot(MONITORS)
        c.dispatch("hl.dsp.focus({ workspace = 1 })")
        opened = {
            name: address(c.open_window(f"foot --app-id={name}")) for name in ("one", "two", "three", "game")
        }
        self.make_group([opened[name] for name in ("one", "two", "three")], opened["two"])
        c.dispatch(
            f"hl.dsp.window.fullscreen({{ mode = 'fullscreen', action = 'set', window = {opened['game']} }})"
        )
        covered = [("1", (("one", False, 0), ("two", False, 0), ("three", False, 0)))]
        self.assertEqual(describe_groups(c.clients()), covered)
        self.snapshot("shutdown", "state")
        self.reboot_and_restore()
        game = next(w for w in c.clients() if w["class"] == "game")
        self.assertEqual((game["fullscreen"], describe_groups(c.clients())), (2, covered), c.requests())
        c.dispatch(
            f"hl.dsp.window.fullscreen({{ mode = 'fullscreen', action = 'unset', window = {address(game)} }})"
        )
        shown = [("1", (("one", False, 0), ("two", True, 0), ("three", False, 0)))]
        self.assertEqual(describe_groups(c.clients()), shown, c.requests())

    def test_a_snapshot_without_tab_order_still_gets_its_groups(self):
        """Snapshots saved before 2026-10-17 hold no group_position or shown_in_group,
        and their tabs come back in the order the sweep paired the windows in."""
        c = self.comp
        c.boot(MONITORS)
        self.open_scrambled_group()
        saved = self.snapshot("shutdown", "state")
        for w in saved["windows"]:
            del w["group_position"], w["shown_in_group"]
        with open(os.path.join(self.work, "state", "session.json"), "w") as f:
            json.dump(saved, f)
        self.reboot_and_restore()
        members = [
            (workspace, sorted(tab[0] for tab in tabs)) for workspace, tabs in describe_groups(c.clients())
        ]
        self.assertEqual(members, [("1", ["four", "one", "three", "two"])], c.requests())

    def test_a_terminal_comes_back_with_its_tabs_and_splits(self):
        """A kitty with remote control on describes its own instance, so the
        snapshot holds every tab, split and working directory of it. One launch
        replays the lot, which is why the second window is not launched again."""
        c = self.comp
        c.boot(MONITORS)
        self.write_kitty_config()
        c.dispatch("hl.dsp.focus({ workspace = 1 })")
        pid = c.open_window("kitty")["pid"]
        # Its window maps before it listens on its socket.
        wait_for(lambda: c.kitten(pid, "ls", check=False), "kitty to listen")
        # An overlay takes a pane id and no group id, so the ids of later panes and groups differ.
        overlay = c.kitten(pid, "launch", "--type=overlay").strip()
        c.kitten(pid, "close-window", "--match", f"id:{overlay}")
        c.kitten(pid, "launch", "--type=window", "--location=vsplit", "--cwd=/usr")
        c.kitten(pid, "launch", "--type=window", "--location=hsplit", "--cwd=/var")
        c.kitten(pid, "launch", "--type=tab", "--tab-title=logs", "--cwd=/etc")
        before = kitty_shape(c.kitten(pid, "ls"))
        self.assertEqual(len(before[0]), 2, before)
        self.assertIn("one", before[0][0][2], "the tab has no splits")

        saved = self.snapshot("shutdown", "state")
        kitty_windows = [w for w in saved["windows"] if w["class"] == "kitty"]
        self.assertEqual(len(kitty_windows), 1, saved["windows"])
        self.assertIn("--session", kitty_windows[0]["cmd"])

        c.shutdown()
        c.boot(MONITORS)
        restored = c.run_script("restore", os.path.join(self.work, "state"))
        self.assertEqual(restored.stderr, "", restored.stdout + "\n" + c.log_tail("hyprland"))
        live = wait_for(
            lambda: [w for w in c.clients() if w["class"] == "kitty"], "kitty to come back", log=c.requests
        )
        self.assertEqual(len(live), 1, live)
        listing = wait_for(
            lambda: c.kitten(live[0]["pid"], "ls", check=False), "the restored kitty to describe itself"
        )
        self.assertEqual(kitty_shape(listing), before, c.requests())

    def test_an_agent_typed_in_a_kitty_pane_comes_back_in_its_pane(self):
        c = self.comp
        c.boot(MONITORS)
        self.write_kitty_config()
        # Values with a line break, quotes and nothing in them, as bash writes them.
        options = r"""--mode plan --settings $'{\n "a": "it\'s $HOME"}' --agent ''"""
        prompt, starts = os.path.join(self.work, "prompt"), os.path.join(c.home, ".agy-starts")
        with open(prompt, "w") as f:
            f.write("agy " + options + "\n")
        pid = c.open_window("kitty")["pid"]
        wait_for(lambda: c.kitten(pid, "ls", check=False), "kitty to listen")
        launch = ("launch", "--type=window", "--location=vsplit", "--cwd=/usr")
        c.kitten(pid, *launch, "bash", "--rcfile", prompt, "-i")
        wait_for(lambda: os.path.exists(starts), "the agent to start")
        before = kitty_directories(c.kitten(pid, "ls"))
        self.snapshot("shutdown", "state")
        c.shutdown()
        # It fails this time, and its pane stays.
        with open(os.path.join(c.home, ".agy-fails"), "w"):
            pass
        c.boot(MONITORS)
        restored = c.run_script("restore", os.path.join(self.work, "state"))
        self.assertEqual(restored.stderr, "", restored.stdout + "\n" + c.log_tail("hyprland"))
        live = wait_for(lambda: [w for w in c.clients() if w["class"] == "kitty"], "kitty to come back")
        listing = wait_for(lambda: c.kitten(live[0]["pid"], "ls", check=False), "kitty to listen again")
        self.assertEqual(kitty_directories(listing), before)
        wait_for(lambda: len(pathlib.Path(starts).read_text().splitlines()) == 2, "the agent to start again")
        given = subprocess.run(
            ["bash", "-c", f"printf '%q ' {options}"], capture_output=True, text=True
        ).stdout
        self.assertEqual(pathlib.Path(starts).read_text().splitlines(), [given, "--no-server " + given])
        self.assertEqual(kitty_directories(c.kitten(live[0]["pid"], "ls")), before)

    def test_an_agent_in_one_window_of_a_shared_terminal_comes_back_once(self):
        """kitty --single-instance runs every window in one process, as ghostty can."""
        c = self.comp
        c.boot(MONITORS)
        prompt, starts = os.path.join(self.work, "prompt"), os.path.join(c.home, ".agy-starts")
        with open(prompt, "w") as f:
            f.write("agy --mode plan\n")
        opened = {}
        shells = ((1, "/usr", "--norc"), (3, "/var", f"--rcfile {prompt}"), (4, "/etc", "--norc"))
        for workspace, directory, option in shells:
            c.dispatch(f"hl.dsp.focus({{ workspace = {workspace} }})")
            opened[workspace] = c.open_window(f"kitty --single-instance -d {directory} bash {option} -i")
        wait_for(lambda: os.path.exists(starts), "the agent to start")
        self.assertEqual(len({w["pid"] for w in opened.values()}), 1)

        def commands(saved):
            return {w["workspace"]["id"]: shlex.split(w["cmd"]) for w in saved["windows"]}

        before = commands(self.snapshot("shutdown", "state"))
        self.assertEqual({ws: cmd[2] for ws, cmd in before.items()}, {1: "/usr", 3: "/var", 4: "/etc"})
        self.assertEqual([ws for ws, cmd in before.items() if "agy" in cmd], [3])
        c.shutdown()
        c.boot(MONITORS)
        restored = c.run_script("restore", os.path.join(self.work, "state"), options=("--login",))
        self.assertEqual(restored.stderr, "", restored.stdout + c.log_tail("hyprland"))
        wait_for(lambda: len(pathlib.Path(starts).read_text().splitlines()) == 2, "the agent to start again")
        self.assertEqual(
            pathlib.Path(starts).read_text().splitlines(), ["--mode plan ", "--no-server --mode plan "]
        )
        self.assertEqual(commands(self.snapshot("save", "state")), before)

    def test_a_session_from_two_monitors_comes_back_on_one(self):
        """Undocked between logins. The second monitor's windows have nowhere
        of their own to go, so they must land on the one that is left rather
        than off the side of it, where no bind can reach them."""
        self.comp.boot(MONITORS)
        self.comp.dispatch("hl.dsp.focus({ monitor = 'MON-B' })")
        self.comp.open_window("foot --app-id=notes")
        calc = self.comp.open_window("foot --app-id=calc")
        target = address(calc)
        self.comp.dispatch(f"hl.dsp.window.float({{ action = 'on', window = {target} }})")
        self.comp.dispatch(f"hl.dsp.window.resize({{ x = 500, y = 300, window = {target} }})")
        self.comp.dispatch(f"hl.dsp.window.move({{ x = 2400, y = 200, window = {target} }})")
        wait_for(
            lambda: self.comp.window(calc)["at"] == [2400, 200], "the floating window to settle on MON-B"
        )
        saved = self.snapshot("shutdown", "state")
        self.assertEqual({w["monitor_name"] for w in saved["windows"]}, {"MON-B"})

        self.comp.shutdown()
        self.comp.boot((MONITORS[0],))
        restored = self.comp.run_script("restore", os.path.join(self.work, "state"))
        self.assertEqual(restored.stderr, "", restored.stdout + "\n" + self.comp.log_tail("hyprland"))

        only = self.comp.json("monitors")[0]
        for c in self.comp.clients():
            with self.subTest(window=c["class"]):
                self.assertEqual(c["monitor"], only["id"], self.comp.requests())
                self.assertGreaterEqual(c["at"][0], only["x"], self.comp.requests())
                self.assertLess(c["at"][0], only["x"] + only["width"], self.comp.requests())

    def test_every_monitor_shows_its_workspace_and_every_workspace_is_on_its_monitor(self):
        """A workspace moved onto a monitor is not the one it shows. The windows of DP-9 and
        HDMI-A-1 came back onto workspaces moved there, behind empty ones (2026-09-25).
        Workspace 4 and the named Home are out of sight behind the ones each monitor shows."""
        c = self.comp
        c.boot(DOCKED)
        shown = c.shown_workspaces()
        for monitor in DOCKED:
            c.dispatch(f"hl.dsp.focus({{ monitor = '{monitor}' }})")
            c.open_window(f"foot --app-id=shown-{monitor}")
        # The workspace is made on the monitor focused when the window maps.
        for monitor, cls, hidden in (("DP-9", "behind", "4"), ("HDMI-A-1", "named", "name:Home")):
            c.dispatch(f"hl.dsp.focus({{ monitor = '{monitor}' }})")
            c.dispatch(f"hl.dsp.exec_cmd([[foot --app-id={cls}]], {{ workspace = '{hidden} silent' }})")
            wait_for(lambda cls=cls: cls in c.window_places(), f"{cls} to map")
        c.dispatch("hl.dsp.focus({ monitor = 'eDP-1' })")
        before = (c.shown_workspaces(), c.window_places())
        self.assertEqual(
            before,
            (
                shown,
                {
                    **{f"shown-{monitor}": (shown[monitor], monitor) for monitor in DOCKED},
                    "behind": ("4", "DP-9"),
                    "named": ("Home", "HDMI-A-1"),
                },
            ),
        )
        self.snapshot("shutdown", "state")

        c.shutdown()
        c.boot(DOCKED)
        restored = c.run_script("restore", os.path.join(self.work, "state"))
        self.assertEqual(restored.stderr, "", restored.stdout + "\n" + c.log_tail("hyprland"))
        self.assertEqual((c.shown_workspaces(), c.window_places()), before, c.requests())

    def test_two_monitors_that_traded_workspaces_each_show_their_own_again(self):
        """Every login gives eDP-1 and DP-9 the same workspaces, 1 and 2 (11 under Omarchy's
        per-monitor workspaces). Saved the other way round, moving 1 onto DP-9 left eDP-1 on a
        new empty workspace, and 2 arrived behind it: the laptop screen came back with no
        windows (2026-09-26)."""
        c = self.comp
        c.boot(DOCKED)
        shown = c.shown_workspaces()
        laptop, dock, hdmi = (shown[monitor] for monitor in DOCKED)
        for monitor in DOCKED:
            c.dispatch(f"hl.dsp.focus({{ monitor = '{monitor}' }})")
            c.open_window(f"foot --app-id=shown-{monitor}")
        c.dispatch(f"hl.dsp.workspace.move({{ workspace = '{laptop}', monitor = 'DP-9' }})")
        c.dispatch(f"hl.dsp.workspace.move({{ workspace = '{dock}', monitor = 'eDP-1' }})")
        c.dispatch(f"hl.dsp.focus({{ workspace = {dock} }})")
        before = (c.shown_workspaces(), c.window_places())
        self.assertEqual(
            before,
            (
                {"eDP-1": dock, "DP-9": laptop, "HDMI-A-1": hdmi},
                {
                    "shown-eDP-1": (laptop, "DP-9"),
                    "shown-DP-9": (dock, "eDP-1"),
                    "shown-HDMI-A-1": (hdmi, "HDMI-A-1"),
                },
            ),
        )
        self.snapshot("shutdown", "state")

        c.shutdown()
        c.boot(DOCKED)
        restored = c.run_script("restore", os.path.join(self.work, "state"))
        self.assertEqual(restored.stderr, "", restored.stdout + "\n" + c.log_tail("hyprland"))
        self.assertEqual((c.shown_workspaces(), c.window_places()), before, c.requests())

    def test_a_renamed_workspace_comes_back_under_its_number(self):
        """A numbered workspace the user renamed keeps its number: the bar
        lists it by that. Restored as name:Home it would be a new named
        workspace with a negative id, which the bar hides."""
        c = self.comp
        c.boot(MONITORS)
        c.dispatch("hl.dsp.focus({ workspace = 1 })")
        c.dispatch("hl.dsp.workspace.rename({ workspace = '1', name = 'Home' })")
        c.open_window("foot --app-id=notes")
        saved = self.snapshot("shutdown", "state")
        self.assertEqual([w["workspace"] for w in saved["windows"]], [{"id": 1, "name": "Home"}])

        c.shutdown()
        c.boot(MONITORS)
        restored = c.run_script("restore", os.path.join(self.work, "state"))
        self.assertEqual(restored.stderr, "", restored.stdout + "\n" + c.log_tail("hyprland"))
        after = self.snapshot("save", "state-after")
        self.assertEqual(
            [w["workspace"] for w in after["windows"]], [{"id": 1, "name": "Home"}], c.requests()
        )
        self.assertEqual([w["id"] for w in c.json("workspaces") if w["name"] == "Home"], [1], c.requests())

    def test_a_workspace_renamed_again_comes_back_under_its_latest_name(self):
        """Home became Home1 during the session, so Home1 is what comes back."""
        c = self.comp
        c.boot(MONITORS)
        c.dispatch("hl.dsp.focus({ workspace = 1 })")
        c.dispatch("hl.dsp.workspace.rename({ workspace = '1', name = 'Home' })")
        c.open_window("foot --app-id=notes")
        c.dispatch("hl.dsp.workspace.rename({ workspace = '1', name = 'Home1' })")
        saved = self.snapshot("shutdown", "state")
        self.assertEqual([w["workspace"] for w in saved["windows"]], [{"id": 1, "name": "Home1"}])

        c.shutdown()
        c.boot(MONITORS)
        restored = c.run_script("restore", os.path.join(self.work, "state"))
        self.assertEqual(restored.stderr, "", restored.stdout + "\n" + c.log_tail("hyprland"))
        after = self.snapshot("save", "state-after")
        self.assertEqual(
            [w["workspace"] for w in after["windows"]], [{"id": 1, "name": "Home1"}], c.requests()
        )
        named = [(w["id"], w["name"]) for w in c.json("workspaces") if w["name"].startswith("Home")]
        self.assertEqual(named, [(1, "Home1")], c.requests())

    def boot_scrolling(self):
        """Logs in with every workspace tiled by Scrolling, as a user's config sets it."""
        self.comp.boot(MONITORS)
        self.comp.lua("hl.config({ general = { layout = 'scrolling' } })")

    def open_columns(self, widths):
        """Opens a foot window per name in `widths` on the focused workspace, each in a column of
        its own, and sets each column to its share of the monitor's width. Returns the addresses."""
        c = self.comp
        opened = {name: address(c.open_window(f"foot --app-id={name}")) for name in widths}
        for name, width in widths.items():
            c.dispatch(f"hl.dsp.focus({{ window = {opened[name]} }})")
            c.dispatch(f"hl.dsp.layout('colresize {width}')")
        return opened

    def boxes(self):
        """Each window's workspace, position and size, by class."""
        return {w["class"]: (w["workspace"]["name"], w["at"], w["size"]) for w in self.comp.clients()}

    def last_focused(self):
        """Each workspace's last focused window, by class: the one focus goes back to there."""
        classes = {w["address"]: w["class"] for w in self.comp.clients()}
        return {w["name"]: classes.get(w["lastwindow"]) for w in self.comp.json("workspaces") if w["windows"]}

    def reboot_scrolling_and_restore(self, settings="", warning=""):
        """Logs out and back in with Scrolling and restores the snapshot in `state`; `warning`, if
        given, starts the only line restore may write to stderr."""
        c = self.comp
        c.shutdown()
        self.boot_scrolling()
        restored = c.run_script("restore", os.path.join(self.work, "state"), settings)
        self.assertIn("is the saved", restored.stdout, restored.stderr + c.log_tail("hyprland"))
        expected = [f"omarchy-last-session: {warning}"] if warning else []
        lines = [line[: len(expected[0])] if expected else line for line in restored.stderr.splitlines()]
        self.assertEqual(lines, expected, restored.stderr + c.requests())

    def stack(self, top, bottom, rise):
        """Takes `bottom`, alone in the column after `top`'s, into `top`'s column below it, then
        raises the boundary between them by `rise` pixels."""
        c = self.comp
        c.dispatch(f"hl.dsp.focus({{ window = {top} }})")
        c.dispatch("hl.dsp.layout('consume')")
        c.dispatch(f"hl.dsp.window.resize({{ window = {bottom}, x = 0, y = -{rise}, relative = true }})")

    def test_scrolling_columns_come_back_with_their_widths_stacks_views_and_focus(self):
        """On each monitor: columns of their own widths, two rows split unevenly in one of them,
        the lower row in focus and the view scrolled off the first column. On MON-A a focus left
        the view with that row's column against the right edge and the center column cut; on
        MON-B, offset and scaled, `move` left it with the column against neither edge. Only the
        saved layout gives back every window's position and size."""
        c = self.comp
        self.boot_scrolling()
        c.dispatch("hl.dsp.focus({ monitor = 'MON-A' })")
        left = self.open_columns({"a": 0.3, "b": 0.6, "c": 0.45, "d": 0.45})
        self.stack(left["c"], left["d"], 200)
        c.dispatch(f"hl.dsp.focus({{ window = {left['a']} }})")
        c.dispatch(f"hl.dsp.focus({{ window = {left['d']} }})")
        c.dispatch("hl.dsp.focus({ monitor = 'MON-B' })")
        right = self.open_columns({"e": 0.3, "f": 0.3, "g": 0.3, "h": 0.3, "i": 0.3})
        self.stack(right["f"], right["g"], 150)
        c.dispatch(f"hl.dsp.focus({{ window = {right['e']} }})")
        c.dispatch("hl.dsp.layout('move -120')")
        c.dispatch(f"hl.dsp.focus({{ window = {right['g']} }})")
        before, focus = self.boxes(), self.last_focused()
        monitors = {m["name"]: m for m in c.json("monitors")}
        for first, top, bottom, monitor in (("a", "c", "d", "MON-A"), ("e", "f", "g", "MON-B")):
            with self.subTest(monitor=monitor):
                screen = monitors[monitor]
                (_, first_at, _), (_, top_at, top_size), (_, at, size) = (
                    before[k] for k in (first, top, bottom)
                )
                self.assertEqual((at[0], at[1] > top_at[1], top_size[1] > size[1]), (top_at[0], True, True))
                self.assertLess(first_at[0], screen["x"], "the view should be scrolled off the first column")
        # Against the right edge on MON-A, against neither on MON-B.
        right_edge = monitors["MON-A"]["width"] - before["d"][1][0] - before["d"][2][0]
        self.assertLess(right_edge, 30)
        self.assertGreater(before["g"][1][0], monitors["MON-B"]["x"] + 100)
        self.assertEqual(focus, {before["a"][0]: "d", before["e"][0]: "g"})
        self.snapshot("save", "state")

        self.reboot_scrolling_and_restore()
        after = self.boxes()
        # Within a pixel: on MON-B's fractional scale each column edge rounds either way.
        moved = {
            cls: (box, after.get(cls))
            for cls, box in before.items()
            if after.get(cls, ("",))[0] != box[0]
            or any(abs(p - q) > 1 for p, q in zip(after[cls][1] + after[cls][2], box[1] + box[2]))
        }
        self.assertEqual(
            (moved, sorted(after), self.last_focused()), ({}, sorted(before), focus), c.requests()
        )

    def test_scrolling_columns_come_back_when_a_floating_window_had_focus(self):
        """With a floating window in focus no tile says where the view was, so the columns are
        compared by their offsets from the first one."""
        c = self.comp
        self.boot_scrolling()
        c.dispatch("hl.dsp.focus({ monitor = 'MON-A' })")
        self.open_columns({"a": 0.3, "b": 0.6, "c": 0.45})
        calc = c.open_window("foot --app-id=calc")
        c.dispatch(f"hl.dsp.window.float({{ action = 'on', window = {address(calc)} }})")
        c.dispatch(f"hl.dsp.window.resize({{ x = 500, y = 300, window = {address(calc)} }})")
        c.dispatch(f"hl.dsp.window.move({{ x = 600, y = 200, window = {address(calc)} }})")
        wait_for(lambda: c.window(calc)["at"] == [600, 200], "the floating window to settle")

        def columns():
            boxes = self.boxes()
            first = boxes["a"][1][0]
            return {
                cls: (ws, [x - first, y] if cls != "calc" else [x, y], size)
                for cls, (ws, (x, y), size) in boxes.items()
            }

        before = columns()
        self.assertEqual(self.last_focused(), {before["a"][0]: "calc"})
        self.snapshot("save", "state")

        self.reboot_scrolling_and_restore()
        self.assertEqual(columns(), before, c.requests())

    def test_a_scrolling_workspace_missing_a_tile_keeps_the_usual_placement(self):
        """A layout rebuilt without one of its tiles would put the others in the wrong places,
        so the columns that come back keep the width every new column gets."""
        c = self.comp
        self.boot_scrolling()
        c.dispatch("hl.dsp.focus({ monitor = 'MON-A' })")
        self.open_columns({"a": 0.3, "b": 0.6, "gone": 0.45})
        self.snapshot("save", "state")
        path = os.path.join(self.work, "state", "session.json")
        with open(path) as f:
            snapshot = json.load(f)
        for window in snapshot["windows"]:
            if window["class"] == "gone":
                window["cmd"] = "true"
        with open(path, "w") as f:
            json.dump(snapshot, f)

        # Restore waits this long for the window that never comes; foot takes seconds in a loaded VM.
        self.reboot_scrolling_and_restore("sweep_timeout = 10\n", warning="no window turned up for gone")
        boxes = self.boxes()
        self.assertEqual(sorted(boxes), ["a", "b"])
        self.assertEqual(boxes["a"][2], boxes["b"][2], c.requests())

    # Snap needs snapd and systemd, neither of which runs in the container, so it has no live test.

    def open_flatpak(self, *args):
        """Opens the test Flatpak's window on workspace 2, and checks it really is in a sandbox."""
        c = self.comp
        c.dispatch("hl.dsp.focus({ workspace = 2 })")
        # What Flatpak, bwrap or the app say on the way goes to a log the timeout message shows.
        run_log = os.path.join(c.home, "flatpak-run.log")
        command = shlex.join(["flatpak", "run", FLATPAK_APP, *args]) + " 2>> " + shlex.quote(run_log)
        window = c.open_window(command, log=lambda: c.log_tail("flatpak-run") + c.log_tail("hyprland"))
        self.assertTrue(is_sandboxed(window["pid"]), "the Flatpak's window should be in a sandbox")
        return window

    def test_a_flatpak_window_comes_back_on_its_workspace_through_flatpak_run(self):
        """Inside the sandbox its process line names /app/bin/hello-term, a path the host does
        not have, so only the instance record Flatpak keeps outside it says how to start it again."""
        flatpak_run = install_test_flatpak()
        c = self.comp
        c.boot(MONITORS)
        window = self.open_flatpak()
        program = read_argv(window["pid"])[0]
        self.assertEqual(program, "/app/bin/hello-term", "its process line should name a program of the app")
        self.assertFalse(os.path.exists(program), "the program it names should not exist on the host")
        saved = self.snapshot("shutdown", "state")
        self.assertEqual([(w["class"], w["cmd"]) for w in saved["windows"]], [(FLATPAK_APP, flatpak_run)])

        self.reboot_and_restore()
        after = self.snapshot("save", "state-after")
        self.assertEqual(shape(after), shape(saved), c.requests())
        (back,) = [w for w in c.clients() if w["class"] == FLATPAK_APP]
        self.assertTrue(is_sandboxed(back["pid"]), "it should come back inside its sandbox")

    def test_a_flatpak_whose_process_line_names_a_host_program_is_saved_as_flatpak_run(self):
        """A sandboxed app sets its own argv, so a line that reads as a host command is no command
        the user ran. Replaying it would run that host program outside the sandbox."""
        flatpak_run = install_test_flatpak()
        c = self.comp
        c.boot(MONITORS)
        window = self.open_flatpak("--as-host-command")
        argv = read_argv(window["pid"])
        self.assertEqual(argv[0], "/usr/bin/foot", "its process line should name a host program")
        self.assertTrue(os.access(argv[0], os.X_OK), "the program it names should exist on the host")

        saved = self.snapshot("shutdown", "state")
        self.assertEqual([(w["class"], w["cmd"]) for w in saved["windows"]], [(FLATPAK_APP, flatpak_run)])

        self.reboot_and_restore()
        back = [w for w in c.clients() if w["class"] == FLATPAK_APP]
        self.assertEqual([is_sandboxed(w["pid"]) for w in back], [True], c.requests())
        self.assertEqual(find_host_processes(argv), [], "nothing from its process line runs on the host")

    def test_a_window_from_a_sandbox_that_is_not_a_flatpak_is_not_saved(self):
        """Its command line names files as the sandbox sees them, and nothing outside it records
        how the sandbox was made, so there is no command that would bring it back."""
        c = self.comp
        c.boot(MONITORS)
        c.dispatch("hl.dsp.focus({ workspace = 1 })")
        c.open_window("foot --app-id=notes")
        boxes = {
            "bwrapped": "bwrap --bind / / --dev-bind /dev /dev foot --app-id=bwrapped sleep 86400",
            "unshared": "unshare --user --map-current-user --mount foot --app-id=unshared sleep 86400",
        }
        for cls, cmd in boxes.items():
            window = c.open_window(cmd)
            self.assertTrue(is_sandboxed(window["pid"]), f"{cls} should be in a mount namespace of its own")

        saved = self.snapshot("shutdown", "state")
        self.assertEqual(sorted(w["class"] for w in saved["windows"]), ["notes"], saved["windows"])

    @unittest.skipUnless(os.access(PRIVILEGED_SETPRIV, os.X_OK), "needs the VM's capable setpriv")
    def test_a_window_started_with_fewer_groups_or_capabilities_is_not_saved(self):
        """Hyprland would start it again with all of its own, which can read what those left out could not."""
        c = self.comp
        c.boot(MONITORS)
        c.dispatch("hl.dsp.focus({ workspace = 1 })")
        c.open_window("foot --app-id=notes")
        restricted = {
            "nogroups": ("--clear-groups", "Groups", ""),
            "nobounding": ("--bounding-set=-all", "CapBnd", "0000000000000000"),
        }
        for cls, (flag, field, value) in restricted.items():
            window = c.open_window(f"{PRIVILEGED_SETPRIV} {flag} foot --app-id={cls} sleep 86400")
            self.assertEqual(read_status_field(window["pid"], field), value)
            self.assertFalse(is_sandboxed(window["pid"]), f"{cls} should share the compositor's namespaces")

        saved = self.snapshot("shutdown", "state")
        self.assertEqual(sorted(w["class"] for w in saved["windows"]), ["notes"], saved["windows"])

    def test_an_appimage_comes_back_through_its_image_with_its_arguments(self):
        """An AppImage runs from a mount that is gone after a logout. The image it was mounted from
        is in its APPIMAGE variable, and the arguments after the program are the user's own."""
        c = self.comp
        c.boot(MONITORS)
        c.dispatch("hl.dsp.focus({ workspace = 2 })")
        args = ["--app-id=hello-appimage", "--title=notes.txt - Hello", "sleep", "86400"]
        window = c.open_window(shlex.join(["hello.AppImage", *args]))
        self.assertTrue(read_argv(window["pid"])[0].startswith("/tmp/.mount_"), read_argv(window["pid"]))

        saved = self.snapshot("shutdown", "state")
        self.assertEqual([w["cmd"] for w in saved["windows"]], [shlex.join([APPIMAGE, *args])])

        self.reboot_and_restore()
        after = self.snapshot("save", "state-after")
        self.assertEqual(shape(after), shape(saved), c.requests())
        self.assertEqual([w["title"] for w in after["windows"]], ["notes.txt - Hello"])


if __name__ == "__main__":
    unittest.main()
