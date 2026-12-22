import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SHIM = os.path.join(ROOT, "shim")
ACTIONS = ("logout", "reboot", "firmware", "shutdown")
# Runs the command like systemd does: only with the environment that the options name.
SYSTEMD_RUN = """
environment=()
while [[ $1 == --* ]]; do
  name=${1#--setenv=}
  [[ $1 == --setenv=* ]] && environment+=("$name=${!name}")
  shift
done
/usr/bin/env -i "${environment[@]}" "$@"
"""


class Shim(unittest.TestCase):
    """The real script, with stand-ins in the places it calls. Omarchy's own is at fixed paths too,
    which the copy under test has moved, so no test can end the session it runs in."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = os.path.realpath(folder.name)
        with open(os.path.join(SHIM, "omarchy-system")) as f:
            script = f.read()
        for before, after in (
            ("/usr/share/omarchy", f"{self.folder}/share"),
            ("/usr/bin/omarchy-system", f"{self.folder}/usr/omarchy-system"),
            # Longer than any stand-in takes, but not worth waiting for.
            ("--kill-after=2s 30s", "--kill-after=0.2s 1s"),
        ):
            self.assertIn(before, script)
            script = script.replace(before, after)
        self.shim = self.write_program("plugin/shim/omarchy-system", script)
        self.write_program("share/bin/omarchy-system", self.record("omarchy"))
        self.write_program("bin/systemd-run", self.record("systemd") + SYSTEMD_RUN)
        self.write_program("bin/systemctl", "#!/bin/bash\necho inactive\n")
        self.write_program("bin/busctl", "#!/bin/bash\necho 's \"yes\"'\n")
        self.write_launcher("exit 0")

    def write_program(self, name, text):
        path = os.path.join(self.folder, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
        os.chmod(path, 0o755)
        return path

    def write_launcher(self, ending):
        self.write_program("plugin/bin/omarchy-last-session", self.record("plugin") + ending + "\n")

    def record(self, name):
        return f'#!/bin/bash\n{{ printf %s "{name}"; printf " <%s>" "$@"; echo; }} >>{self.folder}/log\n'

    def run_shim(self, *arguments, **environment):
        """What it ran, in order; the systemd units go to self.units."""
        env = {
            "PATH": f"{os.path.dirname(self.shim)}:{self.folder}/bin:/usr/bin:/bin",
            "HYPRLAND_INSTANCE_SIGNATURE": "this-login",
            **environment,
        }
        self.done = subprocess.run(
            ["bash", "-c", 'omarchy-system "$@"', "bash", *arguments],
            env=env,
            # With a socket there, bash takes itself for a remote login and reads ~/.bashrc, where Omarchy
            # sets OMARCHY_PATH: the copy under test then ran Omarchy's real script, logging out for real.
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )
        log = os.path.join(self.folder, "log")
        if not os.path.exists(log):
            return []
        with open(log) as f:
            lines = f.read().splitlines()
        os.unlink(log)
        self.units = [line for line in lines if line.startswith("systemd")]
        return [line for line in lines if not line.startswith("systemd")]

    def test_it_saves_first_and_then_runs_omarchys_script(self):
        for action in ACTIONS:
            with self.subTest(action):
                self.assertEqual(self.run_shim(action), ["plugin <shutdown>", f"omarchy <{action}>"])
                self.assertEqual(len(self.units), 1)

    def test_it_passes_everything_else_on_unchanged(self):
        """Omarchy's script calls itself with --execute and --inhibited."""
        for arguments in (
            (),
            ("--help",),
            ("reboot", "--execute"),
            ("shutdown", "--inhibited"),
            ("suspend",),
            ("suspend", "--save-first"),
            ("reboot", "now", "a b"),
            ("$(reboot)", "*"),
        ):
            with self.subTest(arguments):
                expected = "omarchy" + "".join(f" <{argument}>" for argument in arguments or ("",))
                self.assertEqual(self.run_shim(*arguments), [expected])
                self.assertEqual(self.units, [])

    def test_the_power_action_goes_on_whatever_goes_wrong(self):
        # A core limit of 1 keeps the host's crash handler, and its notifications, out of it.
        crash = "prlimit --core=1 --pid $$; kill -SEGV $$"
        for ending in ("exit 1", "exit 127", crash, "sleep 20", "trap '' TERM; sleep 20"):
            with self.subTest(ending):
                self.write_launcher(ending)
                self.assertEqual(self.run_shim("reboot")[-1], "omarchy <reboot>")
        os.unlink(os.path.join(self.folder, "plugin/bin/omarchy-last-session"))
        self.assertEqual(self.run_shim("reboot"), ["omarchy <reboot>"])

    def test_the_power_action_goes_on_without_systemd(self):
        self.write_program("bin/systemd-run", "#!/bin/bash\nexit 1\n")
        self.assertEqual(self.run_shim("reboot"), ["omarchy <reboot>"])

    def test_a_second_press_leaves_the_first_one_to_finish(self):
        self.write_program("bin/systemd-run", "#!/bin/bash\nexit 1\n")
        self.write_program("bin/systemctl", "#!/bin/bash\necho active\n")
        self.assertEqual(self.run_shim("reboot"), [])
        self.assertEqual(self.done.returncode, 0)

    def test_no_app_quits_for_a_firmware_reboot_that_cannot_happen(self):
        self.write_program("bin/busctl", "#!/bin/bash\necho 's \"na\"'\n")
        self.assertEqual(self.run_shim("firmware"), ["omarchy <firmware>"])

    def test_without_hyprland_there_is_no_desktop_to_save(self):
        self.assertEqual(self.run_shim("reboot", HYPRLAND_INSTANCE_SIGNATURE=""), ["omarchy <reboot>"])

    def test_the_plugin_gets_the_environment_it_depends_on_through_the_unit(self):
        """Without Hyprland's signature it can't find the windows, and without the directories it
        would save somewhere else."""
        self.write_launcher(f'echo "$HYPRLAND_INSTANCE_SIGNATURE $XDG_STATE_HOME $PATH" >>{self.folder}/log')
        path = f"{self.folder}/bin:/usr/bin:/bin"
        self.assertEqual(self.run_shim("reboot")[1], f"this-login  {path}")
        self.assertNotIn("XDG_STATE_HOME", self.units[0])
        self.assertEqual(
            self.run_shim("reboot", XDG_STATE_HOME="/elsewhere")[1], f"this-login /elsewhere {path}"
        )

    def test_nothing_it_starts_finds_it_again(self):
        self.write_program(
            "share/bin/omarchy-system", f"#!/bin/bash\ntype -P omarchy-system >>{self.folder}/log\n"
        )
        self.write_program("bin/omarchy-system", "#!/bin/bash\n")
        self.assertEqual(self.run_shim("suspend"), [f"{self.folder}/bin/omarchy-system"])

    def test_it_finds_omarchys_script_where_omarchy_path_points(self):
        self.write_program("dev/bin/omarchy-system", self.record("dev"))
        self.assertEqual(self.run_shim("suspend", OMARCHY_PATH=f"{self.folder}/dev"), ["dev <suspend>"])

    def test_a_link_to_itself_is_not_omarchys_script(self):
        os.unlink(os.path.join(self.folder, "share/bin/omarchy-system"))
        os.makedirs(os.path.join(self.folder, "usr"))
        os.symlink(self.shim, os.path.join(self.folder, "usr/omarchy-system"))
        self.assertEqual(self.run_shim("suspend"), [])
        self.assertEqual(self.done.returncode, 127)
        self.assertIn("missing", self.done.stderr)


@unittest.skipUnless(shutil.which("lua"), "needs lua")
class Path(unittest.TestCase):
    """path.lua in plain Lua, with Hyprland's hl.env replaced by a print."""

    def run_lua(self, path):
        done = subprocess.run(
            ["lua", "-e", "hl = { env = function(name, value) print(name .. '=' .. value) end }", "-"],
            input=f"loadfile('{SHIM}/path.lua')('/plugin/shim')",
            env={"PATH": path},
            executable=shutil.which("lua"),
            capture_output=True,
            text=True,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def test_the_folder_goes_first(self):
        self.assertEqual(self.run_lua("/omarchy/bin:/usr/bin"), "PATH=/plugin/shim:/omarchy/bin:/usr/bin")

    def test_a_reload_moves_it_back_to_the_front_and_keeps_one(self):
        """Omarchy's defaults have put their own folder in front again by then."""
        self.assertEqual(
            self.run_lua("/omarchy/bin:/plugin/shim:/usr/bin"), "PATH=/plugin/shim:/omarchy/bin:/usr/bin"
        )
