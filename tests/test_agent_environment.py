import os
import shlex
from unittest import mock

from omarchy_last_session import agent_environment, agents, hypr, relaunch
from tests.helpers import FakeProcCase, pretend_runnable

HYPRLAND = 2
SESSION = "11111111-1111-7111-8111-111111111111"


class AgentSettings(FakeProcCase):
    """An agent reads its settings, permissions included, where its environment says. One started with
    COPILOT_HOME came back on the login's settings (marketplace review of 34a1564)."""

    def setUp(self):
        super().setUp()
        self.login = {"HOME": str(self.home), "XDG_CONFIG_HOME": f"{self.home}/.config", "LANG": "C.UTF-8"}
        self.other = f"{self.root.name}/other settings"
        os.makedirs(self.other)
        self.process(HYPRLAND, "Hyprland", environ=self.login)
        for patch in (
            mock.patch.dict(os.environ, self.login, clear=True),
            mock.patch.object(hypr, "read_compositor_pid", return_value=HYPRLAND),
            # The test's own directories are in /tmp.
            mock.patch.object(agent_environment, "PER_BOOT", ("/run/",)),
            pretend_runnable(),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def reopen_typed(self, argv, environ, pid=10):
        """What a terminal runs again for an agent typed in it, or None for its prompt alone."""
        self.process(pid, "foot", children=[pid + 1], environ=self.login)
        self.process(pid + 1, "bash", children=[pid + 2], argv=["bash"], environ=self.login)
        self.process(pid + 2, argv[0], argv=argv, environ=environ)
        saved = shlex.split(relaunch.build_terminal_command(pid, "foot"))
        return saved[saved.index(relaunch.THEN_PROMPT) + 2 :] if relaunch.THEN_PROMPT in saved else None

    def reopen_window(self, command, argv, environ, pid=10):
        """The same for a window Omarchy opened, which runs command, and the agent that is argv."""
        window = ["foot", "--app-id=org.omarchy.agent", "-e", "sh", "-c", agents.TITLE_SCRIPT, "_", "agent"]
        self.process(pid, "foot", children=[pid + 1], argv=[*window, *command], environ=self.login)
        self.process(pid + 1, argv[0], argv=argv, environ=environ)
        saved = relaunch.build_relaunch_command({"class": "org.omarchy.agent", "pid": pid, "title": ""})
        return None if saved is None else shlex.split(saved)[len(window) :]

    def test_the_logins_settings_are_not_repeated(self):
        for pid, agent in enumerate(sorted(agents.RESUMABLE), 1):
            with self.subTest(agent):
                environ = {**self.login, "TERM": "foot", "EDITOR": "nvim"}
                self.assertEqual(self.reopen_typed([agent], environ, pid * 10), [agent])

    def test_a_typed_agent_keeps_the_directory_of_its_settings(self):
        for pid, (agent, variable) in enumerate(
            (
                ("agy", "HOME"),
                ("claude", "CLAUDE_CONFIG_DIR"),
                ("codex", "CODEX_HOME"),
                ("copilot", "COPILOT_HOME"),
                ("grok", "GROK_HOME"),
                ("kilo", "KILO_CONFIG_DIR"),
                ("kilo", "XDG_CONFIG_HOME"),
                ("opencode", "OPENCODE_CONFIG_DIR"),
                ("pi", "PI_CODING_AGENT_DIR"),
            ),
            1,
        ):
            with self.subTest(variable):
                saved = self.reopen_typed([agent], {**self.login, variable: self.other}, pid * 10)
                self.assertEqual(saved, ["env", f"{variable}={self.other}", agent])

    def test_a_limit_or_permission_in_a_variable_is_kept(self):
        for pid, (agent, setting) in enumerate(
            (
                ("copilot", "COPILOT_ALLOW_PROCESS_SPAWN=0"),
                ("grok", "GROK_SANDBOX=strict"),
                ("grok", "GROK_AUTO_PERMISSION_MODE=0"),
                ("opencode", "OPENCODE_DISABLE_PROJECT_CONFIG=true"),
                ("claude", "CLAUDE_CODE_SAFE_MODE=1"),
                # Omarchy's wrapper would choose the account selected at the time.
                ("claude", "OMARCHY_AGENT_CLAUDE_HOME="),
            ),
            1,
        ):
            with self.subTest(setting):
                name, value = setting.split("=")
                saved = self.reopen_typed([agent], {**self.login, name: value}, pid * 10)
                self.assertEqual(saved, ["env", setting, agent])

    def test_a_setting_the_login_has_and_the_agent_had_not_is_taken_away(self):
        self.login["COPILOT_HOME"] = self.other
        (self.proc / str(HYPRLAND) / "environ").write_bytes(
            b"\0".join(f"{k}={v}".encode() for k, v in self.login.items())
        )
        environ = {k: v for k, v in self.login.items() if k != "COPILOT_HOME"}
        self.assertEqual(self.reopen_typed(["copilot"], environ), ["env", "-u", "COPILOT_HOME", "copilot"])
        # Saved from a terminal that has the agent's settings, it is still the login that reopens it.
        with mock.patch.dict(os.environ, environ, clear=True):
            self.assertEqual(
                self.reopen_typed(["copilot"], self.login, 20)[1:], [f"COPILOT_HOME={self.other}", "copilot"]
            )

    def test_an_agent_whose_settings_cannot_be_kept_is_not_reopened(self):
        gone = f"{self.other}/gone"
        for pid, (agent, name, value) in enumerate(
            (
                ("copilot", "COPILOT_HOME", gone),
                ("copilot", "COPILOT_HOME", "settings"),
                ("copilot", "COPILOT_HOME", "/run"),
                ("copilot", "COPILOT_HOME", "/run/user"),
                ("opencode", "OPENCODE_CONFIG", "opencode.json"),
                ("opencode", "OPENCODE_CONFIG_CONTENT", '{"permission": "deny"}'),
                ("grok", "GROK_CONFIG", "[permission]\ndefault = 'deny'"),
            ),
            1,
        ):
            with self.subTest(f"{name}={value}"):
                self.assertIsNone(self.reopen_typed([agent], {**self.login, name: value}, pid * 10))
        self.assertIsNone(self.reopen_typed(["copilot"], {}, 100))

    def test_a_key_is_not_written_down(self):
        """A command line can be read by every user, and an agent without its key can do less."""
        environ = {
            **self.login,
            "COPILOT_GITHUB_TOKEN": "hunter2",
            "GROK_SANDBOX_HOST_SERVER_TRUST_KEY": "hunter2",
        }
        for pid, agent in ((10, "copilot"), (20, "grok")):
            self.assertEqual(self.reopen_typed([agent], environ, pid), [agent])

    def test_another_agents_settings_are_left_out(self):
        environ = {**self.login, "CODEX_HOME": self.other, "OMARCHY_AGENT_CODEX_HOME": self.other}
        self.assertEqual(self.reopen_typed(["copilot"], environ), ["copilot"])

    def test_a_window_keeps_the_settings_its_agent_ran_with(self):
        saved = self.reopen_window(["copilot"], ["copilot"], {**self.login, "COPILOT_HOME": self.other})
        again = ["env", f"COPILOT_HOME={self.other}", "copilot"]
        self.assertEqual(saved, again)
        self.assertEqual(
            self.reopen_window(again, ["copilot"], {**self.login, "COPILOT_HOME": self.other}, 20), again
        )
        self.assertIsNone(
            self.reopen_window(["copilot"], ["copilot"], {**self.login, "COPILOT_HOME": "x/y"}, 30)
        )
        self.assertIsNone(self.reopen_window(["copilot"], ["sleep", "9"], self.login, 40))

    def test_a_window_whose_command_already_names_its_settings_is_left_as_it_is(self):
        command = [
            "env",
            "-u",
            "GROK_HOME",
            f"OMARCHY_AGENT_GROK_HOME={self.other}",
            f"GROK_HOME={self.other}",
            "grok",
        ]
        environ = {**self.login, "OMARCHY_AGENT_GROK_HOME": self.other, "GROK_HOME": self.other}
        self.assertEqual(self.reopen_window(command, ["grok"], environ), command)

    def test_a_window_of_the_launcher_reopens_what_the_launcher_started(self):
        """The launcher would choose the account selected at the time, and its own permissions."""
        launcher = ["omarchy-agent", "--inline", "--agent", "claude"]
        running = ["claude", "--permission-mode", "auto"]
        environ = {**self.login, "OMARCHY_AGENT_CLAUDE_HOME": ""}
        self.assertEqual(
            self.reopen_window(launcher, running, environ), ["env", "OMARCHY_AGENT_CLAUDE_HOME=", *running]
        )
        local = ["--extension", "/x.ts", "--provider", "omarchy-local", "--model", "m"]
        launcher = ["omarchy-agent", "--inline", "--local-model", "m"]
        self.assertEqual(self.reopen_window(launcher, ["pi", *local], self.login, 20), launcher)
        # Its model is still loading.
        self.assertEqual(self.reopen_window(launcher, ["bash", "omarchy-agent"], self.login, 30), launcher)
