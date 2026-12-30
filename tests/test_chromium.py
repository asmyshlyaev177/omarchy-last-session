"""Chromium restores its last session only when it starts, and only after a clean exit. Its
crash mark is cleared before a relaunch, since the session file itself survived the kill, and
a browser already running with no window is asked to quit first."""

import io
import json
import os
import signal
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from omarchy_last_session import chromium, config, hypr, proc, session
from tests.helpers import client, mode_of, pretend_runnable, start_process


class ProfileCase(unittest.TestCase):
    """Brave's default user data directory, under a temporary config home."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        patcher = mock.patch.object(config, "CONFIG_HOME", self.dir.name)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.user_data = os.path.join(self.dir.name, "BraveSoftware", "Brave-Browser")

    def write_prefs(self, profile, prefs, user_data=None):
        path = os.path.join(user_data or self.user_data, profile, "Preferences")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(prefs, f)
        os.chmod(path, 0o600)
        return path

    def read_prefs(self, path):
        with open(path) as f:
            return json.load(f)

    def mark_quietly(self):
        """The count of profiles marked, and what was warned on the way."""
        with mock.patch.object(sys, "stderr", io.StringIO()) as err:
            return chromium.mark_clean_exit("brave-browser", "brave"), err.getvalue()


class NameProfile(ProfileCase):
    """With two profiles, Chrome opened its profile picker in place of the session (2026-12-22)."""

    def write_state(self, **profile):
        for name in ("Default", "Profile 2"):
            os.makedirs(os.path.join(self.user_data, name), exist_ok=True)
        with open(os.path.join(self.user_data, "Local State"), "w") as f:
            json.dump({"profile": profile}, f)

    def name(self, cls="brave-browser", cmd="brave --restore-last-session"):
        return chromium.name_profile(cls, cmd, os.getpid())

    def test_a_browser_reopens_the_profile_it_had_open(self):
        self.write_state(last_active_profiles=["Profile 2"], last_used="Default")
        self.assertEqual(self.name(), "brave --restore-last-session '--profile-directory=Profile 2'")

    def test_of_several_open_profiles_the_one_used_last_reopens(self):
        self.write_state(last_active_profiles=["Default", "Profile 2"], last_used="Profile 2")
        self.assertIn("Profile 2", self.name())

    def test_a_profile_named_by_an_earlier_launch_is_replaced(self):
        self.write_state(last_active_profiles=["Default"], last_used="Default")
        self.assertEqual(
            self.name(cmd="brave '--profile-directory=Profile 2'"), "brave --profile-directory=Default"
        )

    def test_hyphens_in_the_profile_and_url_stay_in_their_own_arguments(self):
        os.makedirs(os.path.join(self.user_data, "my-profile"))
        for original in ("Default", "my-profile"):
            with (
                pretend_runnable(),
                mock.patch.object(proc, "is_host_process", return_value=True),
                mock.patch.object(
                    proc,
                    "read_cmdline",
                    return_value=[
                        "chrome",
                        "--profile-directory=" + original,
                        "--app=https://example.org/a-b",
                    ],
                ),
            ):
                cmd = session.build_saved_command(client("chrome-example.org__a-b-my-profile"), None)
                self.assertEqual(cmd, "chrome --app=https://example.org/a-b --profile-directory=my-profile")
        installed = "chrome-" + "a" * 32 + "-my-profile"
        self.assertEqual(self.name(installed, "chrome"), "chrome --profile-directory=my-profile")

    def test_a_web_app_class_cannot_supply_a_path(self):
        for name in (".", "..", "../other", "/other", "nested/name"):
            cmd = "chrome --profile-directory=Default"
            self.assertEqual(self.name("chrome-example.org__-" + name, cmd), cmd)

    def test_a_web_app_reopens_in_the_profile_its_class_names(self):
        cmd = "chrome --app=https://app.hey.com/"
        self.assertEqual(
            self.name("chrome-app.hey.com__-Profile_2", cmd), f"{cmd} '--profile-directory=Profile 2'"
        )

    def test_a_web_app_profile_with_a_name_of_its_own_is_the_one_directory_that_fits(self):
        """Its class has "_" for a space and for itself. A wrong guess made Chrome create a profile."""
        cmd = "chrome --app=https://app.hey.com/"
        cls = "chrome-app.hey.com__-Work_Profile"
        self.assertEqual(self.name(cls, cmd), cmd)
        os.makedirs(os.path.join(self.user_data, "Work_Profile"))
        self.assertEqual(self.name(cls, cmd), f"{cmd} --profile-directory=Work_Profile")
        os.makedirs(os.path.join(self.user_data, "Work Profile"))
        self.assertEqual(self.name(cls, cmd), cmd)

    def test_a_web_app_profile_named_like_a_numbered_one_is_looked_up_too(self):
        cmd = "chrome --app=https://app.hey.com/"
        cls = "chrome-app.hey.com__-Profile_2"
        os.makedirs(os.path.join(self.user_data, "Profile_2"))
        self.assertEqual(self.name(cls, cmd), f"{cmd} --profile-directory=Profile_2")
        os.makedirs(os.path.join(self.user_data, "Profile 2"))
        self.assertEqual(self.name(cls, cmd), cmd)

    def test_a_web_app_profile_is_looked_for_in_the_browser_that_has_its_window(self):
        cmd = "chrome --app=https://app.hey.com/"
        cls = "chrome-app.hey.com__-Profile_2"
        os.makedirs(os.path.join(self.user_data, "Profile 2"))
        other = os.path.join(self.dir.name, "google-chrome")
        os.makedirs(os.path.join(other, "Profile_2"))
        self.assertEqual(self.name(cls, cmd), cmd)
        lock = os.path.join(self.user_data, chromium.SINGLETON_LOCK)
        os.symlink(f"{socket.gethostname()}-{os.getpid()}", lock)
        self.assertEqual(self.name(cls, cmd), f"{cmd} '--profile-directory=Profile 2'")

    def test_a_web_app_profile_is_looked_for_in_the_directory_of_its_launch(self):
        os.makedirs(os.path.join(self.user_data, "Work_Profile"))
        other = os.path.join(self.dir.name, "other")
        os.makedirs(os.path.join(other, "Work Profile"))
        cmd = f"chrome --user-data-dir={other}"
        self.assertEqual(
            self.name("chrome-app.hey.com__-Work_Profile", cmd), f"{cmd} '--profile-directory=Work Profile'"
        )

    def test_a_state_nested_too_deep_leaves_the_command(self):
        self.write_state()
        with open(os.path.join(self.user_data, "Local State"), "w") as f:
            f.write("[" * 200_000)
        self.assertEqual(self.name(), "brave --restore-last-session")

    def test_a_state_that_names_no_profile_leaves_the_command(self):
        cmd = "brave --restore-last-session"
        self.assertEqual(self.name(), cmd)
        states = [{"last_used": name} for name in ("Gone", "../Default", "..", ".", "")]
        for state in ({}, {"last_active_profiles": 3}, *states):
            with self.subTest(state):
                self.write_state(**state)
                self.assertEqual(self.name(), cmd)

    def test_another_app_keeps_its_command(self):
        self.write_state(last_used="Default")
        self.assertEqual(self.name("com.t3tools.T3Code", "t3code"), "t3code")


class MarkCleanExit(ProfileCase):
    def test_a_crashed_profile_is_marked_normal_and_nothing_else_changes(self):
        prefs = {"profile": {"exit_type": "Crashed", "name": "Me"}, "other": [1, "é"]}
        path = self.write_prefs("Default", prefs)
        self.assertEqual(chromium.mark_clean_exit("brave-browser", "/opt/brave-bin/brave"), 1)
        prefs["profile"]["exit_type"] = "Normal"
        self.assertEqual(self.read_prefs(path), prefs)
        self.assertEqual(mode_of(path), 0o600)

    def test_every_profile_is_marked(self):
        self.write_prefs("Default", {"profile": {"exit_type": "Crashed"}})
        self.write_prefs("Profile 1", {"profile": {"exit_type": "Crashed"}})
        self.assertEqual(chromium.mark_clean_exit("brave-browser", "brave"), 2)

    def test_a_clean_profile_is_left_untouched(self):
        path = self.write_prefs("Default", {"profile": {"exit_type": "Normal"}})
        before = os.stat(path).st_mtime_ns
        self.assertEqual(chromium.mark_clean_exit("brave-browser", "brave"), 0)
        self.assertEqual(os.stat(path).st_mtime_ns, before)

    def test_the_user_data_dir_flag_is_honoured(self):
        elsewhere = os.path.join(self.dir.name, "work profile")
        path = self.write_prefs("Default", {"profile": {"exit_type": "Crashed"}}, user_data=elsewhere)
        cmd = f"brave --user-data-dir='{elsewhere}' --restore-last-session"
        self.assertEqual(chromium.mark_clean_exit("brave-browser", cmd), 1)
        self.assertEqual(self.read_prefs(path)["profile"]["exit_type"], "Normal")

    def test_a_browser_never_run_is_a_no_op(self):
        self.assertEqual(chromium.mark_clean_exit("chromium", "chromium"), 0)

    def test_preferences_nested_too_deep_are_left_and_reported(self):
        path = self.write_prefs("Default", {})
        with open(path, "w") as f:
            f.write("[" * 200_000)
        marked, warned = self.mark_quietly()
        self.assertFalse(marked)
        self.assertIn("nested too deep", warned)

    def test_preferences_too_deep_to_write_are_left_and_reported(self):
        """Python 3.14 reads some that it cannot write."""
        path = self.write_prefs("Default", {"profile": {"exit_type": "Crashed"}})
        with mock.patch.object(chromium.json, "dumps", side_effect=RecursionError("too deep")):
            marked, warned = self.mark_quietly()
        self.assertFalse(marked)
        self.assertIn("too deep", warned)
        self.assertEqual(self.read_prefs(path)["profile"]["exit_type"], "Crashed")

    def test_a_missing_profile_section_is_created(self):
        path = self.write_prefs("Default", {"other": 1})
        self.assertEqual(chromium.mark_clean_exit("brave-browser", "brave"), 1)
        self.assertEqual(self.read_prefs(path), {"other": 1, "profile": {"exit_type": "Normal"}})

    def test_unreadable_preferences_are_reported_and_left_alone(self):
        path = self.write_prefs("Default", {})
        with open(path, "w") as f:
            f.write("{not json")
        count, err = self.mark_quietly()
        self.assertEqual(count, 0)
        self.assertIn("could not mark", err)
        with open(path) as f:
            self.assertEqual(f.read(), "{not json")

    def test_rewritten_preferences_are_readable_only_by_the_user(self):
        path = self.write_prefs("Default", {"profile": {"exit_type": "Crashed"}})
        os.chmod(path, 0o644)
        self.assertEqual(chromium.mark_clean_exit("brave-browser", "brave"), 1)
        self.assertEqual(mode_of(path), 0o600)

    def test_a_failed_write_leaves_preferences_as_they_were_and_no_temp_file(self):
        path = self.write_prefs("Default", {"profile": {"exit_type": "Crashed"}})
        with mock.patch.object(os, "replace", side_effect=OSError("disk full")):
            count, err = self.mark_quietly()
        self.assertEqual(count, 0)
        self.assertIn("disk full", err)
        self.assertEqual(os.listdir(os.path.dirname(path)), ["Preferences"])
        self.assertEqual(self.read_prefs(path)["profile"]["exit_type"], "Crashed")


class TamperedProfile(ProfileCase):
    """A profile directory can be writable by something the user trusts less than
    this plugin, such as a sandboxed app or another user sharing a
    --user-data-dir, so nothing planted in it may redirect a read or a write."""

    def setUp(self):
        super().setUp()
        self.bashrc = os.path.join(self.dir.name, "bashrc")
        with open(self.bashrc, "w") as f:
            f.write("export EDITOR=nvim\n")
        os.chmod(self.bashrc, 0o600)

    def plant_symlink_at_the_old_temp_name(self, path):
        """The writer used to derive its temp name from the pid, so anyone could
        plant a link there ahead of a restore."""
        os.symlink(self.bashrc, f"{path}.{os.getpid()}.tmp")

    def empty_profile(self):
        """Where Default's Preferences goes, with nothing there yet."""
        os.makedirs(os.path.join(self.user_data, "Default"))
        return os.path.join(self.user_data, "Default", "Preferences")

    def test_a_symlink_planted_at_the_temp_name_is_not_written_through(self):
        path = self.write_prefs("Default", {"profile": {"exit_type": "Crashed"}})
        self.plant_symlink_at_the_old_temp_name(path)
        self.assertEqual(chromium.mark_clean_exit("brave-browser", "brave"), 1)
        with open(self.bashrc) as f:
            self.assertEqual(f.read(), "export EDITOR=nvim\n")
        self.assertFalse(os.path.islink(path))
        self.assertEqual(self.read_prefs(path)["profile"]["exit_type"], "Normal")

    def test_a_symlink_planted_at_the_temp_name_is_not_chmodded_through(self):
        path = self.write_prefs("Default", {"profile": {"exit_type": "Crashed"}})
        # A mode other than the 0600 the rewrite sets, so a chmod through the link would show.
        os.chmod(self.bashrc, 0o644)
        self.plant_symlink_at_the_old_temp_name(path)
        self.assertEqual(chromium.mark_clean_exit("brave-browser", "brave"), 1)
        self.assertEqual(mode_of(self.bashrc), 0o644)

    def test_a_symlink_in_place_of_preferences_is_neither_read_nor_written_through(self):
        elsewhere = os.path.join(self.dir.name, "other.json")
        with open(elsewhere, "w") as f:
            json.dump({"profile": {"exit_type": "Crashed"}}, f)
        path = self.empty_profile()
        os.symlink(elsewhere, path)
        count, err = self.mark_quietly()
        self.assertEqual(count, 0)
        self.assertIn("could not mark", err)
        self.assertTrue(os.path.islink(path), "the link was replaced by a copy of what it points at")
        self.assertEqual(self.read_prefs(elsewhere)["profile"]["exit_type"], "Crashed")

    def test_a_fifo_in_place_of_preferences_is_refused_without_blocking(self):
        os.mkfifo(self.empty_profile())
        marked = []
        # Opening a FIFO waits for a writer, so a regression fails on the join's
        # timeout instead of hanging the suite.
        worker = threading.Thread(
            target=lambda: marked.append(chromium.mark_clean_exit("brave-browser", "brave")), daemon=True
        )
        with mock.patch.object(sys, "stderr", io.StringIO()) as err:
            worker.start()
            worker.join(timeout=5)
        self.assertEqual(marked, [0], "opening the FIFO blocked")
        self.assertIn("is not a regular file", err.getvalue())


class RunningBrowserCase(ProfileCase):
    """Real processes stand in for the browser, named as Brave names itself, and the profile's
    lock names whichever the test says."""

    BRAVE = "/opt/brave-bin/brave --ozone-platform=wayland --no-startup-window --keep-alive-for-test"
    CMD = "/opt/brave-bin/brave --ozone-platform=wayland --restore-last-session"

    def setUp(self):
        super().setUp()
        os.makedirs(self.user_data)
        self.clients = []
        patcher = mock.patch.object(hypr, "query", side_effect=lambda what: self.clients)
        patcher.start()
        self.addCleanup(patcher.stop)

    def start(self, cmdline, ignore_term=False):
        return start_process(self, cmdline, ignore_term)

    def lock(self, target, user_data=None):
        os.symlink(target, os.path.join(user_data or self.user_data, chromium.SINGLETON_LOCK))

    def lock_for(self, process, user_data=None):
        self.lock(f"{socket.gethostname()}-{process.pid}", user_data)

    def quit(self, cmd=CMD):
        """What was logged and warned while the browser of `cmd` was quit."""
        with (
            pretend_runnable(),
            mock.patch.object(sys, "stdout", io.StringIO()) as out,
            mock.patch.object(sys, "stderr", io.StringIO()) as err,
        ):
            chromium.quit_hidden_browser("brave-browser", cmd)
        return out.getvalue(), err.getvalue()

    def assert_running(self, process):
        time.sleep(0.1)
        self.assertIsNone(process.poll())


class QuitHiddenBrowser(RunningBrowserCase):
    """Omarchy 4.6 keeps the default browser running with no window from login on, and a running
    Chromium takes a launch as a new window and ignores --restore-last-session: Brave came back as
    one New Tab window, or none (2026-12-06). That browser is asked to quit before the launch, and
    nothing else the profile's lock may name is touched."""

    def test_a_browser_running_with_no_window_is_asked_to_quit(self):
        browser = self.start(self.BRAVE)
        self.lock_for(browser)
        _, err = self.quit()
        self.assertEqual(browser.wait(5), -signal.SIGTERM)
        self.assertEqual(err, "")

    def test_a_browser_with_a_window_of_its_own_or_of_a_web_app_keeps_running(self):
        for cls in ("brave-browser", "brave-hnpfjngllnobngcgfapefoaidbinmjnm-Default"):
            with self.subTest(cls=cls):
                browser = self.start(self.BRAVE)
                self.lock_for(browser)
                self.clients = [client(cls, pid=browser.pid)]
                self.quit()
                self.assert_running(browser)
                os.unlink(os.path.join(self.user_data, chromium.SINGLETON_LOCK))

    def test_the_user_data_dir_flag_names_the_profile_whose_browser_quits(self):
        elsewhere = os.path.join(self.dir.name, "work profile")
        os.makedirs(elsewhere)
        browser = self.start(f"/opt/brave-bin/brave --user-data-dir='{elsewhere}' --no-startup-window")
        self.lock_for(browser, elsewhere)
        self.quit(f"/opt/brave-bin/brave --user-data-dir='{elsewhere}' --restore-last-session")
        self.assertEqual(browser.wait(5), -signal.SIGTERM)

    def test_a_browser_of_another_profile_keeps_running(self):
        """The lock outlives a browser that crashed, and its pid can come back as another one."""
        browser = self.start(f"/opt/brave-bin/brave --user-data-dir={self.dir.name}/other")
        self.lock_for(browser)
        self.quit()
        self.assert_running(browser)

    def test_a_lock_naming_another_program_quits_nothing(self):
        other = self.start("/usr/bin/foot --server")
        self.lock_for(other)
        self.quit()
        self.assert_running(other)

    def test_a_lock_from_another_host_or_unreadable_quits_nothing(self):
        browser = self.start(self.BRAVE)
        host = socket.gethostname()
        for target in (f"elsewhere-{browser.pid}", f"{host}-{browser.pid}x", f"{host}-²", host):
            with self.subTest(target=target):
                self.lock(target)
                self.assertEqual(self.quit(), ("", ""))
                self.assert_running(browser)
                os.unlink(os.path.join(self.user_data, chromium.SINGLETON_LOCK))

    def test_a_profile_without_a_lock_or_never_run_is_a_no_op(self):
        self.assertEqual(self.quit(), ("", ""))
        self.assertEqual(self.quit("chromium --restore-last-session"), ("", ""))

    def test_a_browser_that_will_not_quit_is_reported(self):
        browser = self.start(self.BRAVE, ignore_term=True)
        self.lock_for(browser)
        with mock.patch.object(config, "GRACEFUL_QUIT_TIMEOUT", 0.3):
            _, err = self.quit()
        self.assert_running(browser)
        self.assertIn("brave-browser", err)


class PrepareRestore(RunningBrowserCase):
    """A running browser rewrites its Preferences from what it read at its start, so a mark written
    while it runs is lost, and the write can undo a change the browser had just made."""

    def prepare(self):
        """The profile's Preferences, as they are once the browser of CMD was prepared."""
        path = self.write_prefs("Default", {"profile": {"exit_type": "Crashed"}, "theme": "dark"})
        with (
            pretend_runnable(),
            mock.patch.object(sys, "stdout", io.StringIO()),
            mock.patch.object(sys, "stderr", io.StringIO()),
            mock.patch.object(config, "GRACEFUL_QUIT_TIMEOUT", 0.3),
        ):
            chromium.prepare_restore("brave-browser", self.CMD)
        return self.read_prefs(path)

    def test_a_profile_no_browser_holds_is_marked(self):
        self.assertEqual(self.prepare(), {"profile": {"exit_type": "Normal"}, "theme": "dark"})

    def test_a_profile_is_marked_once_its_hidden_browser_has_quit(self):
        browser = self.start(self.BRAVE)
        self.lock_for(browser)
        self.assertEqual(self.prepare()["profile"], {"exit_type": "Normal"})
        self.assertEqual(browser.wait(5), -signal.SIGTERM)

    def test_a_profile_whose_browser_will_not_quit_is_not_written(self):
        browser = self.start(self.BRAVE, ignore_term=True)
        self.lock_for(browser)
        self.assertEqual(self.prepare()["profile"], {"exit_type": "Crashed"})
        self.assert_running(browser)

    def test_a_profile_whose_browser_has_a_window_is_not_written(self):
        browser = self.start(self.BRAVE)
        self.lock_for(browser)
        self.clients = [client("brave-hnpfjngllnobngcgfapefoaidbinmjnm-Default", pid=browser.pid)]
        self.assertEqual(self.prepare()["profile"], {"exit_type": "Crashed"})
        self.assert_running(browser)
