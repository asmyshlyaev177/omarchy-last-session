import contextlib
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from omarchy_last_session import hypr, proc
from tests.helpers import pretend_host_process, start_process

PIDFD_CALLS = ((os, "pidfd_open"), (signal, "pidfd_send_signal"))
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Runs as root of a user and pid namespace of its own, where the next pid can be chosen: the
# target is pinned, then exits, and a new process takes its pid before the target is found again.
PID_TAKEOVER = r"""
import subprocess, sys, time
sys.path.insert(0, sys.argv[1])
from omarchy_last_session import proc

print("ready", flush=True)
target = subprocess.Popen(["sleep", "60"])
taker = []

def find_targets():
    calls.append(None)
    if len(calls) == 2:
        target.kill()
        target.wait()
        try:
            with open("/proc/sys/kernel/ns_last_pid", "w") as f:
                f.write(str(target.pid - 1))
        except OSError:
            sys.exit(77)
        taker.append(subprocess.Popen(["sleep", "60"]))
        if taker[0].pid != target.pid:
            sys.exit(77)
    return {target.pid}

calls = []
survivors = proc.terminate(find_targets, 1)
time.sleep(0.2)
print("survivors", survivors, "taker exit", taker[0].poll(), flush=True)
sys.exit(0 if survivors == set() and taker[0].poll() is None else 1)
"""


class FakeProc(unittest.TestCase):
    """A /proc of the test's own, so a reader parses a real file."""

    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        patcher = mock.patch.object(proc, "PROC_ROOT", self.root.name)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, pid, name, text):
        os.makedirs(os.path.join(self.root.name, str(pid)), exist_ok=True)
        with open(os.path.join(self.root.name, str(pid), name), "w") as f:
            f.write(text)


class FindDescendant(unittest.TestCase):
    def search(self, tree, comms, max_depth=5, names=("nvim",)):
        with (
            mock.patch.object(proc, "list_children", side_effect=lambda pid: tree.get(pid, [])),
            mock.patch.object(proc, "read_comm", side_effect=comms.get),
        ):
            return proc.find_descendant(1, set(names), max_depth=max_depth)

    def test_finds_a_grandchild(self):
        pretend_host_process(self)
        self.assertEqual(self.search({1: [2], 2: [3], 3: []}, {3: "nvim"}), 3)

    def test_finds_the_process_it_starts_from(self):
        """A terminal window's own program, when no shell started it."""
        pretend_host_process(self)
        self.assertEqual(self.search({}, {1: "nvim"}), 1)

    def test_stops_at_max_depth(self):
        pretend_host_process(self)
        self.assertIsNone(self.search({1: [2], 2: [3], 3: [4], 4: []}, {4: "nvim"}, max_depth=2))

    def test_returns_none_when_absent(self):
        pretend_host_process(self)
        self.assertIsNone(self.search({}, {}))

    def test_a_sandboxed_process_named_like_a_shell_is_skipped_for_the_host_one(self):
        """It names itself, and the restored terminal would open in its directory."""
        tree = {1: [2, 3], 2: [], 3: []}
        with mock.patch.object(proc, "is_host_process", side_effect=lambda pid: pid != 2):
            self.assertEqual(self.search(tree, {2: "bash", 3: "bash"}, names=("bash",)), 3)

    def test_nothing_under_a_sandboxed_process_is_searched(self):
        """What a sandboxed process starts is in its sandbox too, whatever it reports."""
        tree = {1: [2], 2: [3], 3: []}
        with mock.patch.object(proc, "is_host_process", side_effect=lambda pid: pid != 2):
            self.assertIsNone(self.search(tree, {3: "nvim"}))


HOST_NAMESPACES_ALL = proc.HOST_NAMESPACES


class ReadEnviron(FakeProc):
    def test_each_variable_is_the_one_the_program_finds(self):
        """getenv returns the first of two, and a directory's name can be in any encoding."""
        self.write(5, "environ", "")
        with open(os.path.join(self.root.name, "5", "environ"), "wb") as f:
            f.write(b"A=1\0A=2\0PATH=/caf\xe9:/bin\0nothing\0")
        self.assertEqual(proc.read_environ(5), {"A": "1", "PATH": os.fsdecode(b"/caf\xe9:/bin")})


class ListTerminalSessions(FakeProc):
    def write_stat(self, pid, session, tty, started, comm="zsh"):
        fields = ["S", "1", str(pid), str(session), str(tty), *["0"] * 14, str(started), "0"]
        self.write(pid, "stat", f"{pid} ({comm}) {' '.join(fields)}\n")

    def list_under(self, children):
        with mock.patch.object(proc, "list_children", return_value=children):
            return proc.list_terminal_sessions(1)

    def test_the_oldest_comes_first_whatever_its_pid(self):
        """Pids start over, and /proc lists children by the thread that started them."""
        self.write_stat(40, 40, 34816, 900)
        self.write_stat(7, 7, 34817, 1000, comm="a) S 9 (b")
        self.assertEqual(self.list_under([7, 40]), [40, 7])

    def test_what_is_on_no_terminal_of_its_own_is_left_out(self):
        self.write_stat(5, 5, 0, 10)
        self.write_stat(6, 1, 34816, 20)
        self.write_stat(8, 8, 34817, 30)
        self.assertEqual(self.list_under([5, 6, 8, 404]), [8])


class IsHostProcess(FakeProc):
    """Only a process of this user in the compositor's mount and user namespaces, with no
    seccomp filter or no_new_privs and the compositor's LSM labels, may have its command line
    replayed at login: the compositor is what starts the replay. Each of those confines a
    process that shares the host's uid and namespaces, and its command line is its own to rewrite."""

    OWN, THEIRS = 7, 42
    UID = "1000\t1000\t1000\t1000"
    # As this desktop's Hyprland shows them (2026-12-05): a wake-alarm bit inherited from login.
    STATUS = {
        "Name": "app",
        "Uid": UID,
        "Gid": UID,
        "Groups": "966 998 1000 ",
        "CapInh": "0000000800000000",
        "CapPrm": "0000000000000000",
        "CapEff": "0000000000000000",
        "CapBnd": "000001ffffffffff",
        "CapAmb": "0000000000000000",
        "NoNewPrivs": "0",
        "Seccomp": "0",
    }

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(hypr, "read_compositor_pid", return_value=self.OWN)
        patcher.start()
        self.addCleanup(patcher.stop)

    def make(self, pid, labels=None, own_namespaces=HOST_NAMESPACES_ALL, **fields):
        self.write_status(pid, {**self.STATUS, **fields})
        for name, label in (labels or {}).items():
            os.makedirs(os.path.dirname(os.path.join(self.root.name, str(pid), name)), exist_ok=True)
            self.write(pid, name, label)
        os.makedirs(os.path.join(self.root.name, str(pid), "ns"), exist_ok=True)
        for kind in proc.HOST_NAMESPACES:
            if pid == self.OWN or kind not in own_namespaces:
                self.write(pid, f"ns/{kind}", "")
            else:
                # The same inode as the compositor's: the same namespace.
                link = os.path.join(self.root.name, str(pid), "ns", kind)
                if os.path.exists(link):
                    os.unlink(link)
                os.link(os.path.join(self.root.name, str(self.OWN), "ns", kind), link)

    def write_status(self, pid, status):
        self.write(pid, "status", "".join(f"{name}:\t{value}\n" for name, value in status.items()))

    def check(self, own=None, theirs=None):
        self.make(self.OWN, **(own or {}))
        if theirs is not False:
            self.make(self.THEIRS, **(theirs or {}))
        return proc.is_host_process(self.THEIRS)

    def test_a_process_of_this_user_in_this_users_namespaces_is_a_host_process(self):
        self.assertTrue(self.check())

    def test_another_real_uid_is_not(self):
        self.assertFalse(self.check(theirs={"Uid": "1001\t1000\t1000\t1000"}))

    def test_another_effective_uid_is_not(self):
        self.assertFalse(self.check(theirs={"Uid": "1000\t1001\t1000\t1000"}))

    def test_another_saved_or_filesystem_uid_is_not(self):
        self.assertFalse(self.check(theirs={"Uid": "1000\t1000\t1001\t1001"}))

    def test_another_real_or_effective_gid_is_not(self):
        for gid in ("1001\t1000\t1000\t1000", "1000\t1001\t1000\t1000"):
            with self.subTest(gid):
                self.assertFalse(self.check(theirs={"Gid": gid}))

    def test_fewer_supplementary_groups_are_not(self):
        """Started with them dropped, it could not read what only those groups may read."""
        self.assertFalse(self.check(theirs={"Groups": "1000 "}))

    def test_no_supplementary_groups_is_not(self):
        self.assertFalse(self.check(theirs={"Groups": ""}))

    def test_a_smaller_capability_bounding_set_is_not(self):
        """Started under it, no setuid program it runs gains what the set leaves out."""
        self.assertFalse(self.check(theirs={"CapBnd": "0000000000000000"}))

    def test_another_inheritable_or_ambient_capability_set_is_not(self):
        for field in ("CapInh", "CapAmb"):
            with self.subTest(field):
                self.assertFalse(self.check(theirs={field: "0000000000000001"}))

    def write_status_without(self, *fields):
        self.make(self.OWN)
        self.make(self.THEIRS)
        self.write_status(
            self.THEIRS, {name: value for name, value in self.STATUS.items() if name not in fields}
        )

    def test_a_status_without_credentials_is_not(self):
        for field in ("Uid", "Gid", "Groups", "CapInh", "CapBnd", "CapAmb"):
            with self.subTest(field):
                self.write_status_without(field)
                self.assertFalse(proc.is_host_process(self.THEIRS))

    def test_permitted_capabilities_its_program_file_grants_still_make_a_host_process(self):
        """exec grants them again from the file, as it does gamescope's cap_sys_nice."""
        nice = "0000000000800000"
        self.assertTrue(self.check(theirs={"CapPrm": nice, "CapEff": nice}))

    def test_the_compositors_credentials_are_a_host_process(self):
        """The replay runs with the compositor's, whatever the saver runs with."""
        other = {"Uid": "1234\t1234\t1234\t1234", "Gid": "1234\t1234\t1234\t1234", "Groups": "1234 "}
        self.assertTrue(self.check(other, other))

    def test_another_mount_namespace_is_not(self):
        self.assertFalse(self.check(theirs={"own_namespaces": ("net", "user")}))

    def test_another_user_namespace_is_not(self):
        self.assertFalse(self.check(theirs={"own_namespaces": ("mnt", "net")}))

    def test_another_network_namespace_is_not(self):
        """What was kept to a VPN, or off the network, would have the whole of it."""
        self.assertFalse(self.check(theirs={"own_namespaces": ("mnt", "user")}))

    def test_a_process_that_is_gone_is_not(self):
        self.assertFalse(self.check(theirs=False))

    def test_a_seccomp_filter_is_not(self):
        self.assertFalse(self.check(theirs={"Seccomp": 2, "NoNewPrivs": 1}))

    def test_no_new_privs_is_not(self):
        """Landlock, like an unprivileged seccomp filter, can only be applied after it."""
        self.assertFalse(self.check(theirs={"NoNewPrivs": 1}))

    def test_a_seccomp_filter_is_not_even_when_the_compositor_runs_under_one(self):
        """/proc shows only the mode, so two different filters look the same."""
        confined = {"Seccomp": 2, "NoNewPrivs": 1}
        self.assertFalse(self.check(confined, confined))

    def test_no_new_privs_is_not_even_when_the_compositor_runs_under_it(self):
        """Landlock rules do not show in /proc at all."""
        self.assertFalse(self.check({"NoNewPrivs": 1}, {"NoNewPrivs": 1}))

    def test_a_compositor_that_is_gone_is_an_error(self):
        self.make(self.OWN)
        proc.require_compositor()
        # Dead and not reaped: its status can still be read.
        os.remove(os.path.join(self.root.name, str(self.OWN), "ns", "mnt"))
        with self.assertRaises(OSError):
            proc.require_compositor()
        with mock.patch.object(proc.hypr, "read_compositor_pid", return_value=None):
            self.assertRaises(OSError, proc.require_compositor)

    def test_a_name_that_is_not_utf8_is_read(self):
        """The kernel cuts one at 15 bytes, even inside a character, and one such stopped every save."""
        self.make(self.OWN)
        self.make(self.THEIRS)
        directory = os.path.join(self.root.name, str(self.THEIRS))
        for name in ("comm", "status"):
            path = os.path.join(directory, name)
            old = b""
            if os.path.exists(path):
                with open(path, "rb") as f:
                    old = f.read()
            with open(path, "wb") as f:
                f.write((b"Name:\t" if name == "status" else b"") + b"caf\xc3\n" + old)
        self.assertEqual(proc.read_comm(self.THEIRS), "caf\ufffd")
        self.assertTrue(proc.is_host_process(self.THEIRS))

    def restarted(self, asar="app.asar", **theirs):
        shutil.rmtree(os.path.join(self.root.name, str(self.THEIRS)), ignore_errors=True)
        self.make(self.OWN)
        self.make(self.THEIRS, **{"NoNewPrivs": 1, **theirs})
        program = os.path.join(self.root.name, "lib", "t3code")
        os.makedirs(os.path.join(program, "resources"), exist_ok=True)
        if asar:
            self.write("lib/t3code/resources", asar, "")
        os.symlink(os.path.join(program, "t3code"), os.path.join(self.root.name, str(self.THEIRS), "exe"))
        return proc.is_restarted_electron(self.THEIRS)

    def test_an_electron_app_with_only_no_new_privs_restarted_itself(self):
        self.assertTrue(self.restarted())
        self.assertFalse(proc.is_host_process(self.THEIRS))

    def test_a_program_that_an_update_replaced_keeps_its_name(self):
        self.assertTrue(self.restarted())
        link = os.path.join(self.root.name, str(self.THEIRS), "exe")
        program = os.readlink(link)
        os.remove(link)
        os.symlink(program + " (deleted)", link)
        self.assertEqual(proc.read_program(self.THEIRS), program)

    def test_an_app_on_a_shared_electron_is_not_told_from_another(self):
        self.assertFalse(self.restarted(asar="default_app.asar"))

    def test_another_program_with_no_new_privs_did_not(self):
        self.assertFalse(self.restarted(asar=None))

    def test_an_electron_app_confined_in_any_other_way_did_not(self):
        for name, theirs in {
            "seccomp": {"Seccomp": 2},
            "groups": {"Groups": "1000 "},
            "mount namespace": {"own_namespaces": ("net", "user")},
            "label": {"labels": {"attr/current": "notes (enforce)"}},
        }.items():
            with self.subTest(name):
                self.assertFalse(self.restarted(**theirs))

    def test_an_app_whose_program_or_compositor_is_gone_did_not(self):
        self.assertTrue(self.restarted())
        os.remove(os.path.join(self.root.name, str(self.THEIRS), "exe"))
        self.assertFalse(proc.is_restarted_electron(self.THEIRS))
        self.assertTrue(self.restarted())
        os.remove(os.path.join(self.root.name, str(self.OWN), "status"))
        self.assertFalse(proc.is_restarted_electron(self.THEIRS))

    def test_an_electron_app_without_the_flag_did_not(self):
        self.assertFalse(self.restarted(NoNewPrivs=0))

    def test_a_status_that_does_not_say_whether_a_filter_runs_is_not(self):
        self.write_status_without("NoNewPrivs", "Seccomp")
        self.assertFalse(proc.is_host_process(self.THEIRS))

    def test_another_lsm_label_is_not(self):
        own = {"labels": {"attr/current": "unconfined\n"}}
        theirs = {"labels": {"attr/current": "snap.notes.notes (enforce)\n"}}
        self.assertFalse(self.check(own, theirs))

    def test_a_label_of_a_stacked_lsm_counts_too(self):
        own = {"labels": {"attr/current": "unconfined", "attr/apparmor/current": "unconfined"}}
        theirs = {"labels": {"attr/current": "unconfined", "attr/apparmor/current": "firefox (enforce)"}}
        self.assertFalse(self.check(own, theirs))

    def test_the_compositors_label_is_a_host_process(self):
        label = {"labels": {"attr/current": "user_u:user_r:user_t:s0\x00"}}
        self.assertTrue(self.check(label, label))

    def test_a_label_restore_cannot_read_is_not(self):
        self.assertFalse(self.check({"labels": {"attr/current": "unconfined"}}, {}))

    def test_a_process_with_restores_label_but_not_the_compositors_is_not(self):
        """Hyprland starts the replay, so restore's own confinement would not apply to it."""
        compositor, confined = (
            {"labels": {"attr/current": "unconfined"}},
            {"labels": {"attr/current": "qs (enforce)"}},
        )
        self.make(self.OWN, **compositor)
        self.make(os.getpid(), **confined)
        self.assertFalse(self.check(compositor, confined))

    def test_a_process_in_restores_namespaces_but_not_the_compositors_is_not(self):
        self.make(self.OWN)
        self.make(os.getpid(), own_namespaces=())
        self.make(self.THEIRS, own_namespaces=())
        for kind in proc.HOST_NAMESPACES:
            os.unlink(os.path.join(self.root.name, str(self.THEIRS), "ns", kind))
            os.link(
                os.path.join(self.root.name, str(os.getpid()), "ns", kind),
                os.path.join(self.root.name, str(self.THEIRS), "ns", kind),
            )
        self.assertFalse(proc.is_host_process(self.THEIRS))

    def test_nothing_is_a_host_process_when_the_compositor_is_unknown(self):
        self.make(self.OWN)
        self.make(self.THEIRS)
        with mock.patch.object(hypr, "read_compositor_pid", return_value=None):
            self.assertFalse(proc.is_host_process(self.THEIRS))


class RealProc(unittest.TestCase):
    def test_a_process_like_the_compositor_is_a_host_process(self):
        with mock.patch.object(hypr, "read_compositor_pid", return_value=os.getppid()):
            self.assertTrue(proc.is_host_process(os.getpid()))

    def test_a_process_that_is_gone_is_not(self):
        self.assertFalse(proc.is_host_process(2**22 + 1))


@contextlib.contextmanager
def without_pidfd_calls():
    hidden = {(module, name): getattr(module, name, None) for module, name in PIDFD_CALLS}
    for module, name in PIDFD_CALLS:
        if hasattr(module, name):
            delattr(module, name)
    try:
        yield
    finally:
        for (module, name), call in hidden.items():
            if call is not None:
                setattr(module, name, call)


class Terminate(unittest.TestCase):
    """A pid names whichever process has it now: the one found may have exited and its pid gone to
    another by the time it is signalled. Only a process pinned, then found again, is signalled."""

    def terminate(self, *answers, timeout=5):
        """The pids terminate reports alive, when the targets are found as each of `answers` in turn."""
        found = iter(answers)
        return proc.terminate(lambda: next(found), timeout)

    def test_a_target_is_signalled_and_waited_for(self):
        app = start_process(self)
        self.assertEqual(self.terminate({app.pid}, {app.pid}), set())
        self.assertEqual(app.poll(), -signal.SIGTERM, "terminate returned before the process exited")

    def test_a_target_that_outlives_the_timeout_is_reported(self):
        app = start_process(self, ignore_term=True)
        self.assertEqual(self.terminate({app.pid}, {app.pid}, timeout=0.3), {app.pid})
        self.assertIsNone(app.poll())

    def test_a_process_found_only_before_or_only_after_the_pinning_is_left_alone(self):
        for before, after in ((True, False), (False, True)):
            with self.subTest(found_before=before, found_after=after):
                app = start_process(self)
                pids = {app.pid}
                self.assertEqual(self.terminate(pids if before else set(), pids if after else set()), set())
                time.sleep(0.1)
                self.assertIsNone(app.poll())

    def test_a_pid_with_no_process_is_skipped(self):
        self.assertEqual(self.terminate({2**22 + 1}, {2**22 + 1}), set())

    def test_a_python_built_without_the_pidfd_calls_still_pins_and_signals(self):
        """uv's Python 3.9 was built against headers older than Linux 5.3 and lacks both."""
        with without_pidfd_calls():
            app = start_process(self)
            self.assertEqual(self.terminate({app.pid}, {app.pid}), set())
            self.assertEqual(app.poll(), -signal.SIGTERM)
            self.assertEqual(self.terminate({2**22 + 1}, {2**22 + 1}), set())

    def test_a_pid_taken_over_once_its_process_was_pinned_is_never_signalled(self):
        namespace = ["unshare", "--user", "--map-root-user", "--pid", "--fork", "--mount", "--mount-proc"]
        try:
            done = subprocess.run(
                [*namespace, sys.executable, "-I", "-c", PID_TAKEOVER, REPO],
                capture_output=True,
                text=True,
                timeout=30,
            )
        except FileNotFoundError:
            self.skipTest("unshare is not installed")
        if not done.stdout.startswith("ready") or done.returncode == 77:
            # GitHub's Ubuntu runners give an unprivileged user namespace no capabilities.
            self.skipTest(f"no pid namespace whose next pid the test can choose: {done.stderr.strip()}")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


class ReadNamespaceInode(unittest.TestCase):
    def test_the_inode_is_the_one_the_kernel_names_the_namespace_by(self):
        name = os.readlink(f"/proc/{os.getpid()}/ns/mnt")
        self.assertEqual(f"mnt:[{proc.read_namespace_inode(os.getpid(), 'mnt')}]", name)

    def test_a_process_that_is_gone_has_none(self):
        self.assertIsNone(proc.read_namespace_inode(2**22 + 1, "mnt"))


class ReadCgroup(FakeProc):
    V2 = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/app-kitty-1.scope\n"

    def test_the_v2_line_is_read_wherever_it_sits(self):
        """A hybrid setup lists the v1 hierarchies before it."""
        self.write(42, "cgroup", "12:pids:/user.slice\n1:name=systemd:/user.slice\n" + self.V2)
        self.assertEqual(proc.read_cgroup(42), self.V2[len("0::") :].strip())

    def test_a_v1_only_process_has_no_v2_path(self):
        self.write(42, "cgroup", "12:pids:/user.slice\n1:name=systemd:/user.slice\n")
        self.assertIsNone(proc.read_cgroup(42))

    def test_a_process_that_is_gone_has_no_cgroup(self):
        self.assertIsNone(proc.read_cgroup(42))

    def test_this_process_has_a_cgroup_v2_path(self):
        with mock.patch.object(proc, "PROC_ROOT", "/proc"):
            self.assertIsNotNone(proc.read_cgroup(os.getpid()))
