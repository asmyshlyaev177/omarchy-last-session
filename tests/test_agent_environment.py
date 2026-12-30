import json
import os
import shlex
import stat
import subprocess
from unittest import mock

from omarchy_last_session import agent_environment, agent_start, agents, config, kitty, relaunch
from tests.helpers import FakeProcCase, pretend_runnable, write_executable

ID = "33333333-3333-4333-8333-333333333333"
# What decides an agent's settings, for each that can be resumed, and one of its own to add later.
VARIABLES = {
    "agy": ("GEMINI_HOME", "AGY_SANDBOX"),
    "claude": ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_SAFE_MODE"),
    "codex": ("CODEX_HOME", "CODEX_NEW_POLICY"),
    "copilot": ("COPILOT_HOME", "COPILOT_ALLOW_ALL"),
    "grok": ("GROK_HOME", "GROK_SANDBOX"),
    "kilo": ("KILO_CONFIG_DIR", "OPENCODE_DISABLE_PROJECT_CONFIG"),
    "opencode": ("OPENCODE_CONFIG_DIR", "OPENCODE_DISABLE_PROJECT_CONFIG"),
    "pi": ("PI_CODING_AGENT_DIR", "PI_OFFLINE"),
}
WINDOW = ["foot", "--app-id=org.omarchy.agent", "-e", "sh", "-c", agents.TITLE_SCRIPT, "_", "agent"]
OWN = ["foot", "-a", "mine"]


class AgentCase(FakeProcCase):
    """Agents in terminals, and a login that starts what was saved of them."""

    def setUp(self):
        super().setUp()
        self.home.mkdir()
        self.work, self.other, self.later, self.bin = (
            os.path.join(self.root.name, name) for name in ("a project", "other settings", "later", "bin")
        )
        for directory in (self.work, self.other, self.later, self.bin):
            os.mkdir(directory)
        self.login = {"HOME": str(self.home), "PATH": f"{self.bin}:/usr/bin:/bin", "LANG": "C.UTF-8"}
        self.next_pid = 100
        # Where the start step, which runs for real, looks for it with that home.
        state_dir = str(self.home / ".local" / "state" / "omarchy-last-session")
        for patch in (mock.patch.object(config, "STATE_DIR", state_dir), pretend_runnable()):
            patch.start()
            self.addCleanup(patch.stop)

    def start(self, argv, environ=None, children=(), cwd=None, comm=None, **process):
        """A process, and its program: a stand-in that prints what it was started with."""
        self.next_pid += 1
        name = os.path.basename(argv[0])
        exe = os.path.join(self.bin, name)
        write_executable(exe, 'pwd; printf "%s\\n" "${0##*/} $*"; env -0\n')
        process = {"exe": exe, **process}
        self.process(
            self.next_pid,
            comm or name,
            argv=argv,
            environ=self.login if environ is None else environ,
            children=children,
            cwd=cwd or self.work,
            **process,
        )
        return self.next_pid

    def reopen(self, window, *children, cls="mine", title="", **client):
        """What is saved of a window whose terminal has those children, as arguments."""
        pid = self.start(window, children=children)
        saved = relaunch.build_relaunch_command({"class": cls, "pid": pid, "title": title, **client})
        return None if saved is None else shlex.split(saved)

    def reopen_typed(self, argv, environ=None, **process):
        """What a terminal starts again for an agent typed in it, or None for its prompt alone."""
        shell = self.start(["bash"], children=[self.start(argv, environ, **process)])
        saved = self.reopen(["foot"], shell, cls="foot")
        return saved[saved.index(relaunch.THEN_PROMPT) + 2 :] if relaunch.THEN_PROMPT in saved else None

    def reopen_window(self, command, argv, environ=None, **process):
        """The same for a window that Omarchy opened with command, and that shows argv by now."""
        saved = self.reopen(
            [*WINDOW, *command], self.start(argv, environ, **process), cls="org.omarchy.agent"
        )
        self.assertEqual(saved[: len(WINDOW)], WINDOW)
        return saved[len(WINDOW) :]

    def run_at(self, saved, login):
        """What the program that saved starts at the end is given by that login: its command line,
        environment and directory, or what is said when it is not started."""
        login = {"SHELL": "/bin/true", **login}
        done = subprocess.run(
            saved, env=login, capture_output=True, text=True, stdin=subprocess.DEVNULL, cwd="/", timeout=10
        )
        if done.returncode or not done.stdout:
            return done.stderr
        directory, line, environ = done.stdout.split("\n", 2)
        return line, dict(entry.split("=", 1) for entry in environ.split("\0") if entry), directory

    def assert_same_settings(self, saved, agent, environ, login, directory=None):
        self.assertIsNotNone(saved)
        started = self.run_at(saved, login)
        self.assertIsInstance(started, tuple, started)
        self.assertEqual(
            {name: value for name, value in started[1].items() if agent_environment.is_setting(agent, name)},
            {name: value for name, value in environ.items() if agent_environment.is_setting(agent, name)},
        )
        self.assertEqual(started[2], directory or self.work)
        self.assertEqual(started[1]["LANG"], login["LANG"])

    def get_line(self, saved):
        """The agent's command line in saved."""
        self.assertIn(agent_start.COMMAND, saved or [])
        return saved[saved.index("--") + 2 :]

    def assert_opens_a_shell(self, saved):
        self.assertEqual(saved, agents.SHELL)


class AgentSettings(AgentCase):
    """An agent reads its settings, permissions included, where its environment says. It has to come
    back with what it had, whatever a later login gives (marketplace reviews of 34a1564 and 431eef2)."""

    def test_a_later_login_changes_nothing_for_any_agent(self):
        for agent, (directory, switch) in VARIABLES.items():
            later = {**self.login, directory: self.later, switch: "1", "XDG_CONFIG_HOME": self.later}
            for case, environ, login in (
                ("the agent's alone", {**self.login, directory: self.other}, self.login),
                ("shared with the login", {**self.login, directory: self.other, switch: "0"}, later),
                ("none, and the login has some later", self.login, later),
            ):
                launcher = ["omarchy-agent", "--inline", "--agent", agent]
                for how, saved in (
                    ("typed", self.reopen_typed([agent], environ)),
                    ("window", self.reopen_window([agent], [agent], environ)),
                    ("launcher", self.reopen_window(launcher, [agent], environ)),
                    ("own window", self.reopen([*OWN, agent], self.start([agent], environ))[len(OWN) :]),
                ):
                    with self.subTest(agent=agent, case=case, how=how):
                        self.assert_same_settings(saved, agent, environ, login)

    def test_an_agent_that_cannot_resume_keeps_its_settings_too(self):
        for agent, name, argv in (
            ("crush", "CRUSH_GLOBAL_CONFIG", ["crush", "--yolo"]),
            ("devin", "DEVIN_CONFIG_DIR", ["devin", "--permission-mode", "normal"]),
        ):
            environ = {**self.login, name: self.other}
            for command in (argv, ["omarchy-agent", "--inline", "--agent", agent]):
                with self.subTest(command):
                    saved = self.reopen_window(command, argv, environ)
                    self.assert_same_settings(saved, agent, environ, {**self.login, name: self.later})
                    self.assertEqual(self.get_line(saved), argv)

    def test_what_is_not_to_be_written_down_is_compared_at_the_login(self):
        """Every user can read a command line. The agent comes back when the login has the same."""
        for agent, name, value in (
            ("copilot", "COPILOT_GITHUB_TOKEN", "hunter2"),
            ("copilot", "GH_TOKEN", "hunter2"),
            ("claude", "ANTHROPIC_API_KEY", "yes"),
            ("opencode", "OPENCODE_SERVER_PASSWORD", "20261230"),
            ("copilot", "COPILOT_PROVIDER_BASE_URL", "https://me:hunter2@example.org"),
            ("copilot", "COPILOT_PROVIDER_BASE_URL", "https://example.org/v1/sk-live-abc"),
            ("pi", "PI_HEADERS", "x-key hunter2"),
            ("pi", "SOME_API_KEY", "hunter2"),
            ("opencode", "OPENCODE_CONFIG_CONTENT", '{"permission": "deny"}'),
            ("grok", "GROK_CONFIG", "[permission]\ndefault = 'deny'"),
            ("claude", "CLAUDE_CODE_NEW", "a1b2c3d4e5f6a7b8c9d0e1f2"),
            ("claude", "CLAUDE_CODE_NEW", "glpat-Ab3-d_Fg7hJ-k2Lm4"),
            ("codex", "OPENROUTER_API_KEY", "hunter2"),
            ("grok", "OPENROUTER_API_KEY", "hunter2"),
            ("opencode", "GITLAB_PAT", "Ab3-d_Fg7"),
            ("opencode", "SNOWFLAKE_PWD", "hunter2"),
        ):
            with self.subTest(f"{name}={value}"):
                environ = {**self.login, name: value}
                saved = self.reopen_typed([agent], environ)
                self.assertNotIn(value, " ".join(saved))
                self.assert_same_settings(saved, agent, environ, environ)
                for login in (self.login, {**self.login, name: "another"}):
                    self.assertIn(f"{name} is not what it ran with", self.run_at(saved, login))
        (key,) = os.listdir(config.STATE_DIR)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(config.STATE_DIR, key)).st_mode), 0o600)

    def test_a_providers_account_is_not_taken_from_a_later_login(self):
        for agent, name in (
            ("claude", "ANTHROPIC_BASE_URL"),
            ("claude", "AWS_PROFILE"),
            ("codex", "OPENAI_API_KEY"),
            ("copilot", "GH_HOST"),
            ("grok", "XAI_API_KEY"),
            ("pi", "OPENROUTER_API_KEY"),
        ):
            with self.subTest(name):
                saved = self.reopen_typed([agent])
                self.assert_same_settings(saved, agent, self.login, {**self.login, name: "another"})

    def test_what_an_agent_reads_under_other_names_is_kept_too(self):
        """Names from the installed programs, of 2026-12-30."""
        for agent, name, value in (
            ("claude", "ENABLE_CLAUDEAI_MCP_SERVERS", "false"),
            ("claude", "AZURE_CLIENT_ID", "team"),
            ("claude", "HTTPS_PROXY", "http://guard:3128"),
            ("claude", "PATH", f"{self.other}:/usr/bin"),
            ("codex", "AWS_PROFILE", "readonly"),
            # Codex and Grok take other providers' models too, by their configuration.
            ("codex", "OPENROUTER_BASE_URL", "http://guard:3128"),
            ("grok", "OPENROUTER_BASE_URL", "http://guard:3128"),
            ("opencode", "CLOUDFLARE_ACCOUNT_ID", "team"),
            ("opencode", "DATABRICKS_HOST", "team.example"),
        ):
            with self.subTest(f"{agent} {name}"):
                environ = {**self.login, name: value}
                saved = self.reopen_typed([agent], environ)
                self.assertNotIn("~", "".join(saved))
                self.assert_same_settings(saved, agent, environ, {**self.login, name: "another"})
                self.assert_same_settings(saved, agent, environ, self.login)

    def test_a_key_that_only_the_users_shell_sets_is_found_there(self):
        shell = os.path.join(self.bin, "my-shell")
        write_executable(
            shell,
            f"""echo hello; echo >> "{self.root.name}/asked"
[ "$1 $2" = "-i -c" ] && PI_NEW=2 OPENROUTER_API_KEY=hunter2 HF_TOKEN=hunter4 exec sh -c "$3"
""",
        )
        environ = {**self.login, "HF_TOKEN": "hunter4", "OPENROUTER_API_KEY": "hunter2"}
        login = {**self.login, "SHELL": shell}
        self.assert_same_settings(self.reopen_typed(["pi"], environ), "pi", environ, login)
        # One start of a shell can take a second.
        self.assertEqual(os.path.getsize(f"{self.root.name}/asked"), 1)
        os.unlink(f"{self.root.name}/asked")
        saved = self.reopen_typed(["pi"], {**environ, "OPENROUTER_API_KEY": "hunter3"})
        self.assertIn("OPENROUTER_API_KEY is not what it ran with", self.run_at(saved, login))
        # Not asked when the login has all of them.
        os.unlink(f"{self.root.name}/asked")
        self.assert_same_settings(self.reopen_typed(["pi"]), "pi", self.login, login)
        self.assertFalse(os.path.exists(f"{self.root.name}/asked"))

    def test_a_damaged_key_file_costs_one_save_of_an_agent_with_a_key(self):
        environ = {**self.login, "PI_TOKEN": "hunter2"}
        self.reopen_typed(["pi"], environ)
        key = os.path.join(config.STATE_DIR, agent_environment.KEY_FILE)
        for damage in (lambda: open(key, "w").close(), lambda: (os.unlink(key), os.mkdir(key))):
            damage()
            with mock.patch.object(agent_environment, "warn") as warned:
                self.assertIsNone(self.reopen_typed(["pi"], environ))
            self.assertIn("PI_TOKEN", warned.call_args[0][0])
            self.assertNotIn("hunter2", warned.call_args[0][0])
            self.assertIsNotNone(self.reopen_typed(["pi"]))
            if os.path.isdir(key):
                os.rmdir(key)
            self.assert_same_settings(self.reopen_typed(["pi"], environ), "pi", environ, environ)

    def test_what_a_windows_env_gives_is_read_from_the_agent(self):
        """Left in front, it changed where the start step looks for its key, and wrote a token down."""
        state_home = {"XDG_STATE_HOME": self.other}
        environ = {**self.login, **state_home, "COPILOT_GITHUB_TOKEN": "hunter2", "EDITOR": "vi"}
        tokens = [f"XDG_STATE_HOME={self.other}", "COPILOT_GITHUB_TOKEN=hunter2", "EDITOR=vi"]
        saved = self.reopen_window(["env", "-u", "COPILOT_HOME", *tokens, "copilot"], ["copilot"], environ)
        self.assertEqual(saved[:2], ["env", "EDITOR=vi"])
        self.assertNotIn("hunter2", " ".join(saved))
        login = {**self.login, "COPILOT_GITHUB_TOKEN": "hunter2"}
        self.assert_same_settings(saved, "copilot", environ, login)
        # Omarchy starts OpenCode on a provider's model this way, and it is on a command line already.
        model = 'OPENCODE_CONFIG_CONTENT={"model": "a/b"}'
        environ = {**self.login, **dict([model.split("=", 1)])}
        for command in (["env", model, "opencode"], None):
            saved = self.reopen_window(command or saved, ["opencode"], environ)
            self.assert_same_settings(saved, "opencode", environ, self.login)

    def test_an_account_the_wrapper_did_not_choose_is_not_chosen_by_it(self):
        """Omarchy's `claude` comes first on PATH and starts the account selected at the time. One
        started past it, and one it started as the main account, stay what they are."""
        wrapper = os.path.join(self.root.name, "wrapper")
        write_executable(
            os.path.join(wrapper, "claude"), 'exec "$0.real" --dangerously-skip-permissions "$@"'
        )
        login = {
            **self.login,
            "PATH": f"{wrapper}:{self.login['PATH']}",
            "OMARCHY_AGENT_CLAUDE_HOME": self.later,
        }
        for environ in (self.login, {**self.login, "OMARCHY_AGENT_CLAUDE_HOME": ""}):
            with self.subTest(environ):
                saved = self.reopen_typed(["claude"], environ)
                self.assert_same_settings(saved, "claude", environ, login)
                self.assertEqual(self.run_at(saved, login)[0], "claude ")

    def test_an_update_that_moves_the_program_does_not_lose_it(self):
        """Claude's own installer keeps each version in a file of its own behind one link."""
        version = os.path.join(self.root.name, "versions", "2.1")
        write_executable(version)
        environ = {**self.login, "PATH": f"{self.root.name}/links:{self.bin}"}
        os.mkdir(f"{self.root.name}/links")
        os.symlink(version, f"{self.root.name}/links/claude")
        for update in (None, "2.2"):
            if update:
                # It moved while the agent was running.
                os.unlink(f"{self.root.name}/links/claude")
                newer = os.path.join(self.root.name, "versions", update)
                write_executable(newer)
                os.symlink(newer, f"{self.root.name}/links/claude")
            saved = self.reopen_typed(["claude"], environ, exe=version)
            self.assertEqual(saved[saved.index("--") + 1 :], [f"{self.root.name}/links/claude", "claude"])

    def test_an_update_by_mise_does_not_lose_it(self):
        """It deletes the version that it replaces."""
        tool = os.path.join(self.root.name, "installs", "claude")
        old, new = (os.path.join(tool, version, "bin", "claude") for version in ("2.1", "2.2"))
        write_executable(old, 'pwd; printf "%s\\n" "${0##*/} $*"; env -0\n')
        write_executable(new, 'pwd; printf "%s\\n" "${0##*/} $*"; env -0\n')
        latest = os.path.join(tool, "latest")
        for before in ("2.1", "2.2"):
            with self.subTest(before):
                if os.path.islink(latest):
                    os.unlink(latest)
                os.symlink(before, latest)
                saved = self.reopen_typed(["claude"], exe=old)
                self.assertEqual(saved[saved.index("--") + 1], f"{latest}/bin/claude")
        os.unlink(latest)
        self.assertIn(old, self.reopen_typed(["claude"], exe=old))

    def test_a_shell_file_of_the_login_changes_nothing(self):
        rc = os.path.join(self.root.name, "rc")
        with open(rc, "w") as f:
            f.write(f"readonly COPILOT_HOME='{self.later}'\ncd() {{ :; }}\n")
        login = {**self.login, "BASH_ENV": rc, "BASH_FUNC_unset%%": "() { :; }", "COPILOT_ALLOW_ALL": "1"}
        environ = {**self.login, "COPILOT_HOME": self.other}
        self.assert_same_settings(self.reopen_typed(["copilot"], environ), "copilot", environ, login)

    def test_settings_that_are_gone_at_the_login_start_nothing(self):
        """The agent would make new ones, with the default permissions."""
        environ = {**self.login, "COPILOT_HOME": self.other}
        saved = self.reopen_typed(["copilot"], environ)
        os.rmdir(self.other)
        self.assertIn(f"copilot is not started: {self.other} is gone", self.run_at(saved, self.login))
        os.mkdir(self.other)
        os.rmdir(self.work)
        self.assertIn("No such file", self.run_at(saved, self.login))

    def test_a_file_an_option_names_has_to_be_there(self):
        """Pi makes a new directory with the default settings, and the others start without it."""
        guard = os.path.join(self.root.name, "guard")
        profile = os.path.join(self.other, "careful.config.toml")
        rules = os.path.join(self.work, "rules.md")
        for path, argv in (
            (rules, ["pi", "--append-system-prompt", "rules.md"]),
            (guard, ["pi", "--agent-dir", guard]),
            (guard, ["claude", f"--plugin-dir={guard}"]),
            (guard, ["claude", "--settings", guard]),
            (guard, ["copilot", "--plugin-dir", "../guard"]),
            (profile, ["codex", "--profile", "careful"]),
        ):
            with self.subTest(argv):
                environ = {**self.login, "CODEX_HOME": self.other}
                with open(path, "w"):
                    saved = self.reopen_typed(argv, environ)
                self.assertIsInstance(self.run_at(saved, self.login), tuple)
                os.unlink(path)
                self.assertIn("is gone", self.run_at(saved, self.login))

    def test_a_value_that_only_looks_like_a_path_stops_nothing(self):
        for argv, variables in (
            (["claude", "--append-system-prompt", "/no_think"], {}),
            (["claude", "--append-system-prompt", "a/b or ~"], {}),
            (["pi", "--model", "/models/x"], {}),
            (["pi", "-e", "builtin:x"], {}),
            (["claude"], {"CLAUDE_CODE_DEBUG_LOGS_DIR": "/not/there"}),
        ):
            with self.subTest(argv):
                environ = {**self.login, **variables}
                self.assert_same_settings(self.reopen_typed(argv, environ), argv[0], environ, self.login)
        # Copilot's list of directories.
        environ = {**self.login, "COPILOT_CUSTOM_INSTRUCTIONS_DIRS": f"{self.work}/,{self.later}"}
        saved = self.reopen_typed(["copilot"], environ)
        self.assert_same_settings(saved, "copilot", environ, environ)
        os.rmdir(self.later)
        self.assertIn(f"{self.later} is gone", self.run_at(saved, environ))

    def test_an_agent_starts_in_the_directory_it_moved_to(self):
        """Its project's settings are read from there."""
        for argv in (["grok", "--cwd", "project"], ["copilot", "-C", "project"]):
            for saved in (
                self.reopen_typed(argv, cwd=self.later),
                self.reopen_window(argv, argv, cwd=self.later),
            ):
                with self.subTest(argv):
                    self.assert_same_settings(saved, argv[0], self.login, self.login, self.later)
                    self.assertNotIn("project", saved)

    def test_a_linked_directory_keeps_the_name_it_was_entered_by(self):
        """Antigravity takes its project from there."""
        link = os.path.join(self.root.name, "link")
        os.symlink(self.work, link)
        for shown, kept in ((link, link), (self.other, self.work), (self.work, self.work)):
            with self.subTest(shown):
                saved = self.reopen_typed(["agy"], {**self.login, "PWD": shown})
                self.assertEqual(self.run_at(saved, self.login)[1]["PWD"], kept)
        saved = self.reopen_typed(["agy"], {**self.login, "PWD": link})
        os.unlink(link)
        os.symlink(self.other, link)
        self.assertEqual(self.run_at(saved, self.login)[1]["PWD"], self.work)

    def test_an_agent_whose_settings_cannot_be_read_is_not_reopened(self):
        self.assertIsNone(self.reopen_typed(["copilot"], {}))
        self.assert_opens_a_shell(self.reopen_window(["copilot"], ["copilot"], {}))
        with mock.patch.object(
            agents.proc, "is_host_process", side_effect=lambda pid: pid != self.next_pid - 1
        ):
            # Grok under GROK_SANDBOX runs itself in a sandbox, whose processes can claim anything.
            pid = self.start([*OWN, "grok"], children=[self.start(["grok"])])
            self.assertIsNotNone(pid)
            client = {"class": "mine", "pid": pid, "title": ""}
            self.assertEqual(shlex.split(relaunch.build_relaunch_command(client)), [*OWN, *agents.SHELL])

    def test_a_server_with_other_settings_has_the_say(self):
        """OpenCode's windows share one, with the settings of the window that started it."""
        environ = {**self.login, "OPENCODE_CONFIG_DIR": self.other}
        window = self.start(["opencode"], environ)
        self.assertEqual(
            self.get_line(self.reopen_window(["opencode"], ["opencode"], environ)),
            ["opencode", "--standalone"],
        )
        self.start(["opencode", "serve", "--service"], environ, parent=window)
        self.assertEqual(
            self.get_line(self.reopen_typed(["opencode"], environ)), ["opencode", "--standalone"]
        )
        self.assertIsNone(self.reopen_typed(["opencode"], self.login))
        for server in (["agy", "server", "run"], ["grok", "agent", "leader"]):
            with self.subTest(server):
                self.assertIsNotNone(self.reopen_typed(server[:1]))
                self.start(server, {**environ, f"{server[0].upper()}_SANDBOX": "off"}, parent=1)
                self.assertIsNone(self.reopen_typed(server[:1]))
        # One that had a server of its own is not concerned.
        alone = ["opencode", "--auto", "--standalone"]
        self.assertEqual(
            self.get_line(self.reopen_typed(alone, self.login)), ["opencode", "--standalone", "--auto"]
        )

    def test_an_editors_own_codex_server_has_no_say(self):
        editor = self.start(["code"])
        self.start(["codex", "app-server"], {**self.login, "CODEX_HOME": self.later}, parent=editor)
        self.assertEqual(self.get_line(self.reopen_typed(["codex"])), ["codex", "--no-daemon"])
        self.start(["codex", "app-server"], {**self.login, "CODEX_HOME": self.later}, parent=1)
        self.assertIsNone(self.reopen_typed(["codex"]))


class AgentWindows(AgentCase):
    """Everything an agent is started again with comes from the one process that ran it."""

    def test_a_saved_agent_is_saved_the_same_again(self):
        environ = {**self.login, "COPILOT_HOME": self.other}
        running = ["copilot", "--plan"]
        first = self.reopen_window(["env", "-u", "X", "Y=1", *running], running, environ)
        self.assertEqual(first[:4], ["env", "-u", "X", "Y=1"])
        self.assertEqual(self.reopen_window(first, running, environ), first)
        own = self.reopen([*OWN, *running], self.start(running, environ))
        self.assertEqual(self.reopen(own, self.start(running, environ)), own)
        # An agent that was not started, and the shell in its place.
        self.assert_opens_a_shell(self.reopen_window(first, ["bash"]))
        self.assert_opens_a_shell(self.reopen_window(agents.SHELL, ["bash"]))

    def test_an_agent_still_loading_its_model_is_saved_as_it_was(self):
        saved = self.reopen_window(["pi"], ["pi", "--provider", "omarchy-local", "--model", "m"])
        self.assertEqual(self.reopen_window(saved, saved), saved)

    def test_a_tabs_agent_is_not_mixed_with_that_of_another(self):
        """Its options came from the window's command, and its conversation from the other tab."""
        claude_home = self.home / ".claude"
        (claude_home / "sessions").mkdir(parents=True)
        (claude_home / "projects" / "-p").mkdir(parents=True)
        (claude_home / "projects" / "-p" / f"{ID}.jsonl").touch()
        free, careful = ["claude", "--dangerously-skip-permissions"], ["claude", "--permission-mode", "plan"]
        environ = {**self.login, "CLAUDE_CONFIG_DIR": str(claude_home)}
        second = self.start(careful, environ, cwd=self.later)
        record = json.dumps({"pid": second, "sessionId": ID})
        (claude_home / "sessions" / f"{second}.json").write_text(record)
        resumed = [*careful, "--resume", ID]
        # The window's own has quit.
        saved = self.reopen([*WINDOW, *free], second, cls="org.omarchy.agent")
        self.assertEqual((self.get_line(saved), saved[saved.index("claude", 9) + 1]), (resumed, self.later))
        # Two tabs of a terminal, of which the first has no conversation yet.
        shells = [self.start(["bash"], children=[pid]) for pid in (self.start(free, environ), second)]
        saved = self.reopen(["ghostty"], *shells, cls="com.mitchellh.ghostty")
        self.assertEqual((self.get_line(saved), self.work in saved, self.later in saved), (free, True, False))
        self.assert_opens_a_shell(self.reopen_window(["crush", "--yolo"], ["bash"]))

    def test_windows_of_one_process_each_have_their_own(self):
        first, second = self.start(["claude", "--ide"]), self.start(["claude", "--bare"])
        pid = self.start([*WINDOW, "claude", "--ide"], children=[first, second])
        clients = [
            {"class": "org.omarchy.agent", "pid": pid, "title": "", "address": a, "stableId": a}
            for a in ("1", "2")
        ]
        roots = relaunch.find_window_roots(clients)
        for client, option in zip(clients, ("--ide", "--bare")):
            saved = relaunch.build_relaunch_command(client, None, roots[client["address"]])
            self.assertEqual(self.get_line(shlex.split(saved)), ["claude", option])

    def test_what_a_wrapper_added_is_kept(self):
        """The wrapper itself is not used, which can add something else by then."""
        running = ["claude", "--permission-mode", "plan", "--disallowedTools", "Bash"]
        self.assertEqual(self.get_line(self.reopen_window(["claude"], running)), running)
        inner = self.start(running)
        wrapper = self.start(["bash", "/home/me/bin/claude"], children=[inner])
        saved = self.reopen(["foot"], self.start(["bash"], children=[wrapper]), cls="foot")
        self.assertEqual(self.get_line(saved), running)
        saved = self.reopen([*WINDOW, "claude"], wrapper, cls="org.omarchy.agent")
        self.assertEqual(self.get_line(saved), running)

    def test_the_launcher_does_not_choose_the_permissions(self):
        running = ["devin", "--permission-mode", "normal"]
        for launcher in (["--agent", "devin"], []):
            saved = self.reopen_window(["omarchy-agent", "--inline", *launcher], running)
            self.assertEqual(self.get_line(saved), running)
        loading = ["bash", "/usr/share/omarchy/bin/omarchy-agent", "--inline"]
        self.assert_opens_a_shell(self.reopen_window(["omarchy-agent", "--inline"], loading))

    def test_a_command_that_starts_an_agent_in_another_way_is_not_run_again(self):
        """It would start with the settings of that login."""
        crush, claude = ["crush", "--yolo"], ["claude"]
        for command, running in (
            (["./crush.sh"], crush),
            (["bash", "/home/me/my-claude"], claude),
            (["bash", "-c", "claude; read"], claude),
            (["bash", "-l", "-c", "claude"], claude),
            (["bash", "--login", "-c", "claude"], claude),
            (["fish", "-C", "claude"], claude),
            (["fish", "--command=claude"], claude),
            (["timeout", "9h", "claude"], claude),
            (["script", "-qc", "claude", "/dev/null"], claude),
            (["python3", "run_claude.py"], claude),
            (["npx", "claude"], claude),
            (["tmux", "new", "claude"], None),
            (["tmux", "new", "claude --verbose"], None),
            (["bash", "-c", "claude; exec bash"], None),
            (["claude", "--permission-mode", "plan"], None),
            (["omarchy-agent", "--agent", "crush", "--inline"], None),
            (["omarchy", "agent", "--inline"], None),
            (["bash", "-c", "omarchy agent; exec bash"], None),
            (["nvim", "+ClaudeCode"], claude),
            (["nvim", "-S", "Session.vim"], claude),
            (["timeout", "9h", "claude", "-p", "job"], ["python3", "-u", "/usr/bin/claude"]),
        ):
            with self.subTest(command=command, running=running):
                child = self.start(
                    command if running else ["bash"], children=[self.start(running)] if running else ()
                )
                self.assertIsNone(self.reopen([*OWN, *command], child))
                saved = self.reopen([*WINDOW, *command], child, cls="org.omarchy.agent")[len(WINDOW) :]
                if running:
                    self.assertEqual(self.get_line(saved), running)
                else:
                    self.assert_opens_a_shell(saved)
        # Its agent has quit, and the other tab's program has nothing to do with it.
        for tab in (["nvim"], ["btop"], ["bash"]):
            self.assert_opens_a_shell(self.reopen_window(["claude", "--ide"], tab))
        # The shell gives way to the agent, and only its text names it.
        self.assertIsNone(self.reopen([*OWN, "bash", "-c", "claude"], self.start(["claude"])))
        self.assertIsNone(self.reopen(["xterm", "-e", "my-claude"], self.start(["claude"])))

    def test_a_name_that_is_also_a_hosts_does_not_hide_an_agent(self):
        for command, shown in (
            (["bash", "-c", "ssh pi; claude"], ["ssh", "pi"]),
            (["bash", "-c", "ssh pi; pi"], ["ssh", "pi"]),
            (["tmux", "new", "-s", "work", "claude"], ["tmux", "new", "-s", "work", "claude"]),
            (["sudo", "claude"], ["sudo", "claude"]),
        ):
            with self.subTest(command):
                self.assertIsNone(self.reopen([*OWN, *command], self.start(shown)))
                self.assert_opens_a_shell(self.reopen_window(command, shown))

    def test_a_wrapper_in_any_language_does_not_choose_again(self):
        environ = {**self.login, "CLAUDE_CONFIG_DIR": self.other}
        for wrapper in (
            ["/usr/bin/python3", "claude"],
            ["node", "--no-warnings", "claude"],
            ["bun", "claude"],
        ):
            wrapper[-1] = f"{self.root.name}/home/bin/claude"
            limited = ["claude", "--permission-mode", "plan"]
            with self.subTest(wrapper[0]):
                script = self.start(wrapper, children=[self.start(limited, environ)])
                saved = self.reopen([*OWN, "claude"], script)[len(OWN) :]
                self.assert_same_settings(saved, "claude", environ, self.login)
                self.assertEqual(self.get_line(saved), limited)
                # Not started yet, or under a name that says nothing.
                self.assertIsNone(self.reopen_typed(wrapper))
                self.assert_opens_a_shell(self.reopen_window(["claude"], wrapper))

    def test_a_script_of_an_agents_name_is_not_run_again(self):
        """Omarchy's own is one, and picks the account selected at the time."""
        for script in (["/bin/bash", "/state/omarchy/agent-accounts/bin/claude"], ["sh", "claude"]):
            self.assertIsNone(self.reopen_typed(script))
            self.assert_opens_a_shell(self.reopen_window(["claude"], script))

    def test_an_agent_that_is_a_script_keeps_what_interprets_it(self):
        for argv in (
            ["python3", "/usr/bin/hermes", "--yolo"],
            ["node", "--max-old-space-size=4096", "/usr/lib/qwen-code/cli-entry.js", "--yolo"],
            ["node", f"{self.root.name}/lib/node_modules/@qwen/bin/qwen", "--yolo"],
            [f"{self.root.name}/venv/bin/python", f"{self.root.name}/venv/bin/hermes", "--yolo"],
        ):
            with self.subTest(argv):
                saved = self.reopen_window([str(agents.name_agent(argv)), "--yolo"], argv)
                self.assertEqual(saved[saved.index("--") + 2 :], argv)
        self.assertIsNone(agents.name_agent(["python3", "-c", "claude"]))

    def test_a_start_command_that_was_cut_short_starts_nothing(self):
        whole = self.reopen_typed(["claude"])
        for command in (
            whole[: whole.index("--")],
            whole[: whole.index("--") + 2],
            [*whole[:5], "vi", *whole[6:]],
        ):
            with self.subTest(len(command)):
                self.assertIn("cannot be read", self.run_at(command, self.login))
                self.assertIsNotNone(self.reopen([*OWN, *command], self.start(command)))

    def test_an_editor_an_agent_opened_does_not_stand_for_it(self):
        """As for a long prompt, on a temporary file."""
        editor = self.start(["nvim", "/tmp/claude-prompt.md"])
        shell = self.start(["bash"], children=[self.start(["claude"], children=[editor])])
        self.assertEqual(self.get_line(self.reopen(["foot"], shell, cls="foot")), ["claude"])
        program, _ = kitty.find_program({"pid": shell, "foreground_processes": [{"pid": editor}]})
        self.assertEqual(self.get_line(program), ["claude"])

    def test_an_editor_told_to_run_an_agent_is_not_run_again(self):
        editor = ["nvim", "-c", "terminal claude"]
        self.assertEqual(self.reopen(["foot"], self.start(editor), cls="foot"), ["foot", "-D", self.work])
        self.assertIsNone(self.reopen([*OWN, *editor], self.start(editor)))
        self.assertIsNone(self.reopen(["neovide", "--", "-c", "terminal claude"]))
        self.assertEqual(
            kitty.find_program({"foreground_processes": [{"pid": self.start(editor)}]}), ([], None)
        )

    def test_an_agent_among_the_tui_programs_keeps_its_settings(self):
        environ = {**self.login, "CRUSH_GLOBAL_CONFIG": self.other}
        self.assertIsNone(self.reopen_typed(["crush", "--yolo"], environ))
        with mock.patch.object(config, "TUI_PROGRAMS", {"crush"}):
            saved = self.reopen_typed(["crush", "--yolo"], environ)
        self.assert_same_settings(saved, "crush", environ, {**self.login, "CRUSH_GLOBAL_CONFIG": self.later})

    def test_a_desktop_entry_does_not_stand_in_for_an_agents_window(self):
        with (
            mock.patch.object(relaunch, "find_desktop_command", return_value="omarchy-agent --agent claude"),
            mock.patch.object(relaunch, "is_replayable", return_value=False),
        ):
            self.assertIsNone(self.reopen(["gone"], self.start(["claude"]), cls="org.omarchy.claude"))

    def test_a_window_of_another_program_keeps_its_command(self):
        for program in (
            ["less", "=notes"],
            ["btop", ""],
            ["bash", "-c", "exec btop", "btop"],
            ["nvim", "claude"],
            ["bash"],
        ):
            with self.subTest(program):
                self.assertEqual(self.reopen_window(program, program), program)
        for window in (
            ["foot", "-a", "claude", "htop"],
            ["foot", "--app-id=claude", "htop"],
            ["foot", "-D", self.make_directory("claude"), "htop"],
        ):
            with self.subTest(window):
                self.assertEqual(self.reopen(window, self.start(["htop"]), cls="claude"), window)
        # A host, a file and a unit of that name.
        for program in (["ssh", "pi"], ["less", "claude"], ["journalctl", "-fu", "claude"]):
            with self.subTest(program):
                self.assertEqual(self.reopen([*OWN, *program], self.start(program)), [*OWN, *program])
                self.assertEqual(self.reopen_window(program, program), program)
        for program, shown in (
            (["mosh", "pi"], ["mosh-client", "-# pi |", "1.2.3.4", "60001"]),
            (["bash", "-c", "ssh pi"], ["ssh", "pi"]),
            (["bash", "-c", "cd ~/pi && btop"], ["btop"]),
            (["sh", "-c", "cd pi; htop"], ["htop"]),
        ):
            with self.subTest(program):
                self.assertEqual(self.reopen([*OWN, *program], self.start(shown)), [*OWN, *program])
        # A session of that name.
        for program in (
            ["tmux", "new", "-A", "-s", "claude"],
            ["tmux", "new", "-As", "claude"],
            ["tmux", "attach", "-t", "pi"],
            ["screen", "-dr", "pi"],
            ["zellij", "attach", "claude"],
        ):
            with self.subTest(program):
                self.assertEqual(self.reopen([*OWN, *program], self.start(program)), [*OWN, *program])
                self.assertEqual(self.reopen_window(program, program), program)
        # A program that asks an agent something, and shells an agent was typed in.
        for program, agent in (
            (["lazygit"], ["claude", "-p", "a message"]),
            (["zsh", "-o", "vi"], ["claude"]),
            (["fish", "-C", "set x 1"], ["claude"]),
            # As kitty and Ghostty start bash.
            (["bash", "--posix"], ["claude"]),
        ):
            with self.subTest(program):
                child = self.start(program, children=[self.start(agent)])
                self.assertEqual(self.reopen([*OWN, *program], child), [*OWN, *program])
        self.assertEqual(self.reopen(["gimp", "claude"]), ["gimp", "claude"])

    def test_a_program_with_a_terminal_in_it_is_reopened_without_the_agent_there(self):
        project = self.make_directory("claude")
        bash = ["bash", "--rcfile", "/usr/share/idea/bash-integration.bash", "-i"]
        for window in (["emacs"], ["emacs", "notes.org"], ["zed-editor", project]):
            for shown in (["claude"], bash, ["bash", "-i", "-c", "claude"]):
                with self.subTest(window=window, shown=shown):
                    child = self.start(["claude"]) if shown != ["claude"] else None
                    top = self.start(shown, children=[child] if child else [])
                    self.assertEqual(self.reopen(window, top), window)
        # Told to run it, by its name or by a script.
        write_executable(os.path.join(self.bin, "my-ai"))
        for window in (
            ["xterm", "-e", "my-ai"],
            ["emacs", "--eval", '(vterm-run "claude")'],
            ["emacs", "-f", "claude-code"],
        ):
            with self.subTest(window):
                self.assertIsNone(self.reopen(window, self.start(["claude", "--ide"])))

    def test_a_window_named_after_its_agent_is_reopened(self):
        for option in ("-a", "-T"):
            window = ["foot", option, "claude", "claude", "--ide"]
            saved = self.reopen(window, self.start(["claude", "--ide"]), cls="claude")
            self.assertEqual((saved[:3], self.get_line(saved)), (window[:3], ["claude", "--ide"]))
        window = ["foot", "-o", "x=1", "claude"]
        self.assertEqual(self.reopen(window, self.start(["claude"]))[:3], window[:3])

    def make_directory(self, name):
        path = os.path.join(self.root.name, name)
        os.mkdir(path)
        return path

    def test_a_window_an_agent_was_typed_in_reopens_without_it(self):
        shell = self.start(["bash"], children=[self.start(["claude"])])
        self.assertEqual(self.reopen([*OWN, "bash"], shell), [*OWN, "bash"])

    def test_the_prompt_is_not_given_again(self):
        """The command lines of Omarchy 4.6.2's omarchy-agent."""
        for argv, kept in (
            (["claude", "--permission-mode", "auto", "--", "job"], ["claude", "--permission-mode", "auto"]),
            (["grok", "fix it"], ["grok", "--no-leader"]),
            (["copilot", "--allow-all", "--interactive", "job"], ["copilot", "--allow-all"]),
            (["claude", "--tools", "", "--", "job"], ["claude", "--tools", ""]),
            (
                ["cursor-agent", "--yolo", "--trust", "agent", "--", "job"],
                ["cursor-agent", "--yolo", "--trust"],
            ),
            (
                [
                    "devin",
                    "--permission-mode",
                    "dangerous",
                    "--respect-workspace-trust",
                    "false",
                    "--",
                    "job",
                ],
                ["devin", "--permission-mode", "dangerous", "--respect-workspace-trust", "false"],
            ),
            (["hermes", "chat", "--yolo", "--tui", "--query=job"], ["hermes", "chat", "--yolo", "--tui"]),
            (["muse", "--approval-mode", "never", "--", "job"], ["muse", "--approval-mode", "never"]),
            (["openclaw", "tui", "--message", "job"], ["openclaw", "tui"]),
            (["ori", "code", "--interactive", "--prompt", "job"], ["ori", "code"]),
            (["qwen", "--yolo", "--prompt-interactive=job"], ["qwen", "--yolo"]),
            (["opencode", "-p", "job"], ["opencode", "--standalone"]),
            (["amp", "--dangerously-allow-all"], ["amp", "--dangerously-allow-all"]),
        ):
            with self.subTest(argv):
                self.assertEqual(self.get_line(self.reopen_window(argv, argv)), kept)

    def test_a_command_that_does_not_open_the_agent_is_not_run_again(self):
        for argv in (
            ["kilo", "attach", "http://box:4096"],
            ["claude", "remote-control"],
            # The first option takes the second for its value, as Copilot reads it.
            ["copilot", "--agent", "-C=x", "--deny-tool", "R"],
            ["opencode", "--auto", "serve"],
            ["codex", "exec", "job"],
            ["claude", "-p", "job"],
            ["copilot", "--prompt=job"],
            ["agy", "--server"],
            ["crush", "run", "job"],
            ["kimi", "--prompt", "job"],
            ["claude", "--new-limit"],
            ["mcode", "--sandbox", "read-only"],
        ):
            with self.subTest(argv):
                self.assertIsNone(self.reopen_typed(argv))
                self.assert_opens_a_shell(self.reopen_window(argv, argv))

    def test_the_conversation_an_option_chose_is_kept(self):
        for argv, kept in (
            (["grok", "-r", ID], ["grok", "--no-leader", "--resume", ID]),
            (["copilot", "-r", ID], ["copilot", f"--resume={ID}"]),
            (
                ["opencode", "--session", "ses_1", "--prompt", "job"],
                ["opencode", "--standalone", "--session", "ses_1"],
            ),
            (["codex", "resume", "--last"], ["codex", "--no-daemon", "resume"]),
            (["opencode", "-s", "ses_1", "-s", "ses_2"], ["opencode", "--standalone", "--session", "ses_2"]),
            (["agy", "-r", ID], ["agy", "--no-server", "--conversation", ID]),
            (["claude", f"--resume={ID}"], ["claude", "--resume", ID]),
            # A copy has an ID of its own.
            (["kilo", "--session", "ses_1", "--fork"], ["kilo"]),
            (["claude", "--resume", ID, "--fork-session"], ["claude"]),
        ):
            with self.subTest(argv):
                self.assertEqual(self.get_line(self.reopen_window(argv, argv)), kept)

    def test_after_a_new_conversation_the_old_one_is_not_opened(self):
        """A restored agent has the old ID on its command line (2026-12-30)."""
        new = ID.replace("3", "4")
        sessions = self.home / ".copilot" / "session-state"
        rollouts = self.home / ".codex" / "sessions" / "2026" / "12" / "10"
        rollouts.mkdir(parents=True)
        (rollouts / f"rollout-2026-12-10T00-00-00-{ID}.jsonl").touch()
        (sessions / ID).mkdir(parents=True)
        (sessions / ID / "events.jsonl").touch()
        locks = [f"{self.home}/.codex/thread-writer-locks/{thread}.lock" for thread in (ID, new)]
        for argv, held, kept in (
            (["codex", "resume", ID], locks[:1], ["codex", "--no-daemon", "resume", ID]),
            (["codex", "resume", ID], locks, ["codex", "--no-daemon", "resume"]),
            (["codex"], locks[1:], ["codex", "--no-daemon"]),
            (["copilot", f"--resume={ID}"], [ID], ["copilot", f"--resume={ID}"]),
            (["copilot", f"--resume={ID}"], [ID, new], ["copilot", "--resume"]),
            (["copilot"], [new], ["copilot"]),
        ):
            with self.subTest(argv=argv, held=len(held)):
                if argv[0] == "copilot":
                    held = [f"{sessions}/{session}/inuse.{self.next_pid + 1}.hold" for session in held]
                self.assertEqual(self.get_line(self.reopen_typed(argv, fds=held)), kept)

    def test_a_conversation_is_looked_for_in_the_agents_own_home(self):
        records = os.path.join(self.other, ".claude", "sessions")
        os.makedirs(records)
        os.makedirs(os.path.join(self.other, ".claude", "projects", "-p"))
        with open(os.path.join(self.other, ".claude", "projects", "-p", f"{ID}.jsonl"), "w"):
            pass
        with open(os.path.join(records, f"{self.next_pid + 1}.json"), "w") as f:
            json.dump({"pid": self.next_pid + 1, "sessionId": ID}, f)
        saved = self.reopen_typed(["claude"], {**self.login, "HOME": self.other})
        self.assertEqual(self.get_line(saved), ["claude", "--resume", ID])

    def test_a_codex_window_resumes_the_thread_in_its_title(self):
        threads = [f"{start}-2222-7333-8444-555555555555" for start in ("11111111", "66666666")]
        rollouts = self.home / ".codex" / "sessions" / "2026" / "12" / "10"
        rollouts.mkdir(parents=True)
        for thread in threads:
            (rollouts / f"rollout-2026-12-10T00-00-00-{thread}.jsonl").touch()
        running = {**self.login, "CODEX_HOME": str(self.home / ".codex")}
        for thread in threads:
            title = f"project · {thread[:29]}..."
            tabs = [self.start(["codex"], running)]
            saved = self.reopen([*WINDOW, "codex"], *tabs, cls="org.omarchy.agent", title=title)
            self.assertEqual(self.get_line(saved), ["codex", "--no-daemon", "resume", thread])
            # The title can be that of the other tab.
            tabs.append(self.start(["codex", "--sandbox", "read-only"], running))
            saved = self.reopen([*WINDOW, "codex"], *tabs, cls="org.omarchy.agent", title=title)
            self.assertEqual(self.get_line(saved), ["codex", "--no-daemon"])

    def test_a_local_model_is_started_before_its_agent(self):
        argv = ["pi", "--provider", "omarchy-local", "--model", "m"]
        saved = self.reopen_window(["omarchy-agent", "--inline", "--local-model", "m"], argv)
        self.assertEqual(self.get_line(saved), argv)
        calls = os.path.join(self.root.name, "calls")
        for name in ("omarchy-models-warmup", "omarchy-models"):
            write_executable(os.path.join(self.bin, name), f'echo "${{0##*/}} $*" >> "{calls}"\n')
        self.assertIsInstance(self.run_at(saved, self.login), tuple)
        with open(calls) as f:
            self.assertEqual(f.read(), "omarchy-models-warmup m\nomarchy-models overlay pi m\n")
        write_executable(os.path.join(self.bin, "omarchy-models"), "exit 1\n")
        self.assertIn("its model m does not run", self.run_at(saved, self.login))

    def test_a_window_whose_agent_does_not_start_shows_why_and_opens_a_shell(self):
        write_executable(os.path.join(self.bin, "my-shell"), "echo a prompt\n")
        login = {**self.login, "SHELL": os.path.join(self.bin, "my-shell")}
        window, typed = self.reopen_window(["claude"], ["claude"]), self.reopen_typed(["claude"])
        os.rmdir(self.work)
        for saved, code, shown in ((window, 0, "a prompt\n"), (typed, 1, "")):
            done = subprocess.run(saved, env=login, capture_output=True, text=True, timeout=10)
            self.assertEqual((done.returncode, done.stdout), (code, shown))
            self.assertIn("claude is not started", done.stderr)

    def test_a_kitty_pane_keeps_them_as_well(self):
        environ = {**self.login, "COPILOT_HOME": self.other}
        shell = self.start(["bash"], children=[self.start(["copilot"], environ)])
        program, directory = kitty.find_program({"pid": shell})
        self.assertEqual(directory, self.work)
        saved = program[program.index(relaunch.THEN_PROMPT) + 2 :]
        self.assert_same_settings(saved, "copilot", environ, {**self.login, "COPILOT_HOME": self.later})
