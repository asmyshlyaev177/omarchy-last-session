"""The options an agent was started with, which say what it may do, apart from its prompt and session."""

from __future__ import annotations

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
        **takes(0, "--dangerously-skip-permissions --no-server --sandbox --server"),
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
            " --no-memory --no-plan --no-subagents",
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
    "opencode": OPENCODE_DROPPED,
    "pi": {**takes(0, "--continue -c --resume -r"), **takes(1, "--fork --name -n --session --session-id")},
}

# What moves the agent's process to a directory. Codex's -C leaves the process where it was.
MOVES: dict[str, dict[str, Arity]] = {"copilot": takes(1, "-C"), "grok": takes(1, "--cwd")}


def keep(agent: str, args: list[str]) -> list[str] | None:
    """args without the prompt and the choice of session. None when an option is unknown or lacks
    its value: it may have been a limit, and without it the agent could do more than before."""
    kept: list[list[str]] = []
    arities: dict[str, Arity] = {**KEPT[agent], **DROPPED[agent]}
    for name, group in group_arguments(args, arities):
        if not name.startswith("-"):
            continue
        if name not in arities or lacks_value(group, arities):
            return None
        if name in KEPT[agent]:
            kept.append(group)
    # A wrapper adds its own at every start. Of two values the last one counts, so that one stays.
    return [arg for i, group in enumerate(kept) if group not in kept[i + 1 :] for arg in group]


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
    return len(group) < 2 or group[1].startswith("--") or group[1] in arities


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
