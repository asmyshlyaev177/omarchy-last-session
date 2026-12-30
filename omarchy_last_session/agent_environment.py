"""The variables that decide an agent's settings, permissions and account, saved with the agent."""

from __future__ import annotations

import functools
import hashlib
import hmac
import os
import re
import secrets
from collections.abc import Callable, Collection, Iterable, Mapping

from omarchy_last_session import config, proc, state, warn
from omarchy_last_session.agent_options import SWITCH_WORDS

# What an agent that takes any provider's model reads for its account.
PROVIDERS = (
    "[A-Z0-9_]+_(API_KEY|API_TOKEN|AUTH_TOKEN|BASE_URL)|(AICORE|AWS|AZURE|CLOUDFLARE|DATABRICKS|GCLOUD|GH"
    "|GITHUB|GITLAB|GOOGLE|HF|OLLAMA|SNOWFLAKE|VERTEX)_"
)
# Every variable of an agent's own and of its provider, by how its name starts, so nothing depends
# on knowing which of them limits it. Read from the programs of 2026-12-30.
OWN = {
    "agy": "AGY_|ANTIGRAVITY_|GEMINI_|GOOGLE_",
    "amp": "AMP_",
    "claude": (
        "CLAUDE_|ANTHROPIC_|API_|AWS_|AZURE_|BASH_|CLOUD_ML_|DISABLE_|ENABLE_|GOOGLE_|MAX_|MCP_|USE_|VERTEX_"
    ),
    "codex": f"CODEX_|OPENAI_|{PROVIDERS}",
    "copilot": "COPILOT_|GH_|GITHUB_",
    "crush": f"CRUSH_|{PROVIDERS}",
    "cursor-agent": "CURSOR_",
    "devin": "DEVIN_",
    "dsh": "DSH_|DEEPSEEK_",
    "freebuff": "FREEBUFF_|CODEBUFF_",
    "grok": f"GROK_|XAI_|{PROVIDERS}",
    "hermes": f"HERMES_|{PROVIDERS}",
    "kilo": f"KILO_|OPENCODE_|{PROVIDERS}",
    "kimi": "KIMI_|MOONSHOT_",
    "mcode": "MCODE_|MINIMAX_",
    "muse": "MUSE_",
    "omp": f"OMP_|PI_|{PROVIDERS}",
    "openclaw": "OPENCLAW_",
    "opencode": f"OPENCODE_|{PROVIDERS}",
    "ori": "ORI_|OPENROUTER_",
    "pi": f"PI_|{PROVIDERS}",
    "qwen": f"QWEN_|{PROVIDERS}",
}
# Where an agent looks when no variable of its own says it, the account Omarchy's wrapper pins, and
# a file that bash reads before each command an agent runs in it.
SHARED = "BASH_ENV|HOME|XDG_CONFIG_HOME|XDG_DATA_HOME|XDG_STATE_HOME|OMARCHY_AGENT_[A-Z]+_HOME"
# What reaches the network and the commands of any program, a guard in front of them included.
AROUND = (
    "PATH|NODE_EXTRA_CA_CERTS|NODE_OPTIONS|NODE_TLS_REJECT_UNAUTHORIZED|SSL_CERT_DIR|SSL_CERT_FILE"
    "|(?i:(all|http|https|no)_proxy)"
)
SECRET = re.compile(r"AUTH|COOKIE|CREDENTIAL|HEADER|KEY|PASS|PAT(_|$)|PWD|SECRET|TOKEN(?!S)")
# A word that is no key, or a server's address without a password, path or query that could be one.
WORD = re.compile(r"(?!.*//)[\w.,:+/-]*")
ADDRESS = re.compile(r"https?://[\w.-]+(:\d+)?(/v\d+)?/?")
KEY_LIKE = re.compile(r"[A-Za-z0-9]{20}|(?=[\w-]*[A-Z])(?=[\w-]*[a-z])(?=[\w-]*\d)[\w-]{20}")
SETTING = re.compile(r"(\w+)([=~])(.*)", re.DOTALL)
KEY_FILE = "agent-variables.key"


class ChangedError(Exception):
    """A setting the agent ran with that this login does not have. Says which."""


def is_own_setting(agent: str, name: str) -> bool:
    return re.fullmatch(f"{SHARED}|({OWN[agent]}).*", name) is not None and name.isidentifier()


def is_setting(agent: str, name: str) -> bool:
    return is_own_setting(agent, name) or re.fullmatch(AROUND, name) is not None


def read_own_settings(agent: str, pid: int) -> dict[str, str]:
    return {name: value for name, value in proc.read_environ(pid).items() if is_own_setting(agent, name)}


def read_settings(agent: str, pid: int, public: Collection[tuple[str, str]] = ()) -> list[str] | None:
    """name=value for each setting pid has, or name~digest for one that is not to be written down:
    the command line it goes on can be read by every user. public ones are on such a line already.
    None when they cannot be read."""
    environ = proc.read_environ(pid)
    settings: list[str] = []
    for name, value in sorted(environ.items()):
        if not is_setting(agent, name):
            continue
        is_public = (name, value) in public and not SECRET.search(name)
        try:
            is_written = is_public or is_plain(name, value)
            settings.append(f"{name}={value}" if is_written else f"{name}~{digest(name, value)}")
        except OSError as e:
            warn(f"an agent is not saved, since its {name} cannot be compared later: {e}")
            return None
    return settings or None


def is_plain(name: str, value: str) -> bool:
    if not value or name == "PATH" or (os.path.isabs(value) and os.path.exists(value)):
        return True
    if SECRET.search(name) or KEY_LIKE.search(value):
        return False
    is_word = value.lower() in SWITCH_WORDS or WORD.fullmatch(value) is not None
    return is_word or ADDRESS.fullmatch(value) is not None


def digest(name: str, value: str) -> str:
    """Tells whether a later login has the same value. Keyed, or a short password could be guessed."""
    text = f"{name}\0{value}".encode(errors="surrogateescape")
    return hmac.new(read_key(), text, hashlib.sha256).hexdigest()


def read_key() -> bytes:
    path = os.path.join(config.STATE_DIR, KEY_FILE)
    if not os.path.exists(path):
        fresh = state.create_private(f"{KEY_FILE}.", ".tmp", secrets.token_hex(32))
        try:
            os.link(fresh, path)
        except FileExistsError:
            pass  # another save made it first
        finally:
            os.unlink(fresh)
    with state.open_private(path) as f:
        key = f.read().strip()
    if len(key) != 64:
        # A power loss can leave it empty, and digests under such a key can be guessed.
        os.unlink(path)
        raise OSError(f"{path} was damaged, and is made again at the next save")
    return key.encode()


def apply_settings(
    agent: str,
    settings: list[str],
    login: Mapping[str, str],
    read_shell: Callable[[], Mapping[str, str]],
) -> dict[str, str]:
    """The login's environment with the agent's settings as they were saved, and no others. A key can
    also be one that only the user's shell sets."""
    environ = {name: value for name, value in login.items() if not is_setting(agent, name)}
    # A shell can take seconds, so it is asked once for all of the keys.
    sources = (lambda: login, functools.lru_cache(maxsize=None)(read_shell))
    for setting in settings:
        match = SETTING.fullmatch(setting)
        if match is None:
            raise ChangedError(f"{setting} is no setting")
        name, kind, value = match.groups()
        environ[name] = value if kind == "=" else find_same(name, value, sources)
    return environ


def find_same(name: str, saved: str, sources: Iterable[Callable[[], Mapping[str, str]]]) -> str:
    for read in sources:
        value = read().get(name)
        if value is not None and hmac.compare_digest(digest(name, value), saved):
            return value
    raise ChangedError(f"{name} is not what it ran with")
