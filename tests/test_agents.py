import json
import os
import tempfile
from pathlib import Path
from unittest import mock

from omarchy_last_session import agent_options, agents, conversations
from tests.helpers import FakeProcCase

GROK_ID = "11111111-1111-7111-8111-111111111111"
COPILOT_ID = "55555555-5555-4555-8555-555555555555"
PI_ID = "22222222-2222-7222-8222-222222222222"
CLAUDE_ID = "33333333-3333-4333-8333-333333333333"
AGY_ID = "44444444-4444-4444-8444-444444444444"


class LiveSessions(FakeProcCase):
    """The session each harness has open, read from /proc and its own state files."""

    def find_typed(self, pid):
        """The agent typed under pid and what it is started again with, but for the option that keeps
        it off a shared server."""
        agent = agents.find_in_terminal(pid)
        command = agent and agents.read_command(agent, agents.proc.read_arguments(agent) or [])
        own_server = {"--no-server", "--no-daemon", "--no-leader", "--standalone"}
        return (agent, [arg for arg in command if arg not in own_server]) if command else None

    def test_an_optional_value_that_is_not_there_drops_nothing_else(self):
        self.assertEqual(
            agent_options.drop(["--resume", "--yolo", "--resume"], {"--resume": "?"}), ["--yolo"]
        )

    def test_codex_writer_lock_is_used_only_when_the_thread_is_unambiguous(self):
        thread = "12345678-1234-7123-8123-123456789abc"
        other = "87654321-4321-7321-8321-cba987654321"
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(agents.proc, "PROC_ROOT", directory),
            mock.patch.object(agents.proc, "list_children", side_effect=lambda pid: [42] if pid == 1 else []),
            mock.patch.object(agents.proc, "is_host_process", return_value=True),
            mock.patch.object(agents.proc, "read_comm", return_value="codex"),
            mock.patch.object(
                conversations, "find_codex_rollout", return_value=os.path.join(directory, "rollout")
            ),
        ):
            descriptors = Path(directory) / "42" / "fd"
            descriptors.mkdir(parents=True)
            (Path(directory) / "rollout").touch()
            (descriptors / "3").symlink_to(f"/account/thread-writer-locks/{thread}.lock")
            (descriptors / "4").symlink_to(f"/unrelated/{other}.lock")
            (descriptors / "6").symlink_to("/account/thread-writer-locks/index.lock")
            self.assertEqual(agents.live_session("codex", 1), thread)
            (descriptors / "5").symlink_to(f"/account/thread-writer-locks/{other}.lock")
            self.assertEqual(agents.live_session("codex", 1), conversations.SEVERAL)

    def test_claude_reads_its_process_record(self):
        claude_home = self.home / ".claude"
        (claude_home / "sessions").mkdir(parents=True)
        (claude_home / "sessions" / "11.json").write_text(json.dumps({"pid": 11, "sessionId": CLAUDE_ID}))
        self.process(10, "foot", children=[11])
        self.process(11, "claude", environ={"CLAUDE_CONFIG_DIR": str(claude_home)})
        # It has an ID before the first message, and `claude --resume` fails without a transcript.
        self.assertEqual(agents.live_session("claude", 10), conversations.EMPTY)
        (claude_home / "projects" / "-work").mkdir(parents=True)
        (claude_home / "projects" / "-work" / f"{CLAUDE_ID}.jsonl").touch()
        self.assertEqual(agents.live_session("claude", 10), CLAUDE_ID)
        (claude_home / "sessions" / "11.json").write_text(json.dumps({"pid": 99, "sessionId": CLAUDE_ID}))
        self.assertIsNone(agents.live_session("claude", 10))

    def test_agy_reads_its_presence_lock(self):
        self.process(10, "foot", children=[11])
        self.process(11, "agy", fds=[f"/h/.gemini/antigravity-cli/presence/{AGY_ID}.lock", "/h/log/cli.log"])
        self.assertEqual(agents.live_session("agy", 10), AGY_ID)

    def test_grok_reads_the_event_log_under_its_own_home(self):
        grok_home = self.home / ".grok"
        events = f"{grok_home}/sessions/%2Fwork/{GROK_ID}/events.jsonl"
        self.process(10, "foot", children=[11])
        self.process(11, "grok", fds=[events], environ={"GROK_HOME": str(grok_home)})
        self.assertEqual(agents.live_session("grok", 10), GROK_ID)
        with mock.patch.dict(agents.os.environ, {"HOME": str(self.home / "other")}):
            self.process(20, "foot", children=[21])
            self.process(21, "grok", fds=[events])
            self.assertIsNone(agents.live_session("grok", 20))

    def test_copilot_reads_the_hold_of_its_own_process(self):
        # Copilot's process names itself MainThread, so no comm is relied on.
        self.process(10, "foot", children=[11])
        session = self.home / ".copilot" / "session-state" / COPILOT_ID
        self.process(11, "MainThread", fds=[f"{session}/inuse.11.hold"])
        # Copilot does not find one with nothing sent.
        self.assertEqual(agents.live_session("copilot", 10), conversations.EMPTY)
        session.mkdir(parents=True)
        (session / "events.jsonl").touch()
        self.assertEqual(agents.live_session("copilot", 10), COPILOT_ID)
        self.process(20, "foot", children=[21])
        self.process(21, "MainThread", fds=[f"/h/.copilot/session-state/{COPILOT_ID}/inuse.99.hold"])
        self.assertIsNone(agents.live_session("copilot", 20))

    def test_an_agent_started_by_hand_is_found_below_the_terminals_shell(self):
        self.process(10, "foot", children=[11])
        self.process(11, "bash", children=[12])
        self.process(
            12, "agy", argv=["agy"], fds=[f"/a/antigravity-cli/presence/{AGY_ID}.lock"], children=[13]
        )
        # One it runs as a tool is not what the terminal shows.
        self.process(13, "MainThread", fds=[f"/h/.copilot/session-state/{COPILOT_ID}/inuse.13.hold"])
        self.assertEqual(self.find_typed(10), (12, ["agy", "--conversation", AGY_ID]))

    def test_the_session_of_an_agents_tool_is_not_taken_for_its_own(self):
        """OpenCode's own session cannot be read, and the one it ran as a tool can."""
        self.process(10, "foot", children=[11])
        self.process(11, "bash", children=[12])
        self.process(12, "opencode", argv=["opencode"], children=[13])
        self.process(13, "agy", fds=[f"/a/antigravity-cli/presence/{AGY_ID}.lock"], argv=["agy"])
        self.assertEqual(self.find_typed(10), (12, ["opencode"]))

    def test_a_tools_session_is_not_that_of_an_agent_without_one(self):
        for number, argv in enumerate((["codex"], ["codex", "tidy up"]), 1):
            with self.subTest(argv):
                pid = number * 100
                home, rollout = self.write_rollout(GROK_ID)
                environ = {"CODEX_HOME": str(home)}
                self.process(pid, "foot", children=[pid + 1])
                self.process(pid + 1, "codex", children=[pid + 2], environ=environ, argv=argv)
                self.process(pid + 2, "bash", children=[pid + 3], argv=["bash", "-c", "codex exec x"])
                self.process(
                    pid + 3, "node", children=[pid + 4], argv=["node", "/usr/bin/codex", "exec", "x"]
                )
                self.process(
                    pid + 4, "codex", fds=[rollout], environ=environ, argv=["/opt/codex", "exec", "x"]
                )
                self.assertIsNone(agents.live_session("codex", pid))
                expected = (pid + 1, ["codex"]) if argv == ["codex"] else None
                self.assertEqual(self.find_typed(pid), expected)

    def test_a_codex_server_has_a_windows_session_only_while_it_serves_no_other(self):
        """It came back in two windows: the one that had it, and the one that had started the server."""
        home, rollout = self.write_rollout(GROK_ID)
        environ = {"CODEX_HOME": str(home)}
        self.process(10, "foot", children=[11])
        self.process(11, "codex", children=[12], environ=environ, argv=["codex", "resume"])
        self.process(12, "codex", fds=[rollout], environ=environ, argv=["/opt/codex", "app-server"])
        lock = f"{home}/thread-writer-locks/{PI_ID}.lock"
        self.process(21, "codex", fds=[lock], environ=environ, argv=["codex"])
        self.assertEqual(agents.live_session("codex", 10), GROK_ID)
        self.assertEqual(self.find_typed(10), (11, ["codex", "resume", GROK_ID]))
        self.process(31, "codex", environ=environ, argv=["codex", "resume", GROK_ID])
        self.assertIsNone(agents.live_session("codex", 10))
        self.assertEqual(self.find_typed(10), (11, ["codex", "resume"]))

    def test_a_launchers_child_has_the_session(self):
        """Codex installed by npm: node runs its launcher, which runs the binary."""
        home, rollout = self.write_rollout(GROK_ID)
        self.process(10, "foot", children=[11])
        self.process(11, "node", argv=["node", "/usr/bin/codex"], children=[12])
        self.process(12, "codex", fds=[rollout], environ={"CODEX_HOME": str(home)}, argv=["codex"])
        self.assertEqual(self.find_typed(10), (12, ["codex", "resume", GROK_ID]))

    def test_an_agent_that_is_a_script_is_not_taken_for_the_other_kind_it_runs(self):
        self.process(10, "foot", children=[11])
        self.process(11, "node", argv=["node", "/usr/bin/copilot"], children=[12])
        self.process(12, "agy", fds=[f"/a/antigravity-cli/presence/{AGY_ID}.lock"], argv=["agy"])
        self.assertEqual(self.find_typed(10), (11, ["copilot"]))

    def test_a_codex_thread_that_was_never_saved_is_not_resumed(self):
        """Codex locks a thread before the first message; `codex resume` with it closed the terminal."""
        home = self.home / ".codex"
        self.process(10, "foot", children=[11])
        self.process(11, "bash", children=[12])
        self.process(
            12,
            "codex",
            fds=[f"{home}/thread-writer-locks/{GROK_ID}.lock"],
            environ={"CODEX_HOME": str(home)},
            argv=["codex", "-c", "check_for_update_on_startup=false"],
        )
        self.assertEqual(agents.live_session("codex", 10), conversations.EMPTY)
        self.assertEqual(self.find_typed(10), (12, ["codex", "-c", "check_for_update_on_startup=false"]))

    def test_an_agent_with_no_conversation_opens_a_new_one(self):
        for number, argv in enumerate(
            (["/usr/lib/claude-code/claude"], ["opencode"], ["/bin/sh", "/usr/bin/pi"], ["codex", "resume"]),
            1,
        ):
            with self.subTest(argv):
                pid = number * 100
                self.process(pid, "foot", children=[pid + 1])
                self.process(pid + 1, "bash", children=[pid + 2], argv=["bash"])
                self.process(pid + 2, "agent", argv=argv)
                name = next(
                    os.path.basename(arg) for arg in argv if os.path.basename(arg) in agents.RESUMABLE
                )
                # Codex was asked for its list of sessions.
                asked = ["resume"] if argv[1:] == ["resume"] else []
                self.assertEqual(self.find_typed(pid), (pid + 2, [name, *asked]))

    def test_an_agent_given_a_job_is_not_run_again(self):
        for number, argv in enumerate(
            (["codex", "exec", "tidy up"], ["claude", "-p", "tidy"], ["vim", "pi"]), 1
        ):
            with self.subTest(argv):
                self.process(number * 100, "foot", children=[number * 100 + 1])
                self.process(number * 100 + 1, "agent", argv=argv)
                self.assertIsNone(self.find_typed(number * 100))

    def test_a_typed_session_option_is_kept_without_the_prompt(self):
        for pid, name in enumerate(("opencode", "kilo"), 10):
            self.process(pid, name, argv=[name, "--session", "ses_123", "--prompt", "job"])
            self.assertEqual(self.find_typed(pid), (pid, [name, "--session", "ses_123"]))
            self.assertIsNone(agents.explicit_session(name, ["--session", "../other"]))

    def test_a_typed_agent_keeps_its_permissions(self):
        """It came back with the account's own, which can allow more (marketplace review of 1e932dc)."""
        for pid, argv in enumerate(
            (
                ["claude", "--permission-mode", "plan"],
                ["claude", "--disallowedTools", "Bash", "Edit", "--add-dir=/work"],
                ["claude", "--tools", ""],
                ["codex", "--sandbox", "read-only", "-a", "on-request", "--profile", "careful"],
                ["copilot", "--deny-tool", "shell(git push)", "write", "--available-tools"],
                ["grok", "--sandbox", "strict", "--deny", "Bash"],
                ["agy", "--mode", "plan", "--sandbox"],
                ["opencode", "--agent", "plan"],
                ["kilo", "--agent", "plan"],
                # Their switches take a word that turns them off.
                ["opencode", "--auto", "false", "--mdns", "no"],
                ["kilo", "--auto", "false"],
                ["claude", "--append-system-prompt", "- be terse"],
                ["codex", "--remote", "unix:///run/codex.sock"],
                ["pi", "--tools", "read,grep", "-nc"],
            ),
            10,
        ):
            with self.subTest(argv):
                self.process(pid, argv[0], argv=argv)
                self.assertEqual(self.find_typed(pid), (pid, argv))

    def test_the_prompt_and_the_choice_of_session_are_not_among_the_options(self):
        for pid, (argv, kept) in enumerate(
            (
                (["claude", "--model", "opus", "--resume", "old", "job"], ["claude", "--model", "opus"]),
                (["claude", "--verbose", "--", "--model"], ["claude", "--verbose"]),
                (["claude", "--file", "file_a:doc.txt", "file_b:b.txt", "--ide"], ["claude", "--ide"]),
                (["opencode", "--auto", "--prompt", "- fix the list"], ["opencode", "--auto"]),
                (["opencode", "--continue", "false", "--auto"], ["opencode", "--auto"]),
                (
                    ["codex", "-s", "read-only", "resume", "--last", "--search"],
                    ["codex", "-s", "read-only", "--search", "resume"],
                ),
                (["copilot", "--plan", "-i", "job", "--continue"], ["copilot", "--plan"]),
                (["grok", "--restore-code", "-r", "old", "--no-plan"], ["grok", "--no-plan"]),
            ),
            10,
        ):
            with self.subTest(argv):
                self.process(pid, argv[0], argv=argv)
                self.assertEqual(self.find_typed(pid), (pid, kept))

    def test_a_typed_agent_does_not_move_to_its_directory_again(self):
        """Grok and Copilot run in the directory they are given, which is then the terminal's too.
        From there `..` is another one. Codex stays where it was started."""
        for pid, (argv, kept) in enumerate(
            (
                (["grok", "--cwd", "..", "--no-plan"], ["grok", "--no-plan"]),
                (["grok", "--cwd=.."], ["grok"]),
                (["copilot", "-C", "..", "--plan"], ["copilot", "--plan"]),
                (["codex", "-C", ".."], ["codex", "-C", ".."]),
            ),
            10,
        ):
            with self.subTest(argv):
                self.process(pid, argv[0], argv=argv)
                self.assertEqual(self.find_typed(pid), (pid, kept))

    def test_an_option_the_wrapper_adds_at_every_start_is_saved_once(self):
        """Arch's `codex` puts it before the options it is given. Of two values the last one counts."""
        added = ["-c", "check_for_update_on_startup=false"]
        self.process(10, "codex", argv=["codex", *added, "-c", "a=1", "-c", "a=2", *added, "-c", "a=1"])
        self.assertEqual(self.find_typed(10), (10, ["codex", "-c", "a=2", *added, "-c", "a=1"]))

    def test_an_agent_whose_options_are_not_understood_is_not_reopened(self):
        """Without one that was a limit, the agent could do more than before."""
        pid = 100
        for agent in sorted(agents.RESUMABLE):
            for options in (["--new-limit"], ["--new-limit=x"], ["--model"], ["--model", "--new-limit"]):
                pid += 1
                with self.subTest(agent=agent, options=options):
                    self.process(pid, agent, argv=[agent, *options])
                    self.assertIsNone(self.find_typed(pid))

    def test_an_agent_that_hides_its_options_is_not_reopened(self):
        """Node writes a program's title over its arguments and pads it, as for pi installed by npm."""
        for pid, argv in enumerate((["pi", "", "", ""], ["claude", ""], ["codex"]), 10):
            with self.subTest(argv):
                self.process(pid, argv[0], argv=argv)
                expected = (pid, ["codex"]) if argv == ["codex"] else None
                self.assertEqual(self.find_typed(pid), expected)

    def test_the_options_of_an_agent_that_is_a_script_come_after_the_script(self):
        self.process(10, "node", argv=["node", "/usr/bin/codex", "--sandbox", "read-only"], children=[11])
        self.process(11, "codex", argv=["/opt/codex", "--sandbox", "read-only"])
        self.assertEqual(self.find_typed(10), (11, ["codex", "--sandbox", "read-only"]))
        self.process(20, "node", argv=["node", "/usr/bin/copilot", "--plan"])
        self.assertEqual(self.find_typed(20), (20, ["copilot", "--plan"]))

    def test_a_codex_profile_is_not_a_job(self):
        """-p asks other agents for one answer, and names Codex's configuration profile."""
        home, rollout = self.write_rollout(GROK_ID)
        environ = {"CODEX_HOME": str(home)}
        for pid, option in enumerate(("-p", "--profile"), 11):
            self.process(pid, "codex", argv=["codex", option, "work"], environ=environ, fds=[rollout])
            self.assertEqual(self.find_typed(pid), (pid, ["codex", option, "work", "resume", GROK_ID]))

    def test_a_job_with_a_live_file_is_not_resumed(self):
        home, rollout = self.write_rollout(GROK_ID)
        self.process(
            11, "codex", argv=["codex", "exec", "job"], environ={"CODEX_HOME": str(home)}, fds=[rollout]
        )
        self.assertIsNone(self.find_typed(11))

    def test_a_script_does_not_take_a_tool_session(self):
        self.process(10, "node", argv=["node", "/bin/copilot"], children=[11])
        self.process(
            11,
            "node",
            argv=["node", "/bin/copilot", "-p", "job"],
            fds=[f"/h/session-state/{COPILOT_ID}/inuse.11.hold"],
        )
        self.assertEqual(self.find_typed(10), (10, ["copilot"]))

    def test_a_terminal_without_an_agent_has_none(self):
        self.process(10, "foot", children=[11])
        self.process(11, "bash")
        self.assertIsNone(self.find_typed(10))

    def test_the_session_of_an_agent_run_as_a_tool_by_its_own_kind_is_left_out(self):
        self.process(10, "foot", children=[11])
        self.process(11, "agy", fds=[f"/a/antigravity-cli/presence/{AGY_ID}.lock"], children=[12])
        self.process(12, "agy", fds=[f"/a/antigravity-cli/presence/{CLAUDE_ID}.lock"])
        self.assertEqual(agents.live_session("agy", 10), AGY_ID)

    def test_two_sessions_open_in_one_process_are_ambiguous(self):
        self.process(10, "foot", children=[11])
        locks = [f"/a/antigravity-cli/presence/{name}.lock" for name in (AGY_ID, CLAUDE_ID)]
        self.process(11, "agy", fds=locks)
        self.assertEqual(agents.live_session("agy", 10), conversations.SEVERAL)

    def test_a_process_that_is_gone_has_no_session(self):
        """Between listing it and reading it, at any save."""
        for agent, finder in conversations.LIVE_FINDERS.items():
            with self.subTest(agent), mock.patch.object(agents.proc, "read_comm", return_value=agent):
                self.assertIsNone(finder(404))
        self.process(11, "agy")
        (self.proc / "11" / "fd" / "3").touch()
        self.assertIsNone(conversations.agy_session(11))

    def test_a_record_that_is_no_claude_session_is_ignored(self):
        records = self.home / "sessions"
        records.mkdir(parents=True)
        self.process(11, "claude", environ={"CLAUDE_CONFIG_DIR": str(self.home)})
        for text in ("[]", "{", "{}", json.dumps({"pid": 11, "sessionId": "../../x"})):
            with self.subTest(text):
                (records / "11.json").write_text(text)
                self.assertIsNone(conversations.claude_session(11))

    def test_codex_falls_back_to_the_one_rollout_it_has_open(self):
        codex_home, rollout = self.write_rollout(GROK_ID)
        self.process(10, "foot", children=[11])
        self.process(11, "codex", fds=[rollout], environ={"CODEX_HOME": str(codex_home)})
        self.assertEqual(agents.live_session("codex", 10), GROK_ID)

    def test_codex_leaves_out_its_subagent_threads(self):
        codex_home = self.home / ".codex"
        day = codex_home / "sessions" / "2026" / "12" / "20"
        day.mkdir(parents=True)
        main = day / f"rollout-2026-12-19T18-39-29-{GROK_ID}.jsonl"
        guardian = day / f"rollout-2026-12-20T14-48-33-{PI_ID}.jsonl"
        main.write_text(
            json.dumps({"type": "session_meta", "payload": {"id": GROK_ID, "source": "cli"}}) + "\n"
        )
        guardian.write_text(
            json.dumps(
                {
                    "type": "session_meta",
                    "payload": {
                        "id": PI_ID,
                        "parent_thread_id": GROK_ID,
                        "source": {"subagent": {"other": "guardian"}},
                    },
                }
            )
            + "\n"
        )
        locks = codex_home / "thread-writer-locks"
        self.process(10, "foot", children=[11])
        self.process(
            11,
            "codex",
            fds=[str(main), str(guardian), f"{locks}/{GROK_ID}.lock", f"{locks}/{PI_ID}.lock"],
            environ={"CODEX_HOME": str(codex_home)},
        )
        self.assertEqual(agents.live_session("codex", 10), GROK_ID)

    def test_a_deleted_codex_conversation_is_not_resumed(self):
        """The process keeps the file open, and the kernel adds " (deleted)" to its name."""
        home, rollout = self.write_rollout(GROK_ID)
        os.unlink(rollout)
        self.process(10, "foot", children=[11])
        self.process(11, "codex", fds=[f"{rollout} (deleted)"], environ={"CODEX_HOME": str(home)})
        self.assertIsNone(agents.live_session("codex", 10))

    def write_rollout(self, thread):
        home = self.home / ".codex"
        rollout = home / "sessions" / "2026" / "12" / "20" / f"rollout-2026-12-20T15-00-00-{thread}.jsonl"
        rollout.parent.mkdir(parents=True, exist_ok=True)
        rollout.touch()
        return home, str(rollout)

    def test_a_rollout_that_says_nothing_of_a_parent_is_the_users_own(self):
        path = self.home / "rollout.jsonl"
        self.home.mkdir()
        for text in ("", "[]\n", "{}\n", '{"payload": 1}\n', '{"payload": {"source": "cli"}}\n'):
            with self.subTest(text):
                path.write_text(text)
                self.assertTrue(conversations.is_users_thread(str(path)))

    def test_pi_in_a_directory_without_sessions_has_none(self):
        self.pi_setup(11, 405).rmdir()
        self.assertIsNone(conversations.pi_session(11))

    def test_pi_without_a_runtime_directory_has_no_record(self):
        with mock.patch.dict(agents.os.environ):
            agents.os.environ.pop("XDG_RUNTIME_DIR", None)
            self.assertIsNone(conversations.read_pi_record(11))

    def pi_setup(self, pid, started_seconds):
        cwd = Path(self.root.name) / "work"
        cwd.mkdir(exist_ok=True)
        folder = self.home / "agent" / "sessions" / ("--" + str(cwd).strip("/").replace("/", "-") + "--")
        folder.mkdir(parents=True, exist_ok=True)
        (self.proc).mkdir(parents=True, exist_ok=True)
        (self.proc / "stat").write_text("cpu 0\nbtime 1000000000\n")
        self.process(
            pid,
            "pi",
            environ={"PI_CODING_AGENT_DIR": str(self.home / "agent")},
            cwd=str(cwd),
            started_ticks=started_seconds * os.sysconf("SC_CLK_TCK"),
        )
        return folder

    def record(self, pid, session, when):
        runtime = Path(self.root.name) / "run"
        records = runtime / "omarchy-last-session" / "pi"
        records.mkdir(parents=True, exist_ok=True)
        (records / str(pid)).write_text(session)
        os.utime(records / str(pid), (when, when))
        return runtime

    def test_pi_record_tells_apart_two_windows_started_together(self):
        # Two pi processes in one directory in the same second, each with a session file
        # created then: timing alone cannot pair them, the extension's record can.
        folder = self.pi_setup(11, 405)
        self.pi_setup(12, 405)
        for session in (PI_ID, CLAUDE_ID):
            path = folder / f"2001-09-09T01-53-26-000Z_{session}.jsonl"
            path.touch()
            os.utime(path, (1000000500, 1000000500))
        self.process(10, "foot", children=[11])
        runtime = self.record(11, CLAUDE_ID, 1000000406)
        with mock.patch.dict(agents.os.environ, {"XDG_RUNTIME_DIR": str(runtime)}):
            self.assertEqual(agents.live_session("pi", 10), CLAUDE_ID)
            # A recorded session with nothing sent yet has no file: open fresh, do not guess.
            self.record(11, GROK_ID, 1000000406)
            self.assertEqual(agents.live_session("pi", 10), conversations.EMPTY)
            # A record older than the process is an earlier process's with the same pid.
            self.record(11, CLAUDE_ID, 1000000100)
            self.assertIsNone(conversations.read_pi_record(11))
            # One that is not text, or not a file, is ignored and does not stop the save.
            record = runtime / "omarchy-last-session" / "pi" / "11"
            record.write_bytes(b"\xff\xfe")
            self.assertIsNone(conversations.read_pi_record(11))
            record.unlink()
            os.mkfifo(record)
            self.assertIsNone(conversations.read_pi_record(11))
        with mock.patch.dict(agents.os.environ, {"XDG_RUNTIME_DIR": str(Path(self.root.name) / "none")}):
            self.assertEqual(agents.live_session("pi", 10), conversations.SEVERAL)

    def test_pi_without_its_extension_is_given_no_conversation_of_another(self):
        """One pi was open with nothing sent while a second one in its directory was used and quit."""
        folder = self.pi_setup(11, 405)
        (folder / "notes.txt").touch()
        path = folder / f"2001-09-09T01-40-00-000Z_{PI_ID}.jsonl"
        path.touch()
        with mock.patch.dict(agents.os.environ, {"XDG_RUNTIME_DIR": str(Path(self.root.name) / "none")}):
            os.utime(path, (1000000300, 1000000300))
            self.assertIsNone(conversations.pi_session(11))
            os.utime(path, (1000000500, 1000000500))
            self.assertEqual(conversations.pi_session(11), conversations.SEVERAL)
            (self.proc / "11" / "cmdline").write_bytes(f"pi\0--session\0{PI_ID}\0".encode())
            self.assertIsNone(conversations.pi_session(11))
            (folder / f"2001-09-09T01-53-26-000Z_{GROK_ID}.jsonl").symlink_to("gone")
            self.assertIsNone(conversations.pi_session(11))

    def test_pi_keeps_its_sessions_where_it_is_told(self):
        self.pi_setup(11, 405)
        cwd = Path(self.root.name) / "work"
        folders = ("mine", f"agent2/sessions/--{str(cwd).strip('/').replace('/', '-')}--")
        for number, option in enumerate(("--session-dir", "--agent-dir")):
            (cwd / folders[number]).mkdir(parents=True)
            (cwd / folders[number] / f"2001-09-09T01-53-26-000Z_{PI_ID}.jsonl").touch()
            argv = ["pi", option, folders[number].split("/")[0]]
            self.process(12 + number, "pi", argv=argv, cwd=str(cwd), started_ticks=405)
            runtime = self.record(12 + number, PI_ID, 2000000000)
            with self.subTest(option), mock.patch.dict(agents.os.environ, {"XDG_RUNTIME_DIR": str(runtime)}):
                self.assertEqual(conversations.pi_session(12 + number), PI_ID)
