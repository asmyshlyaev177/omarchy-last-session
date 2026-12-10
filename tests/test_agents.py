import shlex
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from omarchy_last_session import agents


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
        original = shlex.split(command)
        self.assertEqual(
            shlex.split(restored),
            original[:-2]
            + [
                agents.NATIVE_CODEX,
                "--approve-for-me",
                "resume",
                "--last",
            ],
        )
        self.assertEqual(agents.resume_command(restored), restored)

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
        thread = "01a25dd1-2d22-7302-8e25-0d4472b37ae5"
        other = "01a25dd1-3006-7533-828a-838f4d673dd2"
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
