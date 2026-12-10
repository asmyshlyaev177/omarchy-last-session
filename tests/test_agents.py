import shlex
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from omarchy_last_session import agents, relaunch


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
        with mock.patch.object(agents, "codex_thread", return_value="specific-id"):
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

    def test_harness_without_omarchy_resume_support_keeps_original_command(self):
        command = self.terminal("grok")
        self.assertEqual(agents.resume_command(command), command)

    def test_codex_writer_lock_is_used_only_when_the_thread_is_unambiguous(self):
        thread = "12345678-1234-7123-8123-123456789abc"
        other = "87654321-4321-7321-8321-cba987654321"
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(agents.proc, "PROC_ROOT", directory),
            mock.patch.object(agents.proc, "list_children", return_value=[42]),
            mock.patch.object(agents.proc, "read_comm", return_value="codex"),
        ):
            descriptors = Path(directory) / "42" / "fd"
            descriptors.mkdir(parents=True)
            (descriptors / "3").symlink_to(f"/account/thread-writer-locks/{thread}.lock")
            (descriptors / "4").symlink_to(f"/unrelated/{other}.lock")
            self.assertEqual(agents.codex_thread(1), thread)
            (descriptors / "5").symlink_to(f"/account/thread-writer-locks/{other}.lock")
            self.assertIsNone(agents.codex_thread(1))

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
                mock.patch.object(agents, "codex_thread", return_value=None),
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
