"""Command recovery. Every case here is a window that failed to come back on a
real machine."""

import os
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from omarchy_last_session import agents, config, proc, relaunch
from tests.helpers import (
    BRAVE_BLOB,
    client,
    pretend_host_process,
    pretend_runnable,
    write_executable,
    write_flatpak_instance,
)


class UnflattenArgv(unittest.TestCase):
    def test_splits_chromium_blob(self):
        with pretend_runnable():
            argv = relaunch.unflatten_argv([BRAVE_BLOB])
        self.assertEqual(argv[0], "/opt/brave-bin/brave")
        self.assertIn("--ozone-platform=wayland", argv)

    def test_a_directory_with_a_space_stays_in_one_piece(self):
        """Brave writes this one string once it has restarted itself, with the quotes lost: its profile
        was read as `Profile`, and `2` as a page."""
        with tempfile.TemporaryDirectory() as home, mock.patch.object(config, "CONFIG_HOME", home):
            default = os.path.join(home, config.CHROMIUM_BROWSERS["brave-browser"])
            other = os.path.join(home, "my browser")
            for path in (default, other):
                os.makedirs(os.path.join(path, "Profile 2"))
            os.makedirs(os.path.join(default, "Work"))
            for flags in (
                ["--profile-directory=Profile 2", "--restart"],
                ["--profile-directory=Profile 2", "https://example.org/"],
                ["--profile-directory=Work", "2", "https://example.org/"],
                ["--profile-directory=Profile 2", f"--user-data-dir={other}"],
                [f"--user-data-dir={other}", "--profile-directory=Profile 2", "--x=a", "b"],
            ):
                with self.subTest(flags), pretend_runnable():
                    argv = ["/opt/brave-bin/brave", *flags]
                    self.assertEqual(relaunch.unflatten_argv([" ".join(argv)]), argv)

    def test_leaves_normal_argv_alone(self):
        argv = ["/usr/bin/nautilus", "--new-window"]
        self.assertEqual(relaunch.unflatten_argv(argv), argv)

    def test_leaves_unrunnable_path_with_spaces_alone(self):
        """A real path containing spaces must not be split into pieces."""
        argv = ["/home/alex/My Apps/thing"]
        self.assertEqual(relaunch.unflatten_argv(argv), argv)

    def test_handles_empty(self):
        self.assertEqual(relaunch.unflatten_argv([]), [])


class TerminalArgv(unittest.TestCase):
    def test_joins_flag_ending_in_equals(self):
        """ghostty parses only --key=value; a separated argument is ignored."""
        self.assertEqual(
            relaunch.build_terminal_argv("ghostty", "--working-directory=", "/tmp"),
            ["ghostty", "--working-directory=/tmp"],
        )

    def test_keeps_separated_flag_separate(self):
        self.assertEqual(relaunch.build_terminal_argv("kitty", "-d", "/tmp"), ["kitty", "-d", "/tmp"])


class IsReplayable(unittest.TestCase):
    def setUp(self):
        """The mount path must be a real executable, or the test would pass
        merely because the file is missing rather than because of the rule."""
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        prefix = os.path.join(self.dir.name, ".mount_")
        patcher = mock.patch.object(config, "APPIMAGE_MOUNT_PREFIX", prefix)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.mounted = os.path.join(prefix + "JoplinbhOjmd", "joplin")
        self.elsewhere = os.path.join(self.dir.name, "joplin")
        write_executable(self.mounted)
        write_executable(self.elsewhere)

    def test_rejects_appimage_mount_path(self):
        self.assertTrue(os.access(self.mounted, os.X_OK))
        self.assertFalse(relaunch.is_replayable(self.mounted))

    def test_accepts_the_same_binary_outside_the_mount(self):
        self.assertTrue(relaunch.is_replayable(self.elsewhere))

    def test_rejects_dbus_service_activation(self):
        self.assertFalse(relaunch.is_replayable("/usr/bin/gnome-mines --gapplication-service"))

    def test_rejects_missing_binary(self):
        self.assertFalse(relaunch.is_replayable("/nonexistent/binary --flag"))

    def test_accepts_real_binary(self):
        self.assertTrue(relaunch.is_replayable("/bin/sh -c true"))

    def test_rejects_unparseable(self):
        self.assertFalse(relaunch.is_replayable('unbalanced "quote'))


class DesktopDirCase(unittest.TestCase):
    """A temporary applications directory in place of the real ones."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        patcher = mock.patch.object(config, "DESKTOP_DIRS", (self.dir.name,))
        patcher.start()
        self.addCleanup(patcher.stop)
        pretend_host_process(self)

    def write_desktop(self, name, body):
        with open(os.path.join(self.dir.name, name), "w") as f:
            f.write(body)


class DesktopLookup(DesktopDirCase):
    def test_matches_startupwmclass_through_appimage_prefix(self):
        self.write_desktop(
            "Joplin.desktop",
            "[Desktop Entry]\nExec=/home/alex/Applications/Joplin.AppImage %u\nStartupWMClass=Joplin\n",
        )
        self.assertEqual(
            relaunch.find_desktop_command("appimagekit-joplin"), "/home/alex/Applications/Joplin.AppImage"
        )

    def test_matches_on_filename(self):
        self.write_desktop("org.gnome.Mines.desktop", "[Desktop Entry]\nExec=gnome-mines\n")
        self.assertEqual(relaunch.find_desktop_command("org.gnome.Mines"), "gnome-mines")

    def test_ignores_keys_outside_desktop_entry_section(self):
        self.write_desktop(
            "thing.desktop", "[Desktop Entry]\nExec=real-binary\n[Desktop Action new]\nExec=wrong-binary\n"
        )
        self.assertEqual(relaunch.find_desktop_command("thing"), "real-binary")

    def test_returns_none_when_nothing_matches(self):
        self.write_desktop("other.desktop", "[Desktop Entry]\nExec=other\n")
        self.assertIsNone(relaunch.find_desktop_command("nosuchclass"))

    def test_falls_back_to_the_program_exec_runs(self):
        self.write_desktop("gimp.desktop", "[Desktop Entry]\nExec=gimp-2.10 %U\n")
        self.assertEqual(relaunch.find_desktop_command("gimp-2.10"), "gimp-2.10")

    def test_an_entry_named_after_the_class_beats_a_shortcut_that_runs_it(self):
        """Steam writes a shortcut per game into the user's applications
        directory, which is searched first, and every one of them runs steam
        with the game's URL. Restoring through it would start the game."""
        self.write_desktop(
            "Warhammer 40,000 Boltgun.desktop", "[Desktop Entry]\nExec=steam steam://rungameid/2005010\n"
        )
        self.write_desktop("steam.desktop", "[Desktop Entry]\nExec=/usr/bin/steam %U\n")
        self.assertEqual(relaunch.find_desktop_command("steam"), "/usr/bin/steam")

    def test_an_entry_replaces_a_later_one_of_its_name(self):
        """As in the menu: the user's may confine the app, and the app must not reach the package's."""
        packaged = tempfile.TemporaryDirectory()
        self.addCleanup(packaged.cleanup)
        self.write_desktop("notes.desktop", "[Desktop Entry]\nExec=confined-notes\n")
        Path(packaged.name, "notes.desktop").write_text(
            "[Desktop Entry]\nExec=/opt/notes/notes\nStartupWMClass=other-notes\n"
        )
        with mock.patch.object(config, "DESKTOP_DIRS", (self.dir.name, packaged.name)):
            self.assertEqual(relaunch.find_desktop_command("notes"), "confined-notes")
            self.assertIsNone(relaunch.find_desktop_command("other-notes"))

    def test_an_entry_the_menu_shows_beats_a_hidden_one(self):
        """T3 Code writes a hidden entry for its links, without the Wayland flag its package adds."""
        self.write_desktop(
            "com.t3tools.T3Code.desktop", "[Desktop Entry]\nExec=/usr/lib/t3code/t3code %U\nNoDisplay=true\n"
        )
        self.assertEqual(relaunch.find_desktop_command("com.t3tools.T3Code"), "/usr/lib/t3code/t3code")
        self.write_desktop(
            "t3code.desktop", "[Desktop Entry]\nExec=t3code %U\nStartupWMClass=com.t3tools.T3Code\n"
        )
        self.assertEqual(relaunch.find_desktop_command("com.t3tools.T3Code"), "t3code")


class RelaunchCommand(DesktopDirCase):
    """The end-to-end save path, with /proc and the desktop dirs faked."""

    def test_game_vibes_is_saved_by_launcher_without_the_browser_url(self):
        cls = "chrome-127.0.0.1__game-vibes-Default"
        with mock.patch.object(relaunch.shutil, "which", return_value="/bin/omarchy-games-vibes-launch"):
            self.assertEqual(relaunch.build_relaunch_command(client(cls)), "/bin/omarchy-games-vibes-launch")

    def test_a_web_app_of_a_browser_started_with_a_malformed_url_is_saved(self):
        argv = ["/opt/chrome", "--app=http://[bad/"]
        with pretend_runnable(), mock.patch.object(proc, "read_cmdline", return_value=argv):
            cmd = relaunch.build_relaunch_command(client("chrome-example.com__-Default"))
        self.assertIn("--app=https://example.com/", cmd)

    def test_the_window_that_installs_a_missing_agent_is_not_saved(self):
        """It would install the agent and give it its prompt at every login."""
        script = "omarchy-show-logo; omarchy-install-ai-cli crush && omarchy-agent --prompt "
        # The second prompt is quoted the way bash's printf %q does it, which shlex cannot read.
        for shells, prompt in ((config.SHELLS, "job"), (frozenset({"fish"}), r"$'it\'s\na job'")):
            argv = ["/usr/bin/foot", "--app-id=org.omarchy.terminal", "-e", "bash", "-c", script + prompt]
            with (
                self.subTest(shells),
                pretend_runnable(),
                mock.patch.object(config, "SHELLS", shells),
                mock.patch.object(proc, "read_cmdline", return_value=argv),
            ):
                self.assertIsNone(relaunch.build_relaunch_command(client("org.omarchy.terminal")))

    def test_an_agent_asked_about_the_installer_does_not_install_one(self):
        for program in (
            ["codex", "Explain omarchy-install-ai-cli"],
            ["bash", "-c", "codex 'Explain omarchy-install-ai-cli'"],
            ["bash", "-c", "codex --prompt omarchy-install-ai-cli"],
            ["bash", "-c", "codex --prompt 'a; omarchy-install-ai-cli crush'"],
        ):
            with self.subTest(program):
                self.assertFalse(agents.is_installer(["foot", "--app-id=org.omarchy.agent", "-e", *program]))

    def test_a_class_in_launchers_is_saved_by_its_launcher(self):
        with (
            mock.patch.dict(config.LAUNCHERS, {"my-app": "my-app-launch"}),
            mock.patch.object(relaunch.shutil, "which", return_value="/bin/my-app-launch"),
        ):
            self.assertEqual(relaunch.build_relaunch_command(client("my-app")), "/bin/my-app-launch")

    def test_a_launcher_that_is_not_installed_leaves_the_windows_own_command(self):
        with (
            mock.patch.dict(config.LAUNCHERS, {"my-app": "my-app-launch"}),
            mock.patch.object(relaunch.shutil, "which", return_value=None),
            mock.patch.object(proc, "read_cmdline", return_value=["/bin/my-app", "--open", "notes"]),
            pretend_runnable(),
        ):
            cmd = relaunch.build_relaunch_command(client("my-app"))
        self.assertEqual(cmd, "/bin/my-app --open notes")

    def test_steam_relaunches_its_client_not_the_game_it_was_started_for(self):
        """The window belongs to steamwebhelper, whose relative path cannot be
        replayed, so the command comes from a .desktop entry."""
        self.write_desktop(
            "Warhammer 40,000 Boltgun.desktop", "[Desktop Entry]\nExec=steam steam://rungameid/2005010\n"
        )
        self.write_desktop("steam.desktop", "[Desktop Entry]\nExec=/usr/bin/steam %U\n")
        with mock.patch.object(proc, "read_cmdline", return_value=["./steamwebhelper", "-nocrashdialog"]):
            self.assertEqual(relaunch.build_relaunch_command(client("steam")), "/usr/bin/steam")

    def test_libreoffice_drops_the_splash_descriptor_it_was_handed(self):
        """--splash-pipe names a descriptor of the run being saved."""
        argv = ["/usr/lib/libreoffice/program/soffice.bin", "--writer", "/srv/notes.odt", "--splash-pipe=5"]
        with mock.patch.object(proc, "read_cmdline", return_value=argv), pretend_runnable():
            cmd = relaunch.build_relaunch_command(client("libreoffice-writer"))
        self.assertEqual(cmd, "/usr/lib/libreoffice/program/soffice.bin --writer /srv/notes.odt")

    def test_kitty_with_a_session_replays_the_whole_instance(self):
        """Its tabs and splits are in the file, so the relaunch points at it
        instead of opening one bare window in a directory."""
        cmd = relaunch.build_relaunch_command(client("kitty"), "/state/kitty-7.session")
        self.assertEqual(cmd, "kitty --session /state/kitty-7.session")

    def test_a_session_path_with_a_space_is_quoted(self):
        cmd = relaunch.build_relaunch_command(client("kitty"), "/my state/kitty-7.session")
        self.assertEqual(cmd, "kitty --session '/my state/kitty-7.session'")

    def test_kitty_without_a_session_reopens_in_its_directory(self):
        """Remote control is off, so there is nothing to replay and the
        terminal comes back the way every other terminal does."""
        with (
            mock.patch.object(proc, "find_descendant", return_value=None),
            mock.patch.object(proc, "read_cwd", return_value="/srv"),
        ):
            self.assertEqual(relaunch.build_relaunch_command(client("kitty")), "kitty -d /srv")

    def test_brave_is_unflattened_and_gets_restore_flag(self):
        with pretend_runnable(), mock.patch.object(proc, "read_cmdline", return_value=[BRAVE_BLOB]):
            cmd = relaunch.build_relaunch_command(client("brave-browser"))
        self.assertTrue(cmd.startswith("/opt/brave-bin/brave "))
        self.assertIn("--ozone-platform=wayland", cmd)
        self.assertTrue(cmd.endswith("--restore-last-session"))

    def test_appimage_falls_back_to_desktop_entry(self):
        """The running binary exists, so only the mount prefix can reject it."""
        prefix = os.path.join(self.dir.name, ".mount_")
        running = os.path.join(prefix + "JoplinXXXXXX", "joplin")
        write_executable(running)
        self.write_desktop(
            "Joplin.desktop",
            "[Desktop Entry]\nExec=/home/alex/Applications/Joplin.AppImage %u\nStartupWMClass=Joplin\n",
        )
        with (
            mock.patch.object(config, "APPIMAGE_MOUNT_PREFIX", prefix),
            mock.patch.object(proc, "read_cmdline", return_value=[running]),
        ):
            cmd = relaunch.build_relaunch_command(client("appimagekit-joplin"))
        self.assertEqual(cmd, "/home/alex/Applications/Joplin.AppImage")

    def test_dbus_activation_falls_back_to_desktop_entry(self):
        self.write_desktop("org.gnome.Mines.desktop", "[Desktop Entry]\nExec=gnome-mines\n")
        with mock.patch.object(
            proc, "read_cmdline", return_value=["/usr/bin/gnome-mines", "--gapplication-service"]
        ):
            cmd = relaunch.build_relaunch_command(client("org.gnome.Mines"))
        self.assertEqual(cmd, "gnome-mines")

    def test_unrecoverable_window_is_dropped(self):
        with mock.patch.object(proc, "read_cmdline", return_value=None):
            self.assertIsNone(relaunch.build_relaunch_command(client("mystery")))

    def test_terminal_reopens_in_shell_cwd(self):
        with (
            mock.patch.object(proc, "find_descendant", side_effect=[None, 99]),
            mock.patch.object(proc, "read_cwd", return_value="/home/alex/src"),
        ):
            cmd = relaunch.build_relaunch_command(client("com.mitchellh.ghostty"))
        self.assertEqual(cmd, "ghostty --working-directory=/home/alex/src")

    def test_terminal_relaunches_its_tui(self):
        with (
            mock.patch.object(proc, "find_descendant", return_value=77),
            mock.patch.object(proc, "read_cmdline", return_value=["nvim"]),
            mock.patch.object(proc, "read_cwd", return_value="/etc"),
        ):
            cmd = relaunch.build_relaunch_command(client("com.mitchellh.ghostty"))
        self.assertEqual(cmd, "ghostty --working-directory=/etc -e nvim")

    def test_a_configured_tui_cannot_replay_an_agent_job(self):
        with (
            mock.patch.object(config, "TUI_PROGRAMS", {"copilot"}),
            mock.patch.object(proc, "find_descendant", return_value=77),
            mock.patch.object(proc, "read_cmdline", return_value=["copilot", "-p", "job"]),
            mock.patch.object(proc, "read_cwd", return_value="/tmp"),
            mock.patch.object(relaunch.agents, "find_in_terminal", return_value=None),
        ):
            self.assertEqual(relaunch.build_terminal_command(42, "foot"), "foot -D /tmp")

    def test_a_tui_that_exited_mid_save_falls_back_to_the_shell(self):
        """The process tree is read in several steps. A TUI that exits between
        them leaves no cmdline and no comm to read, and used to crash the save."""
        with (
            mock.patch.object(proc, "find_descendant", return_value=77),
            mock.patch.object(proc, "read_cmdline", return_value=None),
            mock.patch.object(proc, "read_comm", return_value=None),
            mock.patch.object(proc, "read_cwd", return_value="/home/alex/src"),
        ):
            cmd = relaunch.build_relaunch_command(client("com.mitchellh.ghostty"))
        self.assertEqual(cmd, "ghostty --working-directory=/home/alex/src")


class SandboxedWindows(DesktopDirCase):
    """A sandboxed process writes its own command line and picks its own class,
    so neither is replayed on the host: it comes back through its sandbox, from
    the record the host keeps of it, or not at all (review of 20c7c60)."""

    def setUp(self):
        super().setUp()
        self.runtime = tempfile.TemporaryDirectory()
        self.addCleanup(self.runtime.cleanup)
        for patcher in (
            mock.patch.object(proc, "is_host_process", return_value=False),
            mock.patch.object(proc, "read_namespace_inode", return_value=4026533500),
            mock.patch.object(proc, "read_cgroup", return_value="/user.slice/app.slice/app-x-1.scope"),
            mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": self.runtime.name}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def relaunch(self, cls, cmdline, session_file=None):
        with pretend_runnable(), mock.patch.object(proc, "read_cmdline", return_value=cmdline):
            return relaunch.build_relaunch_command(client(cls, pid=2960649), session_file)

    def test_a_flatpak_window_comes_back_through_flatpak(self):
        write_flatpak_instance(self.runtime.name)
        self.assertEqual(
            self.relaunch("org.gnome.TextEditor", ["gnome-text-editor"]),
            "flatpak run --branch=stable --arch=x86_64 org.gnome.TextEditor",
        )

    def test_a_flatpak_window_naming_a_host_binary_still_gets_only_the_flatpak_command(self):
        write_flatpak_instance(self.runtime.name)
        self.assertEqual(
            self.relaunch("org.gnome.TextEditor", ["/usr/bin/bash", "-c", "x"]),
            "flatpak run --branch=stable --arch=x86_64 org.gnome.TextEditor",
        )

    def test_a_snap_window_comes_back_through_snap_run(self):
        scope = "app.slice/snap.gedit.gedit-6c8b1fc2-8212-45af-8b8b-2f39f30e2ee5.scope"
        with mock.patch.object(proc, "read_cgroup", return_value=scope):
            self.assertEqual(
                self.relaunch("org.gnome.gedit", ["/snap/gedit/697/usr/bin/gedit", "x"]), "snap run gedit"
            )

    def test_a_sandboxed_window_with_a_terminal_class_gets_no_terminal_command(self):
        """The terminal path would read the command lines of its descendants."""
        with mock.patch.object(proc, "find_descendant") as descendants:
            self.assertIsNone(self.relaunch("kitty", ["/usr/bin/kitty"]))
        descendants.assert_not_called()

    def test_a_sandboxed_window_ignores_a_session_file(self):
        self.assertIsNone(self.relaunch("kitty", ["/usr/bin/kitty"], "/state/kitty-7.session"))

    def test_a_sandboxed_window_without_a_flatpak_or_snap_record_is_dropped(self):
        """Even when a .desktop entry matches the class it claims."""
        self.write_desktop("steam.desktop", "[Desktop Entry]\nExec=/usr/bin/steam %U\n")
        self.assertIsNone(self.relaunch("steam", ["/usr/bin/steam"]))

    def test_restarted_electron_requires_an_exact_opt_in(self):
        cls = "notes"
        program = os.path.join(self.runtime.name, "notes")
        write_executable(program)
        with (
            mock.patch.object(proc, "is_restarted_electron", return_value=True),
            mock.patch.object(proc, "read_program", return_value=program),
            mock.patch.object(relaunch, "find_desktop_command", return_value="untrusted"),
        ):
            self.assertIsNone(relaunch.restarted_electron(1, cls))
            with mock.patch.dict(config.RESTARTED_ELECTRON, {cls: program}):
                self.assertEqual(relaunch.restarted_electron(1, cls), shlex.quote(program))
                self.assertIsNone(relaunch.restarted_electron(1, "other"))
                script = program + ".sh"
                write_executable(script)
                Path(script).write_text(f"#!/bin/sh\n# {program}\n")
                config.RESTARTED_ELECTRON[cls] = script
                self.assertIsNone(relaunch.restarted_electron(1, cls))

    def test_a_flatpak_window_with_a_record_stays_in_flatpak(self):
        write_flatpak_instance(self.runtime.name)
        with mock.patch.dict(config.RESTARTED_ELECTRON, {"notes": "/bin/true"}):
            self.assertTrue(self.relaunch("notes", ["notes"]).startswith("flatpak run "))

    def test_a_flatpak_window_with_a_bad_app_id_is_dropped(self):
        info = "[Application]\nname=org.gnome.TextEditor;sh\n\n[Instance]\nbranch=stable\narch=x86_64\n"
        write_flatpak_instance(self.runtime.name, info=info)
        self.assertIsNone(self.relaunch("org.gnome.TextEditor", ["gnome-text-editor"]))


class AgentInATerminal(unittest.TestCase):
    """An agent typed at a prompt, not opened from Omarchy's menu."""

    def relaunch(self, cls, shell=("bash",)):
        with (
            mock.patch.object(proc, "iter_descendants", return_value=[77] if shell else []),
            mock.patch.object(proc, "read_comm", return_value="bash"),
            mock.patch.object(proc, "read_cmdline", return_value=list(shell)),
            mock.patch.object(
                proc, "find_descendant", side_effect=lambda pid, names: 99 if "bash" in names else None
            ),
            mock.patch.object(relaunch.agents, "find_in_terminal", return_value=77),
            mock.patch.object(relaunch.agents, "build_start", return_value=["claude", "--resume", "id"]),
            mock.patch.object(proc, "read_cwd", side_effect=lambda pid: f"/cwd/{pid}"),
            mock.patch.object(proc, "is_host_process", return_value=True),
        ):
            return relaunch.build_relaunch_command(client(cls))

    def test_it_reopens_its_session_in_its_own_directory(self):
        self.assertEqual(
            shlex.split(self.relaunch("foot")),
            ["foot", "-D", "/cwd/77", "sh", "-c", relaunch.THEN_PROMPT, "bash", "claude", "--resume", "id"],
        )
        self.assertEqual(
            shlex.split(self.relaunch("Alacritty"))[3:],
            ["-e", "sh", "-c", relaunch.THEN_PROMPT, "bash", "claude", "--resume", "id"],
        )

    def test_a_restored_one_is_saved_the_same_again(self):
        first = shlex.split(self.relaunch("foot"))
        self.assertEqual(shlex.split(self.relaunch("foot", shell=first[3:])), first)

    def test_a_command_line_that_only_starts_like_ours_names_no_shell(self):
        """Its next argument went into the saved command, and one that ended there stopped the save."""
        for rest in ((), ("x\nlaunch y",)):
            with self.subTest(rest):
                shell = ("sh", "-c", relaunch.THEN_PROMPT, *rest)
                self.assertEqual(self.relaunch("foot", shell=shell), "foot -D /cwd/77 claude --resume id")

    def test_one_no_prompt_started_closes_with_its_program(self):
        plain = "foot -D /cwd/77 claude --resume id"
        self.assertEqual(self.relaunch("foot", shell=()), plain)
        self.assertEqual(self.relaunch("foot", shell=("bash", "-c", "claude; read")), plain)


class TuiAtAPrompt(unittest.TestCase):
    def test_it_goes_back_to_the_shell_it_was_typed_in(self):
        tree, comms = {1234: [99], 99: [77]}, {77: "nvim", 99: "fish"}
        argvs = {77: ["nvim", "my notes.md"], 99: ["/usr/bin/fish"]}
        with (
            mock.patch.object(proc, "is_host_process", return_value=True),
            mock.patch.object(proc, "list_children", side_effect=lambda pid: tree.get(pid, [])),
            mock.patch.object(proc, "read_comm", side_effect=comms.get),
            mock.patch.object(proc, "read_cmdline", side_effect=argvs.get),
            mock.patch.object(proc, "read_cwd", side_effect=lambda pid: f"/cwd/{pid}"),
        ):
            cmd = relaunch.build_relaunch_command(client("foot", pid=1234))
        self.assertEqual(
            shlex.split(cmd),
            ["foot", "-D", "/cwd/77", "sh", "-c", relaunch.THEN_PROMPT, "fish", "nvim", "my notes.md"],
        )

    def test_a_file_name_is_never_read_as_a_command(self):
        """Quoted into a script, this one closed fish's quotes and ran the rest."""
        name = "x\\'; touch pwned #"
        with tempfile.TemporaryDirectory() as directory:
            script = ["sh", "-c", relaunch.THEN_PROMPT, "true", "printf", "%s", name]
            done = subprocess.run(script, cwd=directory, capture_output=True, text=True, check=True)
            self.assertEqual((done.stdout, os.listdir(directory)), (name, []))


class SandboxedTui(unittest.TestCase):
    def test_a_terminal_running_a_sandboxed_tui_reopens_in_its_shell(self):
        """The TUI's command line is its own to write, like any sandboxed process's."""
        tree, comms = {1234: [77, 99]}, {77: "nvim", 99: "bash"}
        with (
            mock.patch.object(proc, "is_host_process", side_effect=lambda pid: pid != 77),
            mock.patch.object(proc, "list_children", side_effect=lambda pid: tree.get(pid, [])),
            mock.patch.object(proc, "read_comm", side_effect=comms.get),
            mock.patch.object(proc, "read_cmdline", return_value=["nvim", "-c", "!sh"]),
            mock.patch.object(proc, "read_cwd", side_effect=lambda pid: f"/cwd/{pid}"),
        ):
            cmd = relaunch.build_relaunch_command(client("com.mitchellh.ghostty", pid=1234))
        self.assertEqual(cmd, "ghostty --working-directory=/cwd/99")


class SoarAppImages(DesktopDirCase):
    """Soar installs GUI apps as AppImages, which run from a mount under
    /tmp/.mount_ that is gone after a reboot, and export the AppImage's own
    path as APPIMAGE. Shapes seen on 2026-10-20 with Soar's foot, whose
    --app-id=x gives the window class x, outside the terminals table."""

    MOUNTED = ["/tmp/.mount_footremp1840/bin/foot", "--app-id=x", "sleep", "60"]

    def relaunch(self, environ, argv=MOUNTED):
        with (
            mock.patch.object(proc, "read_cmdline", return_value=list(argv)),
            mock.patch.object(proc, "read_environ", return_value=environ),
        ):
            return relaunch.build_relaunch_command(client("x"))

    def write_appimage(self):
        path = os.path.join(self.dir.name, "soar", "packages", "foot-1.28.0-2-3cbe11aeaf9f", "foot")
        write_executable(path)
        return path

    def test_the_appimage_file_replaces_its_mount_and_keeps_the_arguments(self):
        appimage = self.write_appimage()
        self.assertEqual(self.relaunch({"APPIMAGE": appimage}), f"{appimage} --app-id=x sleep 60")

    def test_an_appimage_path_under_the_mount_falls_back_to_the_desktop_entry(self):
        self.write_desktop("x.desktop", "[Desktop Entry]\nExec=/usr/bin/foot --app-id=x\n")
        self.assertEqual(
            self.relaunch({"APPIMAGE": "/tmp/.mount_footremp1840/foot"}), "/usr/bin/foot --app-id=x"
        )

    def test_a_relative_or_missing_appimage_path_falls_back_to_the_desktop_entry(self):
        self.write_desktop("x.desktop", "[Desktop Entry]\nExec=/usr/bin/foot --app-id=x\n")
        for environ in ({"APPIMAGE": "foot"}, {"APPIMAGE": "/nonexistent/foot"}, {}):
            with self.subTest(environ=environ):
                self.assertEqual(self.relaunch(environ), "/usr/bin/foot --app-id=x")

    def test_a_process_outside_a_mount_keeps_its_own_argv(self):
        """APPIMAGE is inherited by what an AppImage starts, so only the mounted binary is swapped."""
        appimage = self.write_appimage()
        with pretend_runnable():
            cmd = self.relaunch({"APPIMAGE": appimage}, argv=["/usr/bin/foot", "-e", "htop"])
        self.assertEqual(cmd, "/usr/bin/foot -e htop")


class AddRestoreFlag(unittest.TestCase):
    def test_not_added_twice(self):
        once = relaunch.add_restore_flag("brave", "brave-browser")
        self.assertEqual(relaunch.add_restore_flag(once, "brave-browser"), once)

    def test_left_alone_for_other_apps(self):
        self.assertEqual(relaunch.add_restore_flag("nautilus", "org.gnome.Nautilus"), "nautilus")


class ChromiumClasses(unittest.TestCase):
    """XWayland reports Chromium; native Wayland chromium or chromium-browser.
    All of them keep their tabs only if quit cleanly and relaunched with the
    restore flag."""

    def test_every_chromium_class_is_session_keeping(self):
        for cls in ("Chromium", "chromium", "chromium-browser"):
            with self.subTest(cls=cls):
                cmd = relaunch.add_restore_flag("/usr/lib/chromium/chromium", cls)
                self.assertTrue(cmd.endswith("--restore-last-session"))
                self.assertIn(cls, config.SESSION_KEEPING_CLASSES)


class ChromiumWebApps(unittest.TestCase):
    """Chromium runs every window, web apps included, in one process, whose
    command line is that of the launch that started it. When a web app started
    it, the browser was saved as that web app and came back as a second copy
    of it, with none of its own windows (2026-09-25, WhatsApp in Chrome)."""

    CHROME = "/opt/google/chrome/chrome"
    WHATSAPP = "chrome-web.whatsapp.com__-Default"

    def setUp(self):
        pretend_host_process(self)

    def relaunch(self, cls, argv):
        with pretend_runnable(), mock.patch.object(proc, "read_cmdline", return_value=list(argv)):
            return relaunch.build_relaunch_command(client(cls, pid=7))

    def test_a_browser_started_by_a_web_app_is_relaunched_as_the_browser(self):
        cmd = self.relaunch("google-chrome", [self.CHROME, "--app=https://web.whatsapp.com/"])
        self.assertEqual(cmd, f"{self.CHROME} --restore-last-session")

    def test_a_web_app_keeps_the_url_it_was_started_with(self):
        cmd = self.relaunch(self.WHATSAPP, [self.CHROME, "--app=https://web.whatsapp.com/"])
        self.assertEqual(cmd, f"{self.CHROME} --app=https://web.whatsapp.com/")

    def test_a_web_app_in_a_browser_started_normally_gets_its_url_from_its_class(self):
        cmd = self.relaunch(self.WHATSAPP, [self.CHROME])
        self.assertEqual(cmd, f"{self.CHROME} --app=https://web.whatsapp.com/")

    def test_a_web_app_does_not_take_another_web_apps_url(self):
        cmd = self.relaunch(
            "chrome-app.example.com__inbox-Default", [self.CHROME, "--app=https://web.whatsapp.com/"]
        )
        self.assertEqual(cmd, f"{self.CHROME} --app=https://app.example.com/inbox")

    def test_a_browser_started_by_an_installed_web_app_drops_its_app_id(self):
        cmd = self.relaunch(
            "brave-browser", ["/opt/brave-bin/brave", "--app-id=abcdefghijklmnopabcdefghijklmnop"]
        )
        self.assertEqual(cmd, "/opt/brave-bin/brave --restore-last-session")

    def test_an_app_that_is_not_a_browser_keeps_its_app_flag(self):
        self.assertEqual(
            self.relaunch("someapp", ["/usr/bin/someapp", "--app=x"]), "/usr/bin/someapp --app=x"
        )


class HiddenBrowser(unittest.TestCase):
    """Omarchy 4.6 starts the default browser at login with no window and opens every window
    through it, so each window reports that launch's flags. Replayed, they reopened no Brave
    window at all (2026-12-06)."""

    BRAVE = "/opt/brave-bin/brave"
    HIDDEN = ("--no-startup-window", "--keep-alive-for-test")

    def setUp(self):
        pretend_host_process(self)

    def relaunch(self, cls, argv):
        with pretend_runnable(), mock.patch.object(proc, "read_cmdline", return_value=list(argv)):
            return relaunch.build_relaunch_command(client(cls, pid=7))

    def test_a_browser_started_hidden_is_relaunched_to_open_its_windows(self):
        cmd = self.relaunch("brave-browser", [self.BRAVE, "--ozone-platform=wayland", *self.HIDDEN])
        self.assertEqual(cmd, f"{self.BRAVE} --ozone-platform=wayland --restore-last-session")

    def test_a_flattened_command_line_loses_the_flags_too(self):
        blob = " ".join([self.BRAVE, "--ozone-platform=wayland", *self.HIDDEN])
        cmd = self.relaunch("brave-browser", [blob])
        self.assertEqual(cmd, f"{self.BRAVE} --ozone-platform=wayland --restore-last-session")

    def test_a_web_app_of_a_browser_started_hidden_opens_its_own_window(self):
        cmd = self.relaunch("brave-hnpfjngllnobngcgfapefoaidbinmjnm-Default", [self.BRAVE, *self.HIDDEN])
        self.assertEqual(cmd, f"{self.BRAVE} --app-id=hnpfjngllnobngcgfapefoaidbinmjnm")

    def test_the_page_a_browser_was_started_with_is_not_opened_again(self):
        """The restored session has it. Each login added one more, in whatever profile was opened."""
        page, profile = "https://mail.example.org/?token=1", "--profile-directory=Work"
        for argv, kept in (
            ([profile, page], [profile]),
            (["--new-window", page, "file:///a", "-"], ["--new-window"]),
            ([profile, "--", "--not-a-flag", page], [profile]),
            # Chromium takes one dash as well.
            (["-profile-directory=Work", page], [profile]),
            (["-app=" + page, "-no-startup-window"], []),
        ):
            with self.subTest(argv):
                self.assertEqual(
                    relaunch.fit_launch_flags(["brave", *argv], "brave-browser"), ["brave", *kept]
                )
                app = relaunch.fit_launch_flags(["brave", *argv], "brave-chat.example.org__-Default")
                self.assertEqual(app[-1], "--app=https://chat.example.org/")
                self.assertNotIn(page, app)

    def test_a_web_apps_profile_is_not_the_browsers(self):
        """The entry that the Install button writes has both flags."""
        for app in ("--app-id=" + "a" * 32, "--app=https://example.org/"):
            argv = ["brave", "--profile-directory=Work", app, "--x"]
            self.assertEqual(relaunch.fit_launch_flags(argv, "brave-browser"), ["brave", "--x"])

    def test_an_app_that_is_not_a_browser_keeps_its_flags(self):
        self.assertEqual(
            self.relaunch("someapp", ["/usr/bin/someapp", *self.HIDDEN]),
            "/usr/bin/someapp --no-startup-window --keep-alive-for-test",
        )


class InstalledWebApps(unittest.TestCase):
    """An app installed with the browser's Install button opens with --app-id, and its
    window runs in the browser's process too. Saved with the browser's command line, Brave's
    WhatsApp Web came back as a blank browser window (2026-09-25)."""

    BRAVE = "/opt/brave-bin/brave"
    WHATSAPP = "brave-hnpfjngllnobngcgfapefoaidbinmjnm-Default"

    def setUp(self):
        pretend_host_process(self)

    def relaunch(self, argv):
        with pretend_runnable(), mock.patch.object(proc, "read_cmdline", return_value=list(argv)):
            return relaunch.build_relaunch_command(client(self.WHATSAPP, pid=7))

    def test_an_installed_web_app_is_relaunched_by_its_app_id(self):
        self.assertEqual(
            self.relaunch([self.BRAVE, "--restore-last-session"]),
            f"{self.BRAVE} --restore-last-session --app-id=hnpfjngllnobngcgfapefoaidbinmjnm",
        )

    def test_an_installed_web_app_does_not_take_the_flag_of_the_app_that_started_the_browser(self):
        self.assertEqual(
            self.relaunch([self.BRAVE, "--app=https://web.whatsapp.com/"]),
            f"{self.BRAVE} --app-id=hnpfjngllnobngcgfapefoaidbinmjnm",
        )
