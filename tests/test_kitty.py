"""Kitty's tabs and splits: what the instance reports, and the session file
that replays it.

Every expected session file here was replayed into a real kitty 0.48 and the
instance it built compared against the one it came from, so the shapes below
are what kitty actually does, not what its documentation suggests.
"""

import io
import json
import os
import shlex
import subprocess
import sys
import unittest
from unittest import mock

from omarchy_last_session import agents, kitty, proc, relaunch
from tests.helpers import pretend_host_process


def pane(pane_id, cwd="/home/alex", cmdline=("/usr/bin/bash",), title="", named=False, active=False):
    """A pane as `kitten @ ls` reports it."""
    return {
        "id": pane_id,
        "cwd": cwd,
        "title": title,
        "title_overridden": named,
        "is_active": active,
        "foreground_processes": [{"pid": 900 + pane_id, "cwd": cwd, "cmdline": list(cmdline)}],
    }


def tab(panes, pairs=None, title="", named=False, layout="splits", active=False, layouts=("splits", "tall")):
    return {
        "title": title,
        "title_overridden": named,
        "layout": layout,
        "is_active": active,
        "enabled_layouts": list(layouts),
        "layout_state": {"pairs": pairs} if pairs else {},
        "windows": panes,
    }


def render(*os_windows, cmdlines=None):
    """The session file's lines. Each pane's program is read from /proc, which
    here says what kitty's reply says unless `cmdlines` ({pid: argv}) differs."""
    if cmdlines is None:
        cmdlines = {
            process["pid"]: process["cmdline"]
            for tabs in os_windows
            for each_tab in tabs
            for window in each_tab["windows"]
            for process in window["foreground_processes"]
            if "pid" in process
        }
    with (
        mock.patch.object(proc, "read_cmdline", side_effect=cmdlines.get),
        mock.patch.object(proc, "read_arguments", side_effect=cmdlines.get),
    ):
        return kitty.render_session([{"tabs": list(tabs)} for tabs in os_windows]).splitlines()


class OnePane(unittest.TestCase):
    def test_a_tab_of_one_pane_is_one_launch(self):
        self.assertEqual(
            render([tab([pane(1, "/srv")], pairs={"one": 1})]),
            ["new_tab", "enabled_layouts splits,tall", "layout splits", "launch --var ols_pane=1 --cwd=/srv"],
        )

    def test_the_file_ends_with_a_newline(self):
        self.assertTrue(kitty.render_session([{"tabs": [tab([pane(1)])]}]).endswith("\n"))


class SplitTree(unittest.TestCase):
    """Kitty splits the focused pane, so a tree is rebuilt by focusing the pane
    each pair grew from and splitting it again. A pair is rebuilt before its
    children, so every pane exists by the time it is split."""

    # What a real kitty reported for four panes: one vsplit off the first, one
    # hsplit off each side. Both sides of the root are pairs, which a walk that
    # only ever splits the newest pane gets wrong.
    NESTED = {
        "one": {"horizontal": False, "one": 1, "two": 4},
        "two": {"horizontal": False, "one": 2, "two": 3},
    }

    def render_panes(self, pairs, count):
        panes = [pane(i, f"/pane{i}") for i in range(1, count + 1)]
        return render([tab(panes, pairs=pairs)])[3:]

    def test_a_nested_tree_is_rebuilt_pane_by_pane(self):
        self.assertEqual(
            self.render_panes(self.NESTED, 4),
            [
                "launch --var ols_pane=1 --cwd=/pane1",
                "focus_matching_window var:ols_pane=1",
                "launch --location=vsplit --var ols_pane=2 --cwd=/pane2",
                "focus_matching_window var:ols_pane=1",
                "launch --location=hsplit --var ols_pane=4 --cwd=/pane4",
                "focus_matching_window var:ols_pane=2",
                "launch --location=hsplit --var ols_pane=3 --cwd=/pane3",
            ],
        )

    def test_panes_side_by_side_are_split_vertically(self):
        """Kitty calls a pair horizontal when its panes sit side by side, and
        the split that puts one beside another is vsplit."""
        lines = self.render_panes({"horizontal": True, "one": 1, "two": 2}, 2)
        self.assertIn("--location=vsplit", lines[2])

    def test_panes_above_each_other_are_split_horizontally(self):
        lines = self.render_panes({"horizontal": False, "one": 1, "two": 2}, 2)
        self.assertIn("--location=hsplit", lines[2])

    def test_a_pair_without_a_side_is_side_by_side(self):
        lines = self.render_panes({"one": 1, "two": 2}, 2)
        self.assertIn("--location=vsplit", lines[2])

    def test_a_tab_that_was_never_split_has_one_pair_and_no_split(self):
        """Kitty reports a lone pane as a pair holding only its `one` side."""
        self.assertEqual(self.render_panes({"one": 1}, 1), ["launch --var ols_pane=1 --cwd=/pane1"])

    def test_a_pair_holding_only_its_two_side_is_one_launch(self):
        self.assertEqual(self.render_panes({"two": 1}, 1), ["launch --var ols_pane=1 --cwd=/pane1"])

    def test_panes_are_found_by_their_group_which_an_overlay_leaves_behind(self):
        """Pane 2 was an overlay on pane 1, so the next pane is 3 in group 2. It stopped every save."""
        listed = tab([pane(1), pane(3)], {"one": 1, "two": 2})
        listed["groups"] = [{"id": 1, "windows": [1]}, {"id": 2, "windows": [3]}]
        self.assertEqual(
            [line for line in render([listed]) if "ols_pane" in line],
            [
                "launch --var ols_pane=1 --cwd=/home/alex",
                "focus_matching_window var:ols_pane=1",
                "launch --location=vsplit --var ols_pane=3 --cwd=/home/alex",
            ],
        )

    def test_a_pair_holding_no_pane_is_an_error(self):
        with self.assertRaises(ValueError):
            self.render_panes({"horizontal": False}, 1)

    def test_a_layout_that_is_not_splits_just_lists_its_panes(self):
        """Tall, grid and stack arrange the panes themselves, so the order they
        were opened in is the whole of it."""
        panes = [pane(1, "/one"), pane(2, "/two")]
        lines = render([tab(panes, layout="tall")])
        self.assertEqual(
            lines[2:],
            ["layout tall", "launch --var ols_pane=1 --cwd=/one", "launch --var ols_pane=2 --cwd=/two"],
        )


class TabsAndWindows(unittest.TestCase):
    def test_every_tab_is_asked_for_including_the_first(self):
        lines = render([tab([pane(1)]), tab([pane(2)])])
        self.assertEqual([line for line in lines if line.startswith("new_tab")], ["new_tab", "new_tab"])

    def test_a_tab_the_user_named_keeps_its_name(self):
        lines = render([tab([pane(1)], title="build logs", named=True)])
        self.assertEqual(lines[0], "new_tab build logs")

    def test_a_title_the_shell_wrote_is_not_kept(self):
        """It says where the shell was, which the new one will say again."""
        self.assertEqual(render([tab([pane(1)], title="~/Projects")])[0], "new_tab")

    def test_a_second_os_window_is_asked_for(self):
        lines = render([tab([pane(1)])], [tab([pane(2)])])
        self.assertEqual(lines.count("new_os_window"), 1)
        self.assertLess(lines.index("new_tab"), lines.index("new_os_window"))

    def test_the_pane_and_tab_that_had_the_keyboard_come_back_focused(self):
        lines = render(
            [
                tab([pane(1), pane(2, active=True)], pairs={"one": 1, "two": 2}),
                tab([pane(3, active=True)], active=True),
            ]
        )
        self.assertIn("focus_matching_window var:ols_pane=2", lines)
        self.assertEqual(lines[-1], "focus_tab 1")

    def test_the_first_tab_needs_no_asking_for(self):
        lines = render([tab([pane(1, active=True)], active=True)])
        self.assertNotIn("focus_tab 0", lines)


class PaneContents(unittest.TestCase):
    def setUp(self):
        pretend_host_process(self)

    def test_a_tui_is_started_again(self):
        line = render([tab([pane(1, "/repo", cmdline=("/usr/bin/nvim", "README.md"))])])[-1]
        self.assertEqual(line, "launch --var ols_pane=1 --cwd=/repo /usr/bin/nvim README.md")

    def test_a_shell_prompt_is_left_to_kitty(self):
        """Kitty opens the user's shell in the pane's directory by itself."""
        self.assertEqual(
            render([tab([pane(1, "/repo", cmdline=("/usr/bin/zsh",))])])[-1],
            "launch --var ols_pane=1 --cwd=/repo",
        )

    def test_a_per_run_temporary_file_is_not_replayed(self):
        line = render([tab([pane(1, cmdline=("yazi", "--cwd-file=/tmp/yazi-8831"))])])[-1]
        self.assertTrue(line.endswith("yazi"), line)

    def test_a_directory_with_a_space_is_quoted(self):
        line = render([tab([pane(1, "/home/alex/my notes")])])[-1]
        self.assertEqual(line, "launch --var ols_pane=1 '--cwd=/home/alex/my notes'")

    def test_a_pane_the_user_titled_keeps_its_title(self):
        line = render([tab([pane(1, title="server", named=True)])])[-1]
        self.assertIn("--title=server", line)


class AgentInAPane(unittest.TestCase):
    def test_an_agent_configured_as_a_tui_still_drops_its_job(self):
        with (
            mock.patch.object(kitty.config, "TUI_PROGRAMS", {"copilot"}),
            mock.patch.object(kitty, "read_host_program", return_value=["copilot", "-p", "job"]),
        ):
            self.assertEqual(kitty.find_program({"foreground_processes": [{"pid": 77}]}), ([], None))

    def render(self, pid, tree, comms, argvs, is_host=True, is_installed=True, settings=()):
        reported = {**pane(1, "/repo"), "pid": pid}
        with (
            mock.patch.object(agents, "pin_settings", return_value=list(settings)),
            mock.patch.object(proc, "is_host_process", return_value=is_host),
            mock.patch.object(proc, "list_children", side_effect=lambda pid: tree.get(pid, [])),
            mock.patch.object(proc, "read_comm", side_effect=comms.get),
            mock.patch.object(relaunch, "is_runnable", return_value=is_installed),
        ):
            return shlex.split(render([tab([reported])], cmdlines=argvs)[-1])

    def test_one_typed_at_a_prompt_comes_back_and_leaves_the_prompt(self):
        argv = self.render(50, {50: [51]}, {50: "bash", 51: "opencode"}, {50: ["bash"], 51: ["opencode"]})
        self.assertEqual(argv[-6:], ["--cwd=/repo", "sh", "-c", relaunch.THEN_PROMPT, "bash", "opencode"])

    def test_one_typed_at_a_prompt_a_launcher_opened_leaves_that_prompt(self):
        argv = self.render(
            50,
            {50: [51], 51: [52]},
            {50: "sh", 51: "fish", 52: "opencode"},
            {50: ["sh", "-c", "cd /repo; fish"], 51: ["fish"], 52: ["opencode"]},
        )
        self.assertEqual(argv[-5:], ["sh", "-c", relaunch.THEN_PROMPT, "fish", "opencode"])

    def test_one_the_pane_was_opened_with_is_started_directly(self):
        argv = self.render(50, {}, {50: "opencode"}, {50: ["opencode"]})
        self.assertEqual(argv[-2:], ["--cwd=/repo", "opencode"])

    def test_an_account_directory_cannot_add_a_line_to_the_session_file(self):
        settings = ("env", "CODEX_HOME=/a\nlaunch evil")
        argv = self.render(50, {}, {50: "codex"}, {50: ["codex"]}, settings=settings)
        # shlex keeps the $ of the $'...' that kitty reads: tests/integration has the real one.
        self.assertEqual(argv[-2:], ["$CODEX_HOME=/a\\u000alaunch evil", "codex"])

    def test_an_option_comes_back_whatever_is_in_its_value(self):
        for value, written in (
            ("", ""),
            ("it's\na \\ list\u2028", "$it\\u0027s\\u000aa \\u005c list\\u2028"),
        ):
            with self.subTest(value):
                claude = ["claude", "--append-system-prompt", value]
                argv = self.render(50, {}, {50: "claude"}, {50: claude})
                self.assertEqual(argv[-3:], ["claude", "--append-system-prompt", written])

    def test_an_agent_that_moved_to_a_directory_reopens_there(self):
        """Its pane reports the directory of the shell it was typed in."""
        tree, comms = {50: [51]}, {50: "bash", 51: "grok"}
        argvs = {50: ["bash"], 51: ["grok", "--cwd", "project"]}
        for moved_to, pane_argv in (("/repo/project", ["--cwd=/repo/project"]), ("/a\nb", ["--cwd=/repo"])):
            with self.subTest(moved_to), mock.patch.object(proc, "read_cwd", return_value=moved_to):
                argv = self.render(50, tree, comms, argvs)
                self.assertEqual([arg for arg in argv if arg.startswith("--cwd")], pane_argv)
                self.assertEqual("grok" in argv, moved_to == "/repo/project")

    def test_one_that_is_not_on_path_leaves_the_prompt(self):
        argv = self.render(50, {}, {50: "opencode"}, {50: ["opencode"]}, is_installed=False)
        self.assertEqual(argv[-1], "--cwd=/repo")

    def test_a_sandboxed_one_is_not_started_on_the_host(self):
        argv = self.render(50, {}, {50: "opencode"}, {50: ["opencode"]}, is_host=False)
        self.assertEqual(argv[-1], "--cwd=/repo")


class UntrustedText(unittest.TestCase):
    """A session file is a list of directives, one per line, and a title is
    whatever ran in the pane printed. A title carrying a newline would be read
    as another directive."""

    def setUp(self):
        pretend_host_process(self)

    def test_a_title_holding_a_newline_is_dropped(self):
        line = render([tab([pane(1, title="ok\nlaunch rm -rf /", named=True)])])[-1]
        self.assertNotIn("rm -rf", line)

    def test_a_tab_title_holding_a_newline_is_dropped(self):
        lines = render([tab([pane(1)], title="ok\nlaunch rm -rf /", named=True)])
        self.assertEqual(lines[0], "new_tab")

    def test_a_directory_holding_a_newline_is_dropped(self):
        line = render([tab([pane(1, "/tmp/ok\nlaunch rm -rf /")])])[-1]
        self.assertEqual(line, "launch --var ols_pane=1")

    def test_a_directory_that_is_not_utf8_is_dropped(self):
        line = render([tab([pane(1, "/tmp/bad\udcff")])])[-1]
        self.assertEqual(line, "launch --var ols_pane=1")

    def test_text_holding_any_line_break_kitty_splits_on_is_dropped(self):
        """Kitty splits the file with str.splitlines(), which breaks at more than \\n and \\r."""
        for brk in ("\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"):
            with self.subTest(brk=repr(brk)):
                line = render([tab([pane(1, f"/tmp/ok{brk}launch rm -rf /", title=f"a{brk}b", named=True)])])[
                    -1
                ]
                self.assertEqual(line, "launch --var ols_pane=1")

    def test_a_program_holding_a_newline_is_dropped(self):
        line = render([tab([pane(1, "/repo", cmdline=("/usr/bin/nvim", "a\nlaunch rm -rf /"))])])[-1]
        self.assertEqual(line, "launch --var ols_pane=1 --cwd=/repo")


class LayoutNames(unittest.TestCase):
    """Kitty reports a tab's layouts by name, an enabled one with its options
    after a colon; anything else would be read as more of the session file."""

    def test_an_enabled_layout_keeps_its_options(self):
        lines = render([tab([pane(1)], layouts=("tall:bias=50;full_size=1", "splits:split_axis=horizontal"))])
        self.assertEqual(lines[1], "enabled_layouts tall:bias=50;full_size=1,splits:split_axis=horizontal")

    def test_an_enabled_layout_holding_a_line_break_or_comma_is_dropped(self):
        for bad in (
            "tall\nlaunch rm -rf /",
            "tall:bias=50\nlaunch sh",
            "tall,grid",
            "tall:bias=50 x",
            "Tall\u2028x",
        ):
            with self.subTest(bad=bad):
                self.assertEqual(
                    render([tab([pane(1)], layouts=(bad, "splits"))])[1], "enabled_layouts splits"
                )

    def test_no_valid_enabled_layout_writes_no_enabled_layouts_line(self):
        lines = render([tab([pane(1)], layouts=("tall\nlaunch rm -rf /",))])
        self.assertFalse([line for line in lines if line.startswith("enabled_layouts")])

    def test_a_layout_that_is_not_a_name_writes_no_layout_line(self):
        for bad in ("splits\nlaunch rm -rf /", "splits\n", "tall:bias=50", ""):
            with self.subTest(bad=bad):
                lines = render([tab([pane(1)], layout=bad)])
                self.assertEqual([line for line in lines if line.startswith("layout")], [])
                self.assertNotIn("launch rm -rf /", lines)


class ProgramFromProc(unittest.TestCase):
    """Kitty's reply repeats a program's command line, which the program can
    rewrite; /proc holds the one the host process actually runs."""

    def setUp(self):
        pretend_host_process(self)

    def test_the_program_is_read_from_proc_not_from_kittys_reply(self):
        reported = pane(1, "/repo", cmdline=("/usr/bin/nvim", "README.md"))
        line = render([tab([reported])], cmdlines={901: ["/usr/bin/nvim", "notes.md"]})[-1]
        self.assertEqual(line, "launch --var ols_pane=1 --cwd=/repo /usr/bin/nvim notes.md")

    def test_a_foreground_process_without_a_pid_gives_no_program(self):
        reported = pane(1, "/repo", cmdline=("/usr/bin/nvim", "README.md"))
        del reported["foreground_processes"][0]["pid"]
        with mock.patch.object(proc, "read_cmdline", return_value=["/usr/bin/nvim", "README.md"]):
            line = kitty.render_session([{"tabs": [tab([reported])]}]).splitlines()[-1]
        self.assertEqual(line, "launch --var ols_pane=1 --cwd=/repo")

    def test_a_process_that_is_gone_gives_no_program(self):
        line = render([tab([pane(1, "/repo", cmdline=("/usr/bin/nvim",))])], cmdlines={})[-1]
        self.assertEqual(line, "launch --var ols_pane=1 --cwd=/repo")


class SandboxedPane(unittest.TestCase):
    def test_a_sandboxed_tui_is_not_replayed_on_the_host(self):
        with mock.patch.object(proc, "is_host_process", return_value=False):
            line = render([tab([pane(1, "/repo", cmdline=("/usr/bin/nvim", "README.md"))])])[-1]
        self.assertEqual(line, "launch --var ols_pane=1 --cwd=/repo")


class ListenAddress(unittest.TestCase):
    """Kitty exports its socket to the processes it starts and to nothing else,
    so the address is read from a pane's shell rather than guessed."""

    def setUp(self):
        pretend_host_process(self)

    def read_address(self, environs):
        with (
            mock.patch.object(proc, "list_children", return_value=sorted(environs)),
            mock.patch.object(proc, "read_environ", side_effect=lambda pid: environs[pid]),
        ):
            return kitty.find_listen_address(7)

    def test_the_socket_is_read_from_a_pane(self):
        address = self.read_address({11: {}, 12: {"KITTY_LISTEN_ON": "unix:@mykitty-7"}})
        self.assertEqual(address, "unix:@mykitty-7")

    def test_a_pane_running_a_sandboxed_process_is_not_asked_for_the_socket(self):
        environs = {11: {"KITTY_LISTEN_ON": "unix:@planted"}, 12: {"KITTY_LISTEN_ON": "unix:@mykitty-7"}}
        with mock.patch.object(proc, "is_host_process", side_effect=lambda pid: pid != 11):
            self.assertEqual(self.read_address(environs), "unix:@mykitty-7")

    def test_a_kitty_without_remote_control_has_no_socket(self):
        self.assertIsNone(self.read_address({11: {"PATH": "/usr/bin"}}))

    def test_a_kitty_with_no_panes_left_has_no_socket(self):
        self.assertIsNone(self.read_address({}))


class ReadmeConfig(unittest.TestCase):
    def test_the_readme_has_kitty_listen_on_a_socket_file(self):
        """An abstract socket (unix:@name) has no file, so a sandboxed app sharing
        the network namespace could drive kitty's remote control."""
        readme = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "README.md")
        with open(readme) as f:
            listens = [line.split()[1] for line in f if line.startswith("listen_on ")]
        self.assertEqual(listens, ["unix:${XDG_RUNTIME_DIR}/kitty-{kitty_pid}"])


class ReadLayout(unittest.TestCase):
    def answer(self, returncode=0, stdout="[]", error=None):
        done = subprocess.CompletedProcess([], returncode, stdout=stdout, stderr="")
        with (
            mock.patch.object(subprocess, "run", side_effect=error, return_value=done),
            mock.patch.object(sys, "stderr", io.StringIO()),
        ):
            return kitty.read_layout("unix:@mykitty-7")

    def test_what_kitty_reports_is_decoded(self):
        self.assertEqual(self.answer(stdout=json.dumps([{"tabs": []}])), [{"tabs": []}])

    def test_a_refused_request_reads_as_nothing(self):
        """Remote control is off, so there is nothing to read and nothing to
        report: the fallback is the plain terminal relaunch."""
        self.assertIsNone(self.answer(returncode=1, stdout=""))

    def test_an_unreadable_answer_reads_as_nothing(self):
        self.assertIsNone(self.answer(stdout="not json"))

    def test_a_missing_kitten_reads_as_nothing(self):
        self.assertIsNone(self.answer(error=FileNotFoundError("kitten")))

    def test_a_kitty_that_does_not_answer_reads_as_nothing(self):
        self.assertIsNone(self.answer(error=subprocess.TimeoutExpired("kitten", 5)))


class SessionText(unittest.TestCase):
    def test_nothing_without_a_socket(self):
        with mock.patch.object(kitty, "find_listen_address", return_value=None):
            self.assertIsNone(kitty.build_session_text(7))

    def test_nothing_when_the_instance_says_nothing(self):
        with (
            mock.patch.object(kitty, "find_listen_address", return_value="unix:@k-7"),
            mock.patch.object(kitty, "read_layout", return_value=[]),
        ):
            self.assertIsNone(kitty.build_session_text(7))

    def test_the_layout_becomes_a_session_file(self):
        with (
            mock.patch.object(kitty, "find_listen_address", return_value="unix:@k-7"),
            mock.patch.object(kitty, "read_layout", return_value=[{"tabs": [tab([pane(1, "/srv")])]}]),
        ):
            self.assertIn("--cwd=/srv", kitty.build_session_text(7))
