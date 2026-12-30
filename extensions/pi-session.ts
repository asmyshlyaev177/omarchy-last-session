// omarchy-last-session: record which session this pi process shows, so a restored
// terminal reopens the same one. The record lives in the runtime directory, which
// a reboot clears, and names nothing but the session ID. Nothing leaves this machine.
import { mkdirSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";

export default function (pi: any) {
  const runtime = process.env.XDG_RUNTIME_DIR;
  if (!runtime) return;
  const dir = join(runtime, "omarchy-last-session", "pi");
  const record = join(dir, String(process.pid));

  pi.on("session_start", async (_event: unknown, ctx: any) => {
    try {
      const id = ctx.sessionManager.getSessionId();
      if (!id) return;
      mkdirSync(dir, { recursive: true, mode: 0o700 });
      writeFileSync(record, String(id), { mode: 0o600 });
    } catch {
      // Restore falls back to matching session files by time.
    }
  });

  pi.on("session_shutdown", async (event: { reason?: string }) => {
    if (event.reason !== "quit") return;
    try {
      rmSync(record, { force: true });
    } catch {
      // A stale record names a process that is gone, which restore never reads.
    }
  });
}
