# omarchy-last-session

Session restore for [Omarchy](https://omarchy.org): saves the windows you have open and brings them back after a reboot, shutdown, logout or crash. An Omarchy shell plugin for Hyprland 0.55+.

Windows with a replayable launcher are restored on their saved workspace and monitor. Apps with built-in session support can also recover their own tabs or documents. Floating windows keep their position and size. On ordinary ungrouped, non-fullscreen workspaces using rightward Scrolling, tiled columns, widths and stacks are also restored when all tiles are present. If a tile had focus when saved, its focus and the viewport are restored too. Pinned, fullscreen and grouped windows come back in that state, and a group keeps its tab order and the tab it showed. Terminals reopen in their last working directory, browsers keep their tabs, and web apps opened from a Chromium browser come back as their own windows. Game Vibes Studio opens through Omarchy’s launcher so its local server gets a fresh start, and another app can be given a launcher under `[launchers]` in the config file. Saving is automatic, so there is no save step before you power off.

Python 3.9, standard library only. No compositor patches and no extra daemons.

## Install

Needs Omarchy 4 (Quattro) or newer.

```sh
omarchy plugin add https://github.com/asmyshlyaev177/omarchy-last-session.git --enable
```

It then saves a snapshot whenever a window opens, closes or moves, and restores it two seconds after the shell starts on your next login.

If the command ends with `omarchy-shell is not responding`, the plugin is installed but may be left disabled. Check `omarchy plugin list` and run `omarchy plugin enable io.github.asmyshlyaev177.last-session`.

### Leave some windows out

Add the classes your own autostart already launches to `exclude` in `~/.config/omarchy/last-session.ini`, which the plugin writes the first time it runs:

```ini
exclude = my-autostarted-app, another-class
```

Find a window's class with `hyprctl clients -j | jq '.[].class'`. The change takes effect within a minute. The other keys are under Configuration below, with the menu entry that opens the file.

## Update

```sh
omarchy plugin update io.github.asmyshlyaev177.last-session
```

After this update, leave the desktop running for at least 90 seconds and check that a fresh snapshot was written before logging out. Older snapshots fail the stricter replay checks.

## Remove

```sh
omarchy plugin remove io.github.asmyshlyaev177.last-session
rm -r ~/.local/state/omarchy-last-session ~/.config/omarchy/last-session.ini
```

Whatever you added by hand stays: the power menu actions, the lines in your Hyprland config, which do nothing while the plugin is gone, and the menu entry below, which hides itself then.

### What it writes

Its own state directory, `~/.local/state/omarchy-last-session`, its config file, `~/.config/omarchy/last-session.ini`, written once with the defaults, and one file belonging to another app: before relaunching a Chromium-based browser it sets `profile.exit_type` to `Normal` in each profile's `Preferences`, because Chromium will not restore tabs after what it recorded as a crash. Nothing else in that file changes.

The state directory holds the command line of each window, so a token written into an agent's option, such as inline JSON for `--mcp-config`, is stored there too. Only your user can read those files. A key in an agent's variable is not stored, only a digest that tells whether the next login has the same one.

## Let apps save before the power goes

Omarchy closes every window, one at a time, about two seconds before it powers off. Most apps hold the shutdown themselves for as long as they need. A Chromium-based browser forgets each window that closes while another of its windows is still open, and VS Code remembers only the last window closed. Both keep every window when they are told to quit first, which is what the plugin's rows for the Omarchy menu do. Print them with:

```sh
~/.config/omarchy/plugins/io.github.asmyshlyaev177.last-session/bin/omarchy-last-session menu
```

Paste what it prints inside the outer braces of `~/.config/omarchy/extensions/omarchy-menu.jsonc`. If the file does not exist, create it with the rows between `{` and `}`. The menu reloads the file on save.

Each power row is a copy of Omarchy's own Logout, Reboot or Shutdown row, with the same icon and label, whose action runs the plugin's `shutdown` first. The guard in each action means the plugin being removed changes nothing: the row skips straight to powering off. Leave suspend and hibernate alone, they resume the live session. Use the configured power menu rows to take the shutdown snapshot and begin the power action together. Other exit paths use the latest snapshot written by the daemon, unless you also set up [the next section](#the-reboot-after-an-update). After `shutdown` captures the desktop, automatic saves pause for that Hyprland session so closing apps cannot overwrite the snapshot. If you cancel the power action and keep working, automatic saves resume after five minutes, or at once when you run the plugin’s `save` command. Another power action within those five minutes keeps the first snapshot too, because the first attempt may have closed your windows; run `save` before it if you want the desktop as it is then. `last-shutdown.json` is a diagnostic copy. The remaining row opens the config file, as described under [Open it from the Omarchy menu](#open-it-from-the-omarchy-menu).

### The reboot after an update

The rows above cover the menu. After a kernel update, `omarchy update` offers a reboot of its own, which skips them. The plugin can stand in front of the command that both of them call. Print the lines for that with:

```sh
~/.config/omarchy/plugins/io.github.asmyshlyaev177.last-session/bin/omarchy-last-session hyprland
```

Paste them at the end of `~/.config/hypr/hyprland.lua`, after the line that loads Omarchy's defaults, then log out and in. From then on `omarchy-system logout`, `reboot`, `firmware` and `shutdown` run the plugin's `shutdown` first, wherever they are called by that name. That includes the menu, so the power rows are no longer needed. Keeping them does no harm.

It needs Omarchy 4.5.0 or newer. If saving fails or takes longer than 30 seconds, Omarchy's own script runs anyway. `omarchy reboot`, `omarchy system reboot` and `systemctl reboot` don't look the command up on `PATH`, so they use the latest snapshot written by the daemon. If you reset your Hyprland config, paste the lines again.

To check it, run `type -P omarchy-system` in a terminal you opened after logging in. It prints a path that ends in `last-session/shim/omarchy-system`.

## What comes back

The plugin reopens windows. What is inside them comes from each app's own persistence:

| App | What comes back |
| --- | --- |
| Firefox, Zen, Brave, Chromium, Chrome, Edge | tabs, even after Omarchy killed them |
| sioyek, okular, zathura | the document, at the last page |
| Obsidian | the last open vaults |
| VS Code | its own windows and the folders open in them |
| Dolphin | open tabs, with *Settings → Startup → "same locations as when closed"* |
| kitty | its OS windows, tabs, splits, directories, and the TUI or agent in each pane, with remote control on |
| a terminal | the shell's last directory, or a TUI (`yazi`, `nvim`, `vim`, `btop`, `htop`, `ranger`, `lf`) in its own |
| Claude Code, Codex, Antigravity, Grok, GitHub Copilot, pi | the conversation, on a local model too, whether opened from Omarchy's menu or typed in a terminal |

Terminals supported out of the box: ghostty, kitty, foot, alacritty. Another is one line under `[terminals]` in the config file.

Turning kitty's remote control on is what lets it describe its tabs and splits:

```conf
allow_remote_control socket-only
listen_on unix:${XDG_RUNTIME_DIR}/kitty-{kitty_pid}
```

Use a socket file as above, not an `@` name: a sandboxed app can reach an `@` socket but not this file.

pi comes back to its conversation with an extension that notes each window's session ID in `$XDG_RUNTIME_DIR`. Without it, pi opens its list of conversations. Add it with:

```sh
mkdir -p ~/.pi/agent/extensions
ln -s ~/.config/omarchy/plugins/io.github.asmyshlyaev177.last-session/extensions/pi-session.ts ~/.pi/agent/extensions/omarchy-last-session.ts
```

Delete that link when you remove the plugin.

## Limits

- Dwindle rebuilds ordinary tiled workspaces from the saved rectangles. Missing tiles give their space to neighbours. Extra and fullscreen tiles are placed last when rebuilding. Group bars and ambiguous splits can affect sizes. A workspace with an excluded tile or a tile already open at login keeps its current layout.
- Scrolling restores geometry on supported rightward workspaces when all saved tiles reopen and there are no extra tiles. Older snapshots gain Scrolling metadata on the next save.
- Agent recovery depends on a saved conversation that can be identified. After `/new` or a switch to another one, it is the conversation on screen that comes back. When an agent has several open and doesn't show which is on screen, it opens its own list of conversations. pi does so too without its extension, described [above](#what-comes-back). OpenCode and Kilo require an explicit `--session` ID, and come back to that one even after a switch. Recognized Omarchy launches drop the starting prompt. Other programs may replay their original arguments. Exclude those windows if they run one-off jobs. An agent reopens with the options, settings and account it ran with, in the directory it ran in, whatever a later login sets. That covers `HOME`, `XDG_CONFIG_HOME`, and every variable of the agent and its provider, such as `COPILOT_HOME`, `CLAUDE_CONFIG_DIR` or `ANTHROPIC_BASE_URL`, including the ones it did not have. `PATH` and the proxy variables are kept too.
- When the plugin can't keep all of that, the agent isn't started, and its terminal opens at a prompt in its place, with the reason where the agent was refused at login. That is the case for:
  - an option the plugin doesn't know, or pi installed with npm, which hides its options.
  - a key or token in one of those variables that neither the login nor your interactive shell sets to the same value. Keys are compared and never saved.
  - a settings directory, plugin or other path that is gone at login, such as one in `/tmp`.
  - an agent on a server that another window started with other settings. OpenCode, Codex, Antigravity and Grok reopen with a server of their own.
- A window of your own isn't reopened while an agent runs in it that a script, `bash -c` or an editor's command started, since that command would take the settings of the next login. Once the agent has quit, the window comes back with its command, like any other.
- An agent that isn't in Omarchy's agent menu is a program like any other: its window comes back with the command it was started with, and the settings of that login.
- Limits changed while the agent was running are not kept.
- For Codex with a shared app server, add the `thread-id` item as the final item in `[tui].terminal_title` in the account’s Codex config (for example, `terminal_title = ["project-name", "activity", "thread-id"]`).
- Unsaved in-app state: scrollback, scroll positions, unsaved edits.
- Electron apps that restart themselves can be omitted. [Enable individual apps](#restarted-electron-apps) only if you trust them.
- A Chromium-based browser reopens the profile that was open. With several open, only one comes back: the one you started the browser with, while it is still open, else the one used last. Its tabs come from the browser's own session, so a page given on its command line isn't opened again, and a private or guest window comes back empty.
- A web app whose profile can't be determined isn't reopened, since it would open under another account.
- Windows without a replayable launcher are logged at save time. An app that takes more than thirty seconds to show a window. It is left unplaced and named in the log.
- A late replacement can still be confused with another window of the same app. Windows already grouped when they appear are left alone during pairing.
- One window from an app that serves every window from one process and reopens none of them itself, such as LibreOffice or GIMP.
- Titles and floating geometry changed in the last minute before a crash. A clean shutdown loses neither.
- A terminal that runs several windows in one process, as ghostty and kitty can, reopens one program in each window. With tabs or splits as well, some programs are left out. kitty with remote control on has neither limit.
- Same-class windows from one process are told apart by their titles, so two showing the same thing can end up in each other's places. Every pairing is logged.

Restore refuses to run when more than three windows are already open, so enabling the plugin mid-session reopens nothing. It also runs only once per Hyprland session, so a shell restart, such as the one `omarchy update` ends with, reopens nothing either. Running `restore` from a terminal still reopens the session.

## Configuration

The config file is `~/.config/omarchy/last-session.ini`. The plugin writes it the first time it runs, with every default it ships with and a comment on each, so what is in force is what the file says, and the apps it treats specially are there to add to. A saved change takes effect within a minute, with no restart. A key left out keeps its default, a section left out keeps its whole table, and a value the plugin cannot use is reported in the journal and ignored.

`[general]`:

| Key | Meaning | Default |
| --- | --- | --- |
| `exclude` | window classes never saved or restored, besides the shell's own | |
| `session_keeping` | apps that reopen their own windows: launched once per process, and sent SIGTERM by `shutdown` so they write their windows down first. Every browser under `[chromium-browsers]` is one too | `code, code-oss, code-insiders, codium` |
| `single_instance` | apps launched once for all of their windows, because a second launch joins the first, but never signalled: a SIGTERM raises a save prompt | LibreOffice, `gimp` |
| `tui_programs` | programs relaunched inside their terminal | `yazi, nvim, vim, btop, htop, ranger, lf` |
| `shells` | what a terminal runs at its prompt; it reopens in that shell's directory | `fish, zsh, bash, sh, nu` |
| `state_dir` | where snapshots are kept | `~/.local/state/omarchy-last-session` |
| `settle_delay` | seconds vanished windows stay unsaved | `10` |
| `save_interval` | seconds between saves when no window has opened, closed or moved | `60` |
| `sweep_timeout` | seconds restore waits for the windows it launched | `30` |
| `title_settle` | seconds restore waits for an app's windows to turn up and for their titles to stop changing, which is what tells a browser's windows apart | `5` |
| `max_preexisting_windows` | windows that may already be open before restore refuses to run | `3` |

Each table has one row per window class.

| Section | Row | Ships with |
| --- | --- | --- |
| `[terminals]` | `class = binary, working-directory flag[, flag that runs a program]` | kitty, foot, Alacritty, ghostty |
| `[chromium-browsers]` | `class = profile directory under ~/.config`; each gets `--restore-last-session` and the clean-exit mark, and is asked to quit first when it runs with no window, as Omarchy keeps the default browser | Brave, Chromium, Chrome, Edge |
| `[launchers]` | `class = program` that reopens the window in place of its own command line, when the program is installed | Game Vibes Studio |
| `[restarted-electron]` | `class = absolute executable path` | empty |

Lists are comma separated. Quotes around a value are dropped, `#` after a value starts a comment, and a `state_dir` that is not absolute is taken from your home. Steam and AppImages need no entry: their command lines cannot be replayed, so each is relaunched through its `.desktop` entry.

### Restarted Electron apps

This feature is off by default. To enable T3 Code, add the following section to `~/.config/omarchy/last-session.ini`, or uncomment the example in an existing section.

```ini
[restarted-electron]
com.t3tools.T3Code = /usr/lib/t3code/t3code
```

For another bundled Electron app, use its window class and the exact path shown by `readlink /proc/PID/exe` for its window process. Only trust a binary you are willing to launch directly. It starts without the original arguments, wrapper or Landlock policy. Remove its row to revoke the opt-in, even after a snapshot was taken.

### Open it from the Omarchy menu

The `setup.config.last-session` row that `menu` prints puts the file under *Setup › Config › Last Session*, where a search for "session" finds it. Its `when` guard hides the row while the plugin directory is gone. To add this row without the power rows, paste only its line. The same `config` command from a terminal opens the file in your editor too.

To skip the next restore without disabling the plugin:

```sh
touch ~/.local/state/omarchy-last-session/disabled
```

## Command line

Seven commands, which work without the shell service. `restore --login` runs at login and `daemon` after it, and a plain `restore` reopens the session whenever you ask; `save` and `shutdown` are for your own scripts; `config` opens the config file in your editor; `menu` prints the rows for your menu file, and `hyprland` the lines for your Hyprland config.

```sh
~/.config/omarchy/plugins/io.github.asmyshlyaev177.last-session/bin/omarchy-last-session save
~/.config/omarchy/plugins/io.github.asmyshlyaev177.last-session/bin/omarchy-last-session restore
```

## Troubleshooting

Everything the plugin prints reaches the journal:

```sh
journalctl --user -t omarchy-shell -b | grep omarchy-last-session
```

| Question | Where to look |
| --- | --- |
| What did restore bring back, and where did it put things? | `last-restore.json`, with each window's saved title, plus the log: each launch, each window as it turned up and changed its title, and each pairing with its scores. The log never shows a title |
| What did the last shutdown save? | `last-shutdown.json`, written by `shutdown` only |
| Nothing came back | `session.json`. An empty window list means the desktop was empty for ten seconds before shutdown |
| A window did not come back | the log names it |
| A browser window did not come back, and the log says the browser reopened its others | the browser forgot it, because Omarchy closed it before the browser quit. The rows under [Let apps save before the power goes](#let-apps-save-before-the-power-goes) prevent that |
| The power menu shows `system.shutdown` with no icon, in place of Shutdown, or a power row looks different from Omarchy's own | the rows in your menu file came from an older version of the plugin, or of Omarchy. Print them again with `menu` and replace the old ones, as under [Let apps save before the power goes](#let-apps-save-before-the-power-goes) |
| Logout, Reboot or Shutdown closes the browser and VS Code but leaves the session running | the rows in your menu file came from before Omarchy 4.5.0, and run `omarchy-system-logout` and the like, which 4.5.0 replaced with `omarchy-system logout`. Print them again with `menu` and replace the old ones |
| Is the plugin running? | `omarchy plugin list --json \| jq '.[] \| select(.id == "io.github.asmyshlyaev177.last-session")'` |

All four files live in `~/.local/state/omarchy-last-session`.

## Development

Run the unit suite in a disposable container. The shim tests exercise power actions with stand-in scripts. Use the VM for live tests on a desktop.

```sh
python3 -m unittest discover -s tests -v
uvx ruff check . && uvx ruff format --check .
uvx mypy==1.19.1                          # strict type check, settings in pyproject.toml
uvx pyright==1.1.414                      # the same with the checker Pylance runs
omarchy plugin validate .
tests/integration/run.sh                  # live, needs Podman or Docker and a DRM render node
OLS_VM=1 tests/integration/run.sh         # live in a VM, needs /dev/kvm instead of a render node
tests/integration/run.sh -k two_monitors  # one live test
```

The code is the `omarchy_last_session` package; `bin/omarchy-last-session` only starts it. `docs/development_notes.md` holds the notes for changing it.

| Module | What it holds |
| --- | --- |
| `config` | every knob, and the config file that sets some of them |
| `proc` | the `/proc` readers |
| `hypr` | `hyprctl` requests, the event socket, Lua quoting, monitor and window views |
| `relaunch` | recovery of a window's relaunch command |
| `chromium` | what a Chromium-based browser needs before it restores its tabs: the clean-exit mark, and no copy of it running with no window |
| `profiles` | Chromium web-app profile matching |
| `agents`, `agent_start`, `conversations` | which agent a window shows, what starts it again as it ran, and conversation lookup |
| `kitty` | a kitty instance's tabs and splits, rendered as a session file |
| `session` | the snapshot file, the daemon's schedule, the graceful quit at shutdown |
| `restore` | the restore pass |
| `notification` | the toast shown while restore runs, sent and taken down through Omarchy's own commands |
| `cli` | the seven commands |

The unit tests need no compositor: `/proc` and `hyprctl` are read through named functions the tests substitute. The live tests drive the plugin against a real Hyprland in a container, with stand-in apps for the shapes that break restore.

## License

MIT
