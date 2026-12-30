import json
import os
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from omarchy_last_session import agents, conversations, relaunch


class AgentResume(unittest.TestCase):
    def terminal(self, *args):
        return shlex.join(
            [
                "/usr/bin/foot",
                "--working-directory=/a project",
                "--app-id=org.omarchy.agent",
                "-e",
                "sh",
                "-c",
                agents.TITLE_SCRIPT,
                "_",
                "agent",
                *args,
            ]
        )

    def test_saved_codex_launch_uses_selected_account_and_resume_without_wrapper(self):
        command = self.terminal(
            "env",
            "-u",
            "CODEX_HOME",
            "OMARCHY_AGENT_CODEX_HOME=",
            "codex",
            "--approve-for-me",
        )
        with mock.patch.object(agents.os, "access", return_value=True):
            restored = agents.resume_command(command)
            self.assertEqual(agents.resume_command(restored), restored)
        original = shlex.split(command)
        self.assertEqual(
            shlex.split(restored),
            original[:-2]
            + [
                agents.NATIVE_CODEX,
                "--approve-for-me",
                "resume",
            ],
        )
        with mock.patch.object(agents.os, "access", return_value=False):
            self.assertEqual(
                shlex.split(agents.resume_command(restored)),
                original[:-2] + ["codex", "--approve-for-me", "resume"],
            )

    def test_exact_codex_session_is_preferred(self):
        command = self.terminal("codex", "--approve-for-me", "resume", "--last")
        with mock.patch.object(agents, "live_session", return_value="specific-id"):
            restored = agents.resume_command(command, pid=42)
        self.assertEqual(shlex.split(restored)[-2:], ["resume", "specific-id"])

    def test_omarchy_preserves_explicit_session_and_removes_startup_prompt(self):
        command = self.terminal("opencode", "--auto", "--session", "session-id", "--prompt", "initial")
        self.assertEqual(
            shlex.split(agents.resume_command(command))[-6:],
            [
                "omarchy-agent",
                "--inline",
                "--agent",
                "opencode",
                "--session",
                "session-id",
            ],
        )

    def test_grok_without_a_known_session_keeps_original_command(self):
        command = self.terminal("grok")
        self.assertEqual(agents.resume_command(command), command)

    def test_a_one_shot_job_does_not_survive_either_wrapper_pass(self):
        for args in (
            ("copilot", "--allow-all", "-p", "sample"),
            ("copilot", "--prompt=sample"),
            ("grok", "sample"),
            ("codex", "exec", "sample"),
            ("claude", "--", "sample"),
        ):
            with (
                self.subTest(args=args),
                mock.patch.object(agents, "live_session", return_value=None),
                mock.patch.object(agents.proc, "is_host_process", return_value=True),
                mock.patch.object(relaunch, "is_replayable", return_value=True),
                mock.patch.object(
                    relaunch, "read_relaunch_argv", return_value=shlex.split(self.terminal(*args))
                ),
            ):
                for cls in ("org.omarchy.agent", "work.agent"):
                    saved = relaunch.build_relaunch_command({"class": cls, "pid": 42})
                    self.assertNotIn("sample", saved)
                    self.assertNotIn("sample", agents.resume_command(saved))

    def test_a_starting_prompt_is_not_given_again_without_a_session(self):
        for args, kept in (
            (("grok", "--permission-mode", "bypassPermissions", "--", "job"), 3),
            (("copilot", "--allow-all", "--interactive", "job"), 2),
        ):
            with self.subTest(args[0]):
                self.assertEqual(agents.resume_command(self.terminal(*args)), self.terminal(*args[:kept]))

    def test_an_agent_that_cannot_resume_reopens_without_its_starting_prompt(self):
        pipe = 'printf "%s\\n" "$1" | exec "$0" --dangerously-allow-all'
        for agent, args in (
            ("amp", ("bash", "-c", pipe, "amp", "job")),
            ("crush", ("crush", "run", "job")),
            ("cursor-agent", ("cursor-agent", "--yolo", "--trust", "agent", "--", "job")),
            ("devin", ("devin", "--permission-mode", "dangerous", "--", "job")),
            ("hermes", ("env", "-u", "HERMES_SESSION_SOURCE", "hermes", "chat", "--tui", "--query=job")),
            ("kimi", ("kimi", "--prompt", "job")),
            ("mcode", ("mcode", "--", "job")),
            ("muse", ("muse", "--approval-mode", "never", "--", "job")),
            ("omp", ("omp", "--auto-approve", "--", "job")),
            ("openclaw", ("omarchy-launch-openclaw", "--tui", "--message", "job")),
            ("ori", ("ori", "code", "--interactive", "--prompt", "job")),
            ("qwen", ("qwen", "--yolo", "--prompt-interactive=job")),
        ):
            with self.subTest(agent):
                saved = shlex.split(agents.resume_command(self.terminal(*args)))
                self.assertEqual(saved[-4:], ["omarchy-agent", "--inline", "--agent", agent])
                self.assertNotIn("job", " ".join(saved))

    def test_a_prompt_the_launcher_kept_for_itself_is_not_given_again(self):
        """It runs itself in a terminal, prompt and all, for a local model that is not running."""
        for model in ((), ("--local-model", "qwen")):
            launcher = ("omarchy-agent", "--inline", *model)
            for session in (None, GROK_ID):
                with (
                    self.subTest(model=model, session=session),
                    mock.patch.object(agents, "live_session") as live,
                ):
                    live.side_effect = lambda agent, pid, found=session: found if agent == "pi" else None
                    saved = agents.resume_command(self.terminal(*launcher, "--prompt", "job"), pid=42)
                    resumed = ("--session", session) if session else ()
                    self.assertEqual(saved, self.terminal(*launcher, *resumed))

    def test_a_session_given_by_the_short_option_is_kept(self):
        for agent, resume in (("grok", ["--resume", GROK_ID]), ("copilot", [f"--resume={GROK_ID}"])):
            with self.subTest(agent):
                saved = agents.resume_command(self.terminal(agent, "-r", GROK_ID))
                self.assertEqual(shlex.split(saved)[-len(resume) - 1 :], [agent, *resume])

    def test_an_agent_that_cannot_resume_and_got_no_prompt_keeps_its_command(self):
        for args in (("crush", "--yolo"), ("kimi", "--yolo"), ("bash", "-c", "exec btop", "btop")):
            with self.subTest(args[0]):
                self.assertEqual(agents.resume_command(self.terminal(*args)), self.terminal(*args))

    def test_grok_resumes_its_live_session_and_keeps_its_account(self):
        command = self.terminal(
            "env",
            "-u",
            "GROK_HOME",
            "OMARCHY_AGENT_GROK_HOME=",
            "grok",
            "--permission-mode",
            "bypassPermissions",
            "--",
            "initial",
        )
        with mock.patch.object(agents, "live_session", return_value=GROK_ID):
            saved = agents.resume_command(command, pid=42)
        original = shlex.split(command)
        self.assertEqual(shlex.split(saved), original[:-2] + ["--resume", GROK_ID])
        # Restore passes the saved command through again, without a pid.
        self.assertEqual(agents.resume_command(saved), saved)

    def test_grok_replaces_an_older_session_choice(self):
        command = self.terminal("grok", "--permission-mode", "bypassPermissions", "--resume", "old-id", "-c")
        with mock.patch.object(agents, "live_session", return_value=GROK_ID):
            saved = agents.resume_command(command, pid=42)
        self.assertEqual(
            shlex.split(saved)[-5:], ["grok", "--permission-mode", "bypassPermissions", "--resume", GROK_ID]
        )

    def test_copilot_resumes_with_an_attached_value(self):
        command = self.terminal("copilot", "--allow-all", "--interactive", "seed prompt")
        with mock.patch.object(agents, "live_session", return_value=COPILOT_ID):
            saved = agents.resume_command(command, pid=42)
        self.assertEqual(shlex.split(saved)[-3:], ["copilot", "--allow-all", f"--resume={COPILOT_ID}"])
        self.assertEqual(agents.resume_command(saved), saved)

    def test_local_model_pi_reopens_through_the_launcher_that_starts_the_model(self):
        command = self.terminal(
            "pi",
            "--extension",
            "/overlays/pi-model.ts",
            "--provider",
            "omarchy-local",
            "--model",
            "model-recipe",
        )
        with mock.patch.object(agents, "live_session", return_value=PI_ID):
            saved = agents.resume_command(command, pid=42)
        self.assertEqual(
            shlex.split(saved)[-6:],
            ["omarchy-agent", "--inline", "--local-model", "model-recipe", "--session", PI_ID],
        )
        self.assertEqual(agents.resume_command(saved), saved)
        with mock.patch.object(agents, "live_session", return_value=None):
            self.assertEqual(
                shlex.split(agents.resume_command(command, pid=42))[-4:],
                ["omarchy-agent", "--inline", "--local-model", "model-recipe"],
            )

    def test_pi_on_another_provider_keeps_its_model_options(self):
        command = self.terminal(
            "pi", "--extension", "/x.ts", "--provider", "omarchy-host", "--model", "m", "prompt"
        )
        with mock.patch.object(agents, "live_session", return_value=PI_ID):
            saved = agents.resume_command(command, pid=42)
        self.assertEqual(
            shlex.split(saved)[-9:],
            ["pi", "--extension", "/x.ts", "--provider", "omarchy-host", "--model", "m", "--session", PI_ID],
        )
        only_model = self.terminal("pi", "--model", "m", "prompt")
        self.assertEqual(shlex.split(agents.resume_command(only_model))[-3:], ["pi", "--model", "m"])

    def test_live_claude_session_is_recorded_for_a_fresh_window(self):
        command = self.terminal(
            "env",
            "-u",
            "CLAUDE_CONFIG_DIR",
            "OMARCHY_AGENT_CLAUDE_HOME=",
            "claude",
            "--permission-mode",
            "auto",
        )
        with mock.patch.object(agents, "live_session", return_value=CLAUDE_ID):
            saved = agents.resume_command(command, pid=42)
        self.assertEqual(
            shlex.split(saved)[-7:],
            ["omarchy-agent", "--inline", "--agent", "claude", "--session", CLAUDE_ID, "--account-home="],
        )

    def test_a_restored_window_saves_the_session_it_moved_to(self):
        command = self.terminal("omarchy-agent", "--inline", "--agent", "claude", "--session", "old-id")
        with mock.patch.object(agents, "live_session", return_value=CLAUDE_ID):
            saved = agents.resume_command(command, pid=42)
        self.assertEqual(
            shlex.split(saved)[-6:],
            ["omarchy-agent", "--inline", "--agent", "claude", "--session", CLAUDE_ID],
        )
        with mock.patch.object(agents, "live_session", return_value=None):
            self.assertNotIn("old-id", agents.resume_command(command, pid=42))

    def test_the_launcher_is_given_no_session_it_refuses(self):
        """It exits when it gets one for Grok or Copilot, and the window would close."""
        for agent in ("grok", "copilot"):
            command = self.terminal("omarchy-agent", "--inline", "--agent", agent)
            with self.subTest(agent), mock.patch.object(agents, "live_session", return_value=GROK_ID):
                self.assertEqual(agents.resume_command(command, pid=42), command)

    def test_an_optional_value_that_is_not_there_drops_nothing_else(self):
        self.assertEqual(
            agents.drop_options(["--resume", "--yolo", "--resume"], {"--resume": "?"}), ["--yolo"]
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
            self.assertIsNone(agents.live_session("codex", 1))

    def test_legacy_resume_last_opens_the_picker_instead_of_a_shared_thread(self):
        command = self.terminal("codex", "--approve-for-me", "resume", "--last")
        self.assertEqual(
            shlex.split(agents.resume_command(command))[-3:], ["codex", "--approve-for-me", "resume"]
        )

    def test_two_terminal_titles_select_their_own_threads_in_the_same_account(self):
        first = "11111111-2222-7333-8444-555555555555"
        second = "66666666-7777-7888-8999-aaaaaaaaaaaa"
        command = self.terminal("codex", "--approve-for-me", "resume", "--last")
        with tempfile.TemporaryDirectory() as directory:
            rollouts = Path(directory) / "sessions" / "2026" / "12" / "10"
            rollouts.mkdir(parents=True)
            for thread in (first, second):
                (rollouts / f"rollout-2026-12-10T00-00-00-{thread}.jsonl").touch()
            with (
                mock.patch.object(agents.proc, "find_descendant", return_value=42),
                mock.patch.object(agents.proc, "read_environ", return_value={"CODEX_HOME": directory}),
                mock.patch.object(agents, "live_session", return_value=None),
                mock.patch.object(relaunch.proc, "is_host_process", return_value=True),
                mock.patch.object(relaunch, "read_relaunch_argv", return_value=shlex.split(command)),
                mock.patch.object(relaunch, "is_replayable", return_value=True),
            ):
                for pid, thread in enumerate((first, second), 10):
                    with self.subTest(pid=pid):
                        title = f"project · {thread[:29]}..."
                        client = {"pid": pid, "class": "org.omarchy.agent", "title": title}
                        saved = relaunch.build_relaunch_command(client)
                        self.assertEqual(shlex.split(saved)[-1], thread)
                (rollouts / f"rollout-2026-12-10T00-00-00-{first[:29]}bbbbbbb.jsonl").touch()
                title = f"project · {first[:29]}..."
                self.assertEqual(shlex.split(agents.resume_command(command, 10, title))[-1], "resume")

    def test_legacy_generic_continue_no_longer_guesses_the_latest(self):
        command = self.terminal("omarchy-agent", "--inline", "--agent", "opencode", "--continue")
        self.assertEqual(
            shlex.split(agents.resume_command(command))[-4:],
            ["omarchy-agent", "--inline", "--agent", "opencode"],
        )


GROK_ID = "11111111-1111-7111-8111-111111111111"
COPILOT_ID = "55555555-5555-4555-8555-555555555555"
PI_ID = "22222222-2222-7222-8222-222222222222"
CLAUDE_ID = "33333333-3333-4333-8333-333333333333"
AGY_ID = "44444444-4444-4444-8444-444444444444"


class LiveSessions(unittest.TestCase):
    """The session each harness has open, read from /proc and its own state files."""

    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.proc = Path(self.root.name) / "proc"
        self.home = Path(self.root.name) / "home"
        for patch in (
            mock.patch.dict(os.environ, {"HOME": str(self.home), "CODEX_HOME": str(self.home / ".codex")}),
            mock.patch.object(agents.proc, "PROC_ROOT", str(self.proc)),
            mock.patch.object(agents.proc, "is_host_process", return_value=True),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def process(self, pid, comm, fds=(), environ=None, children=(), cwd=None, started_ticks=0, argv=()):
        directory = self.proc / str(pid)
        (directory / "fd").mkdir(parents=True)
        (directory / "cmdline").write_bytes(b"".join(arg.encode() + b"\0" for arg in argv))
        (directory / "comm").write_text(comm + "\n")
        (directory / "environ").write_bytes(
            b"\0".join(f"{k}={v}".encode() for k, v in (environ or {}).items())
        )
        (directory / "task" / str(pid)).mkdir(parents=True)
        (directory / "task" / str(pid) / "children").write_text(" ".join(map(str, children)))
        (directory / "stat").write_text(f"{pid} ({comm}) S " + " ".join(["0"] * 18) + f" {started_ticks} 0\n")
        if cwd:
            (directory / "cwd").symlink_to(cwd)
        for number, target in enumerate(fds, 3):
            (directory / "fd" / str(number)).symlink_to(target)

    def test_claude_reads_its_process_record(self):
        claude_home = self.home / ".claude"
        (claude_home / "sessions").mkdir(parents=True)
        (claude_home / "sessions" / "11.json").write_text(json.dumps({"pid": 11, "sessionId": CLAUDE_ID}))
        self.process(10, "foot", children=[11])
        self.process(11, "claude", environ={"CLAUDE_CONFIG_DIR": str(claude_home)})
        # It has an ID before the first message, and `claude --resume` fails without a transcript.
        self.assertIsNone(agents.live_session("claude", 10))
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
        self.process(11, "MainThread", fds=[f"/h/.copilot/session-state/{COPILOT_ID}/inuse.11.hold"])
        self.assertEqual(agents.live_session("copilot", 10), COPILOT_ID)
        self.process(20, "foot", children=[21])
        self.process(21, "MainThread", fds=[f"/h/.copilot/session-state/{COPILOT_ID}/inuse.99.hold"])
        self.assertIsNone(agents.live_session("copilot", 20))

    def test_an_agent_started_by_hand_is_found_below_the_terminals_shell(self):
        self.process(10, "foot", children=[11])
        self.process(11, "bash", children=[12])
        self.process(12, "agy", fds=[f"/a/antigravity-cli/presence/{AGY_ID}.lock"], children=[13])
        # One it runs as a tool is not what the terminal shows.
        self.process(13, "MainThread", fds=[f"/h/.copilot/session-state/{COPILOT_ID}/inuse.13.hold"])
        self.assertEqual(agents.find_in_terminal(10), (12, ["agy", "--conversation", AGY_ID]))

    def test_the_session_of_an_agents_tool_is_not_taken_for_its_own(self):
        """OpenCode's own session cannot be read, and the one it ran as a tool can."""
        self.process(10, "foot", children=[11])
        self.process(11, "bash", children=[12])
        self.process(12, "opencode", argv=["opencode"], children=[13])
        self.process(13, "agy", fds=[f"/a/antigravity-cli/presence/{AGY_ID}.lock"], argv=["agy"])
        self.assertEqual(agents.find_in_terminal(10), (12, ["opencode"]))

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
                self.assertEqual(agents.find_in_terminal(pid), expected)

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
        self.assertEqual(agents.find_in_terminal(10), (11, ["codex", "resume", GROK_ID]))
        self.process(31, "codex", environ=environ, argv=["codex", "resume", GROK_ID])
        self.assertIsNone(agents.live_session("codex", 10))
        self.assertEqual(agents.find_in_terminal(10), (11, ["codex"]))

    def test_a_launchers_child_has_the_session(self):
        """Codex installed by npm: node runs its launcher, which runs the binary."""
        home, rollout = self.write_rollout(GROK_ID)
        self.process(10, "foot", children=[11])
        self.process(11, "node", argv=["node", "/usr/bin/codex"], children=[12])
        self.process(12, "codex", fds=[rollout], environ={"CODEX_HOME": str(home)}, argv=["codex"])
        self.assertEqual(agents.find_in_terminal(10), (11, ["codex", "resume", GROK_ID]))

    def test_an_agent_that_is_a_script_is_not_taken_for_the_other_kind_it_runs(self):
        self.process(10, "foot", children=[11])
        self.process(11, "node", argv=["node", "/usr/bin/copilot"], children=[12])
        self.process(12, "agy", fds=[f"/a/antigravity-cli/presence/{AGY_ID}.lock"], argv=["agy"])
        self.assertEqual(agents.find_in_terminal(10), (11, ["copilot"]))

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
        self.assertIsNone(agents.live_session("codex", 10))
        self.assertEqual(agents.find_in_terminal(10), (12, ["codex"]))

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
                self.assertEqual(agents.find_in_terminal(pid), (pid + 2, [name]))

    def test_an_agent_given_a_job_is_not_run_again(self):
        for number, argv in enumerate(
            (["codex", "exec", "tidy up"], ["claude", "-p", "tidy"], ["vim", "pi"]), 1
        ):
            with self.subTest(argv):
                self.process(number * 100, "foot", children=[number * 100 + 1])
                self.process(number * 100 + 1, "agent", argv=argv)
                self.assertIsNone(agents.find_in_terminal(number * 100))

    def test_a_typed_session_option_is_kept_without_the_prompt(self):
        for pid, name in enumerate(("opencode", "kilo"), 10):
            self.process(pid, name, argv=[name, "--session", "ses_123", "--prompt", "job"])
            self.assertEqual(agents.find_in_terminal(pid), (pid, [name, "--session", "ses_123"]))
            self.assertIsNone(agents.explicit_session(name, ["--session", "../other"]))

    def test_a_typed_agent_keeps_its_account(self):
        """Omarchy's own `codex` and `claude` set the directory of the account chosen in its menu."""
        self.process(10, "foot", children=[11])
        self.process(11, "bash", children=[12], argv=["bash"])
        self.process(12, "codex", argv=["codex"], environ={"CODEX_HOME": "/other account"})
        with mock.patch.object(relaunch, "is_runnable", return_value=True):
            saved = shlex.split(relaunch.build_terminal_command(10, "foot"))
        self.assertEqual(saved[-4:], ["bash", "env", "CODEX_HOME=/other account", "codex"])

    def test_an_agent_on_the_account_of_the_login_names_none(self):
        for pid, environ in ((11, {}), (12, {"CODEX_HOME": str(self.home / ".codex") + "/"})):
            self.process(pid, "codex", argv=["codex"], environ=environ)
            self.assertEqual(agents.pin_account("codex", pid), [])

    def test_a_codex_profile_is_not_a_job(self):
        """-p asks other agents for one answer, and names Codex's configuration profile."""
        home, rollout = self.write_rollout(GROK_ID)
        environ = {"CODEX_HOME": str(home)}
        for pid, option in enumerate(("-p", "--profile"), 11):
            self.process(pid, "codex", argv=["codex", option, "work"], environ=environ, fds=[rollout])
            self.assertEqual(agents.find_in_terminal(pid), (pid, ["codex", "resume", GROK_ID]))

    def test_a_job_with_a_live_file_is_not_resumed(self):
        home, rollout = self.write_rollout(GROK_ID)
        self.process(
            11, "codex", argv=["codex", "exec", "job"], environ={"CODEX_HOME": str(home)}, fds=[rollout]
        )
        self.assertIsNone(agents.find_in_terminal(11))

    def test_a_script_does_not_take_a_tool_session(self):
        self.process(10, "node", argv=["node", "/bin/copilot"], children=[11])
        self.process(
            11,
            "node",
            argv=["node", "/bin/copilot", "-p", "job"],
            fds=[f"/h/session-state/{COPILOT_ID}/inuse.11.hold"],
        )
        self.assertEqual(agents.find_in_terminal(10), (10, ["copilot"]))

    def test_a_terminal_without_an_agent_has_none(self):
        self.process(10, "foot", children=[11])
        self.process(11, "bash")
        self.assertIsNone(agents.find_in_terminal(10))

    def test_the_session_of_an_agent_run_as_a_tool_by_its_own_kind_is_left_out(self):
        self.process(10, "foot", children=[11])
        self.process(11, "agy", fds=[f"/a/antigravity-cli/presence/{AGY_ID}.lock"], children=[12])
        self.process(12, "agy", fds=[f"/a/antigravity-cli/presence/{CLAUDE_ID}.lock"])
        self.assertEqual(agents.live_session("agy", 10), AGY_ID)

    def test_two_sessions_open_in_one_process_are_ambiguous(self):
        self.process(10, "foot", children=[11])
        locks = [f"/a/antigravity-cli/presence/{name}.lock" for name in (AGY_ID, CLAUDE_ID)]
        self.process(11, "agy", fds=locks)
        self.assertIsNone(agents.live_session("agy", 10))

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

    def test_pi_picks_the_session_file_it_created(self):
        folder = self.pi_setup(11, 405)
        self.process(10, "foot", children=[11])
        older = folder / f"2001-09-09T01-40-00-000Z_{CLAUDE_ID}.jsonl"
        # Started 405 s after boot, at 2001-09-09T01:53:25Z.
        own = folder / f"2001-09-09T01-53-26-000Z_{PI_ID}.jsonl"
        for path, modified in ((older, 1000000600), (own, 1000000500)):
            path.touch()
            os.utime(path, (modified, modified))
        self.assertEqual(agents.live_session("pi", 10), PI_ID)
        own.unlink()
        os.utime(older, (1000000300, 1000000300))
        # A file last written before the process started is never its session.
        self.assertIsNone(agents.live_session("pi", 10))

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

    def test_pi_resuming_an_older_session_has_the_one_it_wrote_last(self):
        folder = self.pi_setup(11, 405)
        self.process(10, "foot", children=[11])
        (folder / "notes.txt").touch()
        # No such month: reading it as a date stopped every save.
        (folder / f"2001-13-09T01-53-26-000Z_{GROK_ID}.jsonl").touch()
        # Deleted between listing it and reading it.
        (folder / f"2001-09-09T01-53-26-000Z_{GROK_ID}.jsonl").symlink_to("gone")
        self.assertIsNone(agents.live_session("pi", 10))
        for session, modified in ((CLAUDE_ID, 1000000450), (PI_ID, 1000000500)):
            path = folder / f"2001-09-09T01-40-00-000Z_{session}.jsonl"
            path.touch()
            os.utime(path, (modified, modified))
        self.assertEqual(agents.live_session("pi", 10), PI_ID)
        # Another pi in the directory may have written it: both came back with one conversation.
        self.pi_setup(12, 405)
        self.assertIsNone(agents.live_session("pi", 10))

    def test_staggered_pi_processes_do_not_share_the_only_new_file(self):
        folder = self.pi_setup(11, 405)
        self.pi_setup(12, 605)
        (folder / f"2001-09-09T01-57-00-000Z_{PI_ID}.jsonl").touch()
        for pid in (11, 12):
            self.assertIsNone(conversations.pi_session(pid))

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
            self.assertIsNone(agents.live_session("pi", 10))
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
            self.assertIsNone(agents.live_session("pi", 10))
