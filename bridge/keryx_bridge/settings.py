"""keryx.toml: what the speaker is made of.

The bridge's own options and its secrets are in bridge.env (voice.py). This file lists the parts that are joined to
it: the MCP servers whose tools the voice model calls (mcp.py), the clients that may use the bridge's own MCP server
(mcpserver.py), which music providers are on (music.py), and which agent the voice model hands work to (the package
`agents`). It sits beside the config
file (~/.config/keryx/keryx.toml on an installed bridge, beside the repository's .env in a development checkout), or
where KERYX_SETTINGS says:

    [mcp.hue]                                  an MCP server for the voice model, by the name its tools go under
    url = "http://127.0.0.1:4830/mcp"          its Streamable HTTP endpoint
    token_env = "HUEMCP_TOKEN"                 the setting (bridge.env) with its bearer token, if it wants one
    tools = ["get_home", "set_*"]              what the model may call, by name or pattern; nothing else is offered
    context = ["get_home"]                     called without arguments as a conversation starts, for the prompt
    hint = "The lights at home"                what it is for, for the prompt
    timeout = 10                               s an answer may take

    [clients.hermes]                           who may use the bridge's own MCP server, by name
    token_env = "KERYX_CLIENT_HERMES_TOKEN"    the setting (bridge.env) with the token it sends

    [agent]                                    whom the voice model hands the work it cannot do itself
    kind = "hermes"                            or "none": a speaker without an agent. Without the table: the agent
                                               bridge.env has settings of, else none. Read when the bridge starts

    [music]
    providers = ["spotify", "mpris"]           the music providers that are on (the package providers), in order of
                                               preference; without the key, every one that can work on this machine

No secret is written here: a table names the setting that holds its token, and that setting stays in bridge.env. The
file is read again whenever it changes, without a restart (a token's value is read when the bridge starts). A file
that cannot be read stops nothing: what was read before it changed stays, and the log says what is wrong with it.
One wrong table is left out, the rest is used.
"""

import json
import os
import pathlib
import re
import secrets
import tomllib

from .voice import CONFIG, config_path, env, log

SECTIONS = ("mcp", "clients", "agent", "music")
EXAMPLE = "bridge/keryx.toml.example"


def settings_path():
    """Where the settings file is: KERYX_SETTINGS, else keryx.toml beside the config file."""
    if given := env("KERYX_SETTINGS", ""):
        return config_path(given)
    if CONFIG is not None:
        return CONFIG.parent / "keryx.toml"
    config_home = pathlib.Path(os.environ.get("XDG_CONFIG_HOME") or pathlib.Path.home() / ".config")
    return config_home / "keryx" / "keryx.toml"


def old_mcp_config():
    """An mcp.json of before this file, if one is still there: where KERYX_MCP_CONFIG says, in ~/.config/keryx or
    beside the settings file. It is no longer read."""
    for place in (env("KERYX_MCP_CONFIG", ""), "~/.config/keryx/mcp.json", settings_path().with_name("mcp.json")):
        if place and (path := pathlib.Path(place).expanduser()).is_file():
            return path
    return None


def as_toml(servers):
    """The servers of an mcp.json as the [mcp.…] tables of this file, ready to paste."""
    def quoted(text):
        # a JSON string is a TOML basic string, but for DEL, which JSON leaves as it is and TOML does not take
        return json.dumps(text, ensure_ascii=False).replace("\x7f", "\\u007F")

    def value(v):
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, (int, float)):
            return repr(v)
        if isinstance(v, list):
            return "[" + ", ".join(value(item) for item in v) + "]"
        return quoted(str(v))

    tables = []
    for name, spec in servers.items():
        key = name if re.fullmatch(r"[A-Za-z0-9_-]+", name) else quoted(name)
        tables.append("\n".join([f"[mcp.{key}]"] + [f"{k} = {value(v)}" for k, v in spec.items() if v is not None]))
    return "\n\n".join(tables)


class Client:
    """Someone who may use the bridge's own MCP server: a name, and the setting that holds the token it sends. The
    rest of its table is kept: what a client may do is not told apart yet, and will be said there."""

    def __init__(self, name, spec):
        if not isinstance(spec, dict) or not isinstance(spec.get("token_env"), str) or not spec["token_env"].strip():
            raise ValueError(f"[clients.{name}] needs token_env: the name of the setting (bridge.env) with its token")
        self.name = name
        self.token_env = spec["token_env"].strip()
        self.spec = spec

    def token(self):
        """Its token, or "" while the setting is not there: then it is let in nowhere."""
        return env(self.token_env, "")

    def shut_out(self, board_token):
        """Why it is not let in, or None when it is: its token is not set, or is the board's, which opens the
        board's endpoints and is nobody else's to use."""
        token = self.token()
        if not token:
            return f"{self.token_env} is not set"
        if secrets.compare_digest(token.encode(), board_token.encode()):
            return f"{self.token_env} is the board's token: a client needs one of its own"
        return None


class Settings:
    """The settings file as it was last read."""

    def __init__(self):
        self.path = None
        self.stamp = None  # (path, time of change) of what load() last saw; the time is None without a file
        self.seen = False  # load() has looked at least once
        self.error = None  # why the file as it is now is not used
        self.problems = []  # tables of it that are left out, and why
        self.mcp = {}  # name -> the table of an MCP server for the voice model, as mcp.py's Server takes it
        self.clients = {}  # name -> Client
        self.agent = {}  # the [agent] table, as written
        self.music = {}  # the [music] table, as written
        self.advised = False  # the log has said that an old mcp.json is no longer read

    def load(self):
        """Reads the file when it has changed since the last time. Costs one stat() otherwise, so whoever needs the
        settings calls it first."""
        path = settings_path()
        try:
            stamp = (str(path), path.stat().st_mtime_ns)
        except FileNotFoundError:
            stamp = (str(path), None)
        except OSError as e:  # there, and not to be looked at: not the same as no file
            self.unread(path, e, not self.seen)
            return
        if stamp == self.stamp:
            return
        first, self.stamp, self.path = not self.seen, stamp, path
        self.seen = True
        if stamp[1] is None:
            self.error, self.problems = None, []
            self.mcp, self.clients, self.agent, self.music = {}, {}, {}, {}
            log(f"settings: no {path} (see {EXAMPLE}): no MCP servers for the voice model, and nobody may use the "
                "bridge's own MCP server")
        else:
            try:
                with path.open("rb") as file:
                    self.take(tomllib.load(file))
            except OSError as e:
                self.unread(path, e, first)
            except ValueError as e:  # not TOML, or not UTF-8: it stays so until the file changes
                self.error = str(e)
                log(f"settings: {path} cannot be read, " + ("nothing of it is used" if first else
                                                             "what it said before it changed stays") + f": {e}")
            else:
                self.error = None
                for problem in self.problems:
                    log(f"settings: {path}: {problem}")
                log(f"settings: {path}: {self.described()}")
        if not self.mcp and not self.advised and (old := old_mcp_config()):
            self.advised = True
            log(f"settings: {old} is no longer read. The MCP servers for the voice model are now [mcp.<name>] "
                f"tables of {path}: `keryx-bridge check` prints them ready to paste; then delete {old}")

    def unread(self, path, e, first):
        """The file is there and cannot be opened (its permissions, the disk): what was read before stays, the
        log says so once, and the next load() tries again, as nothing about the file need change for it to work."""
        if str(e) != self.error:
            kept = "nothing of it is used" if first else "what it said before stays"
            log(f"settings: {path} cannot be read, {kept}: {e}")
        self.error, self.stamp, self.path, self.seen = str(e), None, path, True

    def take(self, data):
        """What a file says, table by table; a wrong one is left out and named in `problems`."""
        problems = [f"[{name}] is not a section of this file and is ignored" for name in data if name not in SECTIONS]
        tables = {}
        for section in SECTIONS:
            tables[section] = data.get(section, {})
            if not isinstance(tables[section], dict):
                problems.append(f"{section} is a table ([{section}…]), not a value: ignored")
                tables[section] = {}
        mcp, clients = {}, {}
        for name, spec in tables["mcp"].items():
            if isinstance(spec, dict):
                mcp[name] = spec
            else:
                problems.append(f"mcp.{name} is a table ([mcp.{name}]), not a value: ignored")
        for name, spec in tables["clients"].items():
            try:
                clients[name] = Client(name, spec)
            except ValueError as e:
                problems.append(f"{e}: ignored")
        self.mcp, self.clients, self.agent, self.music = mcp, clients, tables["agent"], tables["music"]
        self.problems = problems

    def described(self):
        """One line on what the file switches on, by names only."""
        providers = self.music.get("providers")
        return "; ".join((
            f"MCP servers for the voice model: {', '.join(self.mcp) or 'none'}",
            f"clients of the bridge's own MCP server: {', '.join(self.clients) or 'none'}",
            f"agent: {self.agent.get('kind') or 'not said'}",
            "music providers: " + (", ".join(map(str, providers)) if isinstance(providers, list) and providers
                                   else "not said")))


settings = Settings()
