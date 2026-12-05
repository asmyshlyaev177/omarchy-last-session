import os
import tempfile
import unittest
from unittest import mock

from omarchy_last_session import hypr, proc
from tests.helpers import pretend_host_process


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


class IsHostProcess(FakeProc):
    """Only a process of this user in the compositor's mount and user namespaces, with no
    seccomp filter or no_new_privs and the compositor's LSM labels, may have its command line
    replayed at login: the compositor is what starts the replay. Each of those confines a
    process that shares the host's uid and namespaces, and its command line is its own to rewrite."""

    OWN, THEIRS = 7, 42

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(hypr, "read_compositor_pid", return_value=self.OWN)
        patcher.start()
        self.addCleanup(patcher.stop)

    def make(self, pid, uids=None, nnp=0, seccomp=0, labels=None, own_namespaces=HOST_NAMESPACES_ALL):
        uids = [os.getuid()] * 4 if uids is None else uids
        status = f"Name:\tapp\nUid:\t{chr(9).join(map(str, uids))}\nNoNewPrivs:\t{nnp}\nSeccomp:\t{seccomp}\n"
        self.write(pid, "status", status)
        for name, label in (labels or {}).items():
            os.makedirs(os.path.dirname(os.path.join(self.root.name, str(pid), name)), exist_ok=True)
            self.write(pid, name, label)
        os.makedirs(os.path.join(self.root.name, str(pid), "ns"), exist_ok=True)
        for kind in proc.HOST_NAMESPACES:
            if pid == self.OWN or kind not in own_namespaces:
                self.write(pid, f"ns/{kind}", "")
            else:
                # The same inode as the compositor's: the same namespace.
                os.link(
                    os.path.join(self.root.name, str(self.OWN), "ns", kind),
                    os.path.join(self.root.name, str(pid), "ns", kind),
                )

    def check(self, own=None, theirs=None):
        self.make(self.OWN, **(own or {}))
        if theirs is not False:
            self.make(self.THEIRS, **(theirs or {}))
        return proc.is_host_process(self.THEIRS)

    def test_a_process_of_this_user_in_this_users_namespaces_is_a_host_process(self):
        self.assertTrue(self.check())

    def test_another_real_uid_is_not(self):
        uid = os.getuid()
        self.assertFalse(self.check(theirs={"uids": [uid + 1, uid, uid, uid]}))

    def test_another_effective_uid_is_not(self):
        uid = os.getuid()
        self.assertFalse(self.check(theirs={"uids": [uid, uid + 1, uid, uid]}))

    def test_fewer_than_two_uids_is_not(self):
        self.assertFalse(self.check(theirs={"uids": [os.getuid()]}))

    def test_another_mount_namespace_is_not(self):
        self.assertFalse(self.check(theirs={"own_namespaces": ("user",)}))

    def test_another_user_namespace_is_not(self):
        self.assertFalse(self.check(theirs={"own_namespaces": ("mnt",)}))

    def test_a_process_that_is_gone_is_not(self):
        self.assertFalse(self.check(theirs=False))

    def test_a_seccomp_filter_is_not(self):
        self.assertFalse(self.check(theirs={"seccomp": 2, "nnp": 1}))

    def test_no_new_privs_is_not(self):
        """Landlock, like an unprivileged seccomp filter, can only be applied after it."""
        self.assertFalse(self.check(theirs={"nnp": 1}))

    def test_a_seccomp_filter_is_not_even_when_the_compositor_runs_under_one(self):
        """/proc shows only the mode, so two different filters look the same."""
        confined = {"seccomp": 2, "nnp": 1}
        self.assertFalse(self.check(confined, confined))

    def test_no_new_privs_is_not_even_when_the_compositor_runs_under_it(self):
        """Landlock rules do not show in /proc at all."""
        self.assertFalse(self.check({"nnp": 1}, {"nnp": 1}))

    def test_a_status_that_does_not_say_whether_a_filter_runs_is_not(self):
        self.make(self.OWN)
        self.make(self.THEIRS)
        self.write(self.THEIRS, "status", f"Uid:\t{chr(9).join([str(os.getuid())] * 4)}\n")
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

    def test_uids_are_read_from_status(self):
        self.write(42, "status", "Name:\tbash\nUid:\t1000\t1001\t1002\t1003\nGid:\t1000\t1000\t1000\t1000\n")
        self.assertEqual(proc.read_uids(42), [1000, 1001, 1002, 1003])

    def test_a_status_without_a_uid_line_has_none(self):
        self.write(42, "status", "Name:\tbash\nGid:\t1000\t1000\t1000\t1000\n")
        self.assertIsNone(proc.read_uids(42))

    def test_a_uid_line_that_is_not_numbers_has_none(self):
        self.write(42, "status", "Uid:\t1000\tx\t1000\t1000\n")
        self.assertIsNone(proc.read_uids(42))

    def test_this_processs_real_and_effective_uid(self):
        with mock.patch.object(proc, "PROC_ROOT", "/proc"):
            self.assertEqual(proc.read_uids(os.getpid())[:2], [os.getuid(), os.geteuid()])


class RealProc(unittest.TestCase):
    def test_a_process_like_the_compositor_is_a_host_process(self):
        with mock.patch.object(hypr, "read_compositor_pid", return_value=os.getppid()):
            self.assertTrue(proc.is_host_process(os.getpid()))

    def test_a_process_that_is_gone_is_not(self):
        self.assertFalse(proc.is_host_process(2**22 + 1))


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
