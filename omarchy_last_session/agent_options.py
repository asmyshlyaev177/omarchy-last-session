"""The options an agent was started with, which say what it may do, apart from its prompt and session."""

from __future__ import annotations

import os
import re
from collections.abc import Iterator, Mapping
from typing import Literal

# How many values an option takes: "?" is one it can go without, "+" and "*" are all up to the
# next option, at least one or none. A "switch" takes only a word that turns it on or off.
Arity = Literal[0, 1, "?", "+", "*", "switch"]
SWITCH_WORDS = {"true", "1", "y", "yes", "on", "false", "0", "n", "no", "off"}


def takes(arity: Arity, names: str) -> dict[str, Arity]:
    return {name: arity for name in names.split()}


# OpenCode, and Kilo, which is built on it.
OPENCODE_KEPT: dict[str, Arity] = {
    **takes("switch", "--auto --mdns --mini --no-replay --print-logs --pure --standalone"),
    **takes(1, "--agent --hostname --log-level --mdns-domain --model -m --port --replay-limit --server"),
    **takes("+", "--cors"),
}
OPENCODE_DROPPED: dict[str, Arity] = {
    **takes("switch", "--cloud-fork --continue -c --fork"),
    **takes(1, "--prompt --session -s"),
}
# Read from each program's --help: Antigravity 1.6.4, Claude Code 2.1.358, Codex 0.180.0,
# Copilot 1.0.129, Grok 1.0.116, Kilo 7.11.3, OpenCode 2.6.7, pi 1.11.0 (2026-12-30).
KEPT: dict[str, dict[str, Arity]] = {
    "agy": {
        **takes(0, "--dangerously-skip-permissions --no-server --sandbox"),
        **takes(1, "--add-dir --agent --effort --log-file --mode --model --project --settings"),
    },
    "claude": {
        **takes(
            0,
            "--allow-dangerously-skip-permissions --ax-screen-reader --bare --brief --chrome"
            " --dangerously-skip-permissions --disable-slash-commands"
            " --exclude-dynamic-system-prompt-sections --ide --no-chrome --restricted --safe-mode"
            " --strict-mcp-config --verbose",
        ),
        **takes(
            1,
            "--agent --agents --append-system-prompt --append-system-prompt-file --autocompact"
            " --debug-file --effort --fallback-model --model --permission-mode --plugin-dir --plugin-url"
            " --remote-control-session-name-prefix --setting-sources --settings --system-prompt"
            " --system-prompt-file --system-prompt-snapshot",
        ),
        **takes("?", "--debug -d --prompt-suggestions --remote-control"),
        **takes(
            "+",
            "--add-dir --allowed-tools --allowedTools --betas --disallowed-tools --disallowedTools"
            " --mcp-config --tools",
        ),
    },
    "codex": {
        **takes(
            0,
            "--approve-for-me --dangerously-bypass-approvals-and-sandbox --dangerously-bypass-hook-trust"
            " --no-alt-screen --no-daemon --oss --search --strict-config",
        ),
        **takes(
            1,
            "--add-dir --ask-for-approval -a --cd -C --config -c --disable --enable --local-provider"
            " --model -m --profile -p --remote --remote-auth-token-env --sandbox -s",
        ),
    },
    "copilot": {
        **takes(
            0,
            "--allow-all --allow-all-mcp-server-instructions --allow-all-paths --allow-all-tools"
            " --allow-all-urls --autopilot --banner --blind --disable-builtin-mcps"
            " --disable-client-telemetry --disallow-temp-dir --enable-all-github-mcp-tools --no-ask-user"
            " --no-auto-update --no-color --no-custom-instructions --plan --sandbox --screen-reader"
            " --sync-session --yolo",
        ),
        **takes(
            1,
            "-C --add-dir --add-github-mcp-tool --add-github-mcp-toolset --additional-mcp-config --agent"
            " --auto-tier --context --disable-mcp-server --enable-mcp-server --log-dir --log-level"
            " --max-ai-credits --max-autopilot-continues --mcp-github-auth --mode --model --plugin-dir"
            " --reasoning-effort --stream",
        ),
        **takes(
            "*",
            "--allow-tool --allow-url --available-tools --deny-tool --deny-url --excluded-tools"
            " --secret-env-vars",
        ),
    },
    "grok": {
        **takes(
            0,
            "--always-approve --debug --disable-web-search --fullscreen --minimal --no-alt-screen"
            " --no-leader --no-memory --no-plan --no-subagents",
        ),
        **takes(
            1,
            "--add-dir --agent --agents --allow --allowed-tools --allowedTools --cwd --debug-file --deny"
            " --disallowed-tools --disallowedTools --effort --leader-socket --max-turns --model -m"
            " --permission-mode --reasoning-effort --rules --sandbox --system-prompt --system-prompt-file"
            " --system-prompt-override --tools",
        ),
    },
    "kilo": OPENCODE_KEPT,
    "opencode": OPENCODE_KEPT,
    "pi": {
        **takes(
            0,
            "--approve -a --no-approve -na --no-builtin-tools -nbt --no-context-files -nc --no-extensions"
            " -ne --no-mcp --no-prompt-templates -np --no-session --no-skills -ns --no-themes --no-tools"
            " -nt --offline --verbose",
        ),
        **takes(
            1,
            "--agent-dir --append-system-prompt --exclude-tools -xt --extension -e --model --models"
            " --prompt-template --provider --session-dir --skill --system-prompt --theme --thinking"
            " --tools -t --tui-mode --use-theme",
        ),
    },
    # What Omarchy 4.6.2 starts those with that cannot resume.
    "amp": takes(0, "--dangerously-allow-all"),
    "crush": takes(0, "--yolo"),
    "cursor-agent": takes(0, "--disable-auto-update --trust --yolo"),
    "devin": takes(1, "--permission-mode --respect-workspace-trust"),
    "dsh": {},
    "freebuff": {},
    "hermes": takes(0, "--tui --yolo"),
    "kimi": takes(0, "--yolo"),
    "mcode": {},
    "muse": takes(1, "--approval-mode"),
    "omp": takes(0, "--auto-approve"),
    "openclaw": {},
    "ori": {},
    "qwen": takes(0, "--yolo"),
}
# The prompt, the choice of session, and what was done once at the start or is in the agent's own
# settings since.
DROPPED: dict[str, dict[str, Arity]] = {
    "agy": {**takes(0, "--continue -c"), **takes(1, "--conversation --prompt-interactive --resume -i -r")},
    "claude": {
        **takes(0, "--continue -c --fork-session"),
        **takes(1, "--name -n --session-id"),
        **takes("?", "--from-pr --resume -r"),
        **takes("+", "--file"),
    },
    "codex": {**takes(0, "--all --include-non-interactive --last"), **takes("+", "--image -i")},
    "copilot": {
        **takes(0, "--continue --experimental --no-bash-env --no-experimental --no-mouse"),
        **takes(1, "--interactive -i --name -n --prompt -p --session-id"),
        **takes("?", "--bash-env --mouse --resume -r"),
    },
    "grok": {
        **takes(0, "--continue -c --fork-session --restore-code"),
        **takes(1, "--session-id -s"),
        **takes("?", "--fork --resume -r"),
    },
    "kilo": OPENCODE_DROPPED,
    "opencode": {**OPENCODE_DROPPED, **takes(1, "-p")},
    "pi": {**takes(0, "--continue -c --resume -r"), **takes(1, "--fork --name -n --session --session-id")},
    "hermes": takes(1, "--query"),
    "openclaw": takes(1, "--message"),
    "ori": {**takes(0, "--interactive"), **takes(1, "--prompt")},
    "qwen": takes(1, "--prompt-interactive"),
}
# The word some start with, which opens what the window shows.
OPENS: dict[str, str] = {"dsh": "web", "hermes": "chat", "openclaw": "tui", "ori": "code"}
# A word that does something else than to open the agent, which a prompt can begin with as well.
# Codex's resume and fork choose a session. From each --help, as the options are.
COMMANDS: dict[str, set[str]] = {
    "agy": set(
        "acp agent agents agentview changelog conversations help install login logout mcp mic-serve models"
        " plugin plugins remote-control server update usage".split()
    ),
    "claude": set(
        "accept-program agents attach auth auto-mode bridge daemon doctor gateway import install kill logs"
        " mcp plugin plugins purge rc remote remote-control respawn rm self-hosted-runner setup-token stop"
        " sync ultrareview update upgrade".split()
    ),
    "codex": set(
        "agents app-server archive completion debug delete doctor e exec exec-server features help login"
        " logout mcp migrate-nfs-db migrate-rollouts plugin queue remote-control review sandbox unarchive"
        " update".split()
    ),
    "copilot": set(
        "app completion config help init instruction login lsp mcp memories plugin sandbox sessions skill"
        " update version workflow".split()
    ),
    "grok": set(
        "agent clone completions dashboard disk-usage doctor du export help inspect leader login logout mcp"
        " memory models plugin sessions setup trace update usage v version worker worktree wrap".split()
    ),
    "kilo": set(
        "account acp agent attach auth auto cloud completion config console daemon db debug export github"
        " help import mcp models plug plugin pr profile providers remote roll-call run serve session stats"
        " uninstall upgrade worktree".split()
    ),
    "opencode": set(
        "acp api auth debug machine mcp mini models pair plugin reload run serve service session stats"
        " uninstall update upgrade".split()
    ),
    "pi": set("auth config install list mcp remove uninstall update".split()),
}
# What keeps an agent off a server that windows share, whose settings are those of the window that
# started it. Not added beside an option that names the server.
OWN_SERVER = {"agy": "--no-server", "codex": "--no-daemon", "grok": "--no-leader", "opencode": "--standalone"}
NAMED_SERVER = {"--remote", "--server"}
WRITES = {"--debug-file", "--leader-socket", "--log-dir", "--log-file"}
CODEX_PROFILE = {"--profile", "-p"}
# Every way to name the session to open, and to open a copy of it, which has an ID of its own.
SESSIONS = {
    "agy": {"--conversation", "--resume", "-r"},
    "claude": {"--resume", "--session-id", "-r"},
    "copilot": {"--resume", "--session-id", "-r"},
    "grok": {"--resume", "--session-id", "-r", "-s"},
    "kilo": {"--session", "-s"},
    "opencode": {"--session", "-s"},
    "pi": {"--session", "--session-id"},
}
FORKS = {"--cloud-fork", "--fork", "--fork-session"}

# What moves the agent's process to a directory, where it is started again. Codex's -C leaves the
# process where it was.
MOVES: dict[str, dict[str, Arity]] = {"copilot": takes(1, "-C"), "grok": takes(1, "--cwd")}


def keep(agent: str, args: list[str]) -> list[str] | None:
    """args without the prompt and the choice of session. None when they do something else than to
    open the agent, or when an option is unknown or lacks its value: it may have been a limit, and
    without it the agent could do more than before."""
    kept: list[list[str]] = []
    arities: dict[str, Arity] = {**KEPT[agent], **DROPPED.get(agent, {})}
    words = [group[0] for name, group in group_arguments(args, arities) if not name.startswith("-")]
    if not opens_agent(agent, words):
        return None
    for name, group in group_arguments(args, arities):
        if not name.startswith("-"):
            if group[0] == OPENS.get(agent):
                kept.append(group)
            continue
        if name not in arities or lacks_value(group, arities):
            return None
        if name in KEPT[agent]:
            kept.append(group)
    # A wrapper adds its own at every start. Of two values the last one counts, so that one stays.
    return [arg for i, group in enumerate(kept) if group not in kept[i + 1 :] for arg in group]


def opens_agent(agent: str, words: list[str]) -> bool:
    if agent in COMMANDS:
        return not words or words[0] not in COMMANDS[agent]
    # The commands of the others are not known, so theirs is the one Omarchy gives. Cursor's names
    # what it opens anyway, before a prompt.
    return not words or words == [OPENS.get(agent, "agent" if agent == "cursor-agent" else "")]


def use_own_server(agent: str, options: list[str]) -> list[str]:
    """options with the one that keeps the agent off a shared server."""
    names = {option.partition("=")[0] for option in options}
    flag = OWN_SERVER.get(agent)
    if flag is None or names & NAMED_SERVER:
        return options
    return [flag, *drop(options, {flag: KEPT[agent][flag]})]


def get_session(agent: str, args: list[str]) -> str | None:
    """The session an option chose, which is not always the one on screen."""
    chosen = None
    for name, group in group_arguments(args, {**KEPT[agent], **DROPPED.get(agent, {})}):
        if name in FORKS:
            return None
        if name in SESSIONS.get(agent, ()):
            chosen = group[1] if len(group) > 1 else group[0].partition("=")[2]
    return chosen or None


def find_paths(agent: str, args: list[str], directory: str, environ: Mapping[str, str]) -> list[str]:
    """The files and directories that options name, as they are found from directory."""
    arities: dict[str, Arity] = {**KEPT[agent], **DROPPED.get(agent, {})}
    home = environ.get("HOME", "")
    found: list[str] = []
    for name, group in group_arguments(args, arities):
        if name not in KEPT[agent] or name in WRITES:
            continue
        for value in group[1:] or [group[0].partition("=")[2]]:
            if agent == "codex" and name in CODEX_PROFILE:
                value = os.path.join(environ.get("CODEX_HOME") or f"{home}/.codex", f"{value}.config.toml")
            found += list_existing(re.sub("^@?~(?=/)", lambda _: home, value).lstrip("@"), directory)
    return found


def list_existing(value: str, directory: str) -> list[str]:
    """value when it is a file or a directory, or the ones it lists. A plain word is one only by
    chance, like a model's name."""
    for parts in ([value], re.split("[:,]", value)):
        paths = [os.path.join(directory, part) for part in parts if re.search("[/.]", part)]
        existing = [path for path in paths if os.path.isfile(path) or os.path.isdir(path)]
        if existing:
            return existing
    return []


def group_arguments(args: list[str], arities: Mapping[str, Arity]) -> Iterator[tuple[str, list[str]]]:
    """(name, the argument and its values) for each one, up to a prompt after --."""
    start = 0
    while start < len(args) and args[start] != "--":
        name, attached, _ = args[start].partition("=")
        end = start + 1 if attached else find_end(args, start, arities.get(name))
        yield name, args[start:end]
        start = end


def find_end(args: list[str], start: int, arity: Arity | None) -> int:
    end = start + 1
    if not arity:
        return end
    if arity == "switch":
        return end + 1 if args[end : end + 1] and args[end] in SWITCH_WORDS else end
    if arity in (1, "+"):
        end += 1
    if arity == 1:
        return end
    last = start + 2 if arity == "?" else len(args)
    while end < min(last, len(args)) and not args[end].startswith("-"):
        end += 1
    return end


def lacks_value(group: list[str], arities: Mapping[str, Arity]) -> bool:
    """Whether an option that needs a value has none, or another option in its place: Kilo reads
    that as an option, and the others as the value."""
    if arities[group[0].partition("=")[0]] not in (1, "+") or "=" in group[0]:
        return False
    return len(group) < 2 or group[1].startswith("--") or group[1].partition("=")[0] in arities


def drop(args: list[str], arities: Mapping[str, Arity]) -> list[str]:
    """args without the given options and their values, and without a prompt after --."""
    return [arg for name, group in group_arguments(args, arities) if name not in arities for arg in group]


def get_value(args: list[str], option: str) -> str | None:
    for flag, value in zip(args, args[1:] + [""]):
        if flag == "--":
            break
        if flag.startswith(option + "="):
            return flag.split("=", 1)[1] or None
        if flag == option and value and not value.startswith("-"):
            return value
    return None
