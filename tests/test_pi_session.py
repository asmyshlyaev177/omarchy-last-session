"""The optional pi extension, run by a Node that reads TypeScript, as pi's own does."""

import json
import os
import pathlib
import shutil
import stat
import subprocess
import tempfile
import unittest

EXTENSION = pathlib.Path(__file__).parent.parent / "extensions" / "pi-session.ts"
SESSION = "22222222-2222-7222-8222-222222222222"
# Loads the extension the way pi does and sends it each event in turn, printing the record after it.
HOST = """
import { existsSync, readFileSync } from "node:fs";
const [extension, events] = process.argv.slice(1);
const handlers = {};
(await import(extension)).default({ on: (name, handler) => (handlers[name] = handler) });
const record = `${process.env.XDG_RUNTIME_DIR}/omarchy-last-session/pi/${process.pid}`;
const seen = [Object.keys(handlers).length];
for (const [name, event, id] of JSON.parse(events)) {
  await handlers[name](event, { sessionManager: { getSessionId: () => id } });
  seen.push(existsSync(record) ? readFileSync(record, "utf8") : null);
}
console.log(JSON.stringify(seen));
"""


def reads_typescript():
    node = shutil.which("node")
    if node is None:
        return False
    probe = subprocess.run([node, "-p", "process.features.typescript"], capture_output=True, text=True)
    return probe.stdout.strip() in ("strip", "transform")


@unittest.skipUnless(reads_typescript(), "needs a Node that reads TypeScript")
class PiSession(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = directory.name

    def send(self, *events, **environ):
        environ = {"PATH": os.environ["PATH"], "XDG_RUNTIME_DIR": self.runtime, **environ}
        command = ["node", "--input-type=module", "-e", HOST, EXTENSION.as_uri(), json.dumps(events)]
        done = subprocess.run(command, env=environ, capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)[1:] if events else json.loads(done.stdout)

    def test_the_record_follows_the_session_and_goes_when_pi_quits(self):
        other = SESSION.replace("2", "3")
        self.assertEqual(
            self.send(
                ("session_start", {}, SESSION),
                ("session_shutdown", {"reason": "new"}, SESSION),
                ("session_start", {}, other),
                ("session_shutdown", {"reason": "quit"}, other),
            ),
            [SESSION, SESSION, other, None],
        )

    def test_the_record_is_this_users_alone(self):
        self.send(("session_start", {}, SESSION))
        folder = pathlib.Path(self.runtime, "omarchy-last-session", "pi")
        (record,) = folder.iterdir()
        self.assertEqual([stat.S_IMODE(path.stat().st_mode) for path in (folder, record)], [0o700, 0o600])

    def test_a_record_that_cannot_be_written_does_not_stop_pi(self):
        pathlib.Path(self.runtime, "omarchy-last-session").touch()
        self.assertEqual(self.send(("session_start", {}, SESSION)), [None])

    def test_without_a_runtime_directory_it_does_nothing(self):
        self.assertEqual(self.send(XDG_RUNTIME_DIR=""), [0])
