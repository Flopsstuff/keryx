"""MCP servers whose tools the live voice model calls itself, without Hermes.

The bridge is the MCP client (Streamable HTTP): it lists a server's tools, offers the allowed ones to the model as
plain functions named `server__tool`, and passes the model's calls on. xAI sees the tools, what goes into them and
what comes out, never a server's address or token. Nothing here knows what a server is for: that is all in the config,
`~/.config/keryx/mcp.json` (KERYX_MCP_CONFIG), read again whenever it changes:

    {"hue": {"url": "http://127.0.0.1:4830/mcp",   the server's Streamable HTTP endpoint
             "token_env": "HUEMCP_TOKEN",          setting (bridge.env) with its bearer token, if it wants one
             "tools": ["get_home", "set_*"],       what the model may call, by name or pattern; nothing else is offered
             "context": ["get_home"],              called without arguments as a conversation starts, for the prompt
             "hint": "The lights at home",         what it is for, for the prompt
             "timeout": 10}}                       s a call may take

Every conversation asks the servers anew while its xAI session is being set up. A server that does not answer is left
out of that conversation, and what it is for goes to Hermes, as without it.
"""

import asyncio
import fnmatch
import json
import pathlib
import re
import time

import aiohttp

from . import __version__
from .voice import env, log

PROTOCOL = "2025-06-18"
SETUP_TIMEOUT = 4.0  # s for each request that is not a tool call of the model's
CALL_TIMEOUT = 10.0  # s for a tool call, unless the config says otherwise
CONTEXT_CHARS = 4000  # of one context tool's answer in the prompt
RESULT_CHARS = 4000  # of a tool call's answer to the model
DESCRIPTION_CHARS = 1000


class McpError(Exception):
    """The server refused, or what it said is not MCP."""


class SessionGone(McpError):
    """The server no longer knows our session: it wants a new one, and has not done what was asked."""


def clip(text, limit):
    return text if len(text) <= limit else text[:limit] + " … (cut)"


def config_path():
    return pathlib.Path(env("KERYX_MCP_CONFIG", "~/.config/keryx/mcp.json")).expanduser()


class Server:
    def __init__(self, name, spec):
        if not isinstance(spec, dict) or not str(spec.get("url") or "").startswith(("http://", "https://")):
            raise ValueError(f"{name}: needs a \"url\" with http:// or https://")
        for key in ("tools", "context"):
            if not isinstance(spec.get(key, []), list):
                raise ValueError(f"{name}: \"{key}\" is a list of tool names")
        self.name = name
        self.url = spec["url"]
        self.token_env = spec.get("token_env")
        self.allowed = [str(pattern) for pattern in spec.get("tools", [])]
        self.wanted = [str(tool) for tool in spec.get("context", [])]
        self.hint = str(spec.get("hint") or "").strip()
        self.timeout = float(spec.get("timeout") or CALL_TIMEOUT)
        self.tools = []  # as the server lists them, the allowed ones
        self.context = []  # (tool, its answer)
        self.asked_at = None  # when the context was asked for, wall clock
        self.error = "not asked yet"  # why it is not offered; None while it is
        self.session = None
        self.protocol = None  # agreed with the server; None before `initialize`
        self.ids = 0

    async def post(self, http, message, timeout):
        """One JSON-RPC message; the result of a request, None for a notification."""
        headers = {"Accept": "application/json, text/event-stream"}
        if self.token_env:
            token = env(self.token_env, "")
            if not token:
                raise McpError(f"{self.token_env} is not set")
            headers["Authorization"] = f"Bearer {token}"
        if self.protocol:
            headers["MCP-Protocol-Version"] = self.protocol
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        async with http.post(self.url, json={"jsonrpc": "2.0", **message}, headers=headers,
                             timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
            if resp.status == 404 and self.session:
                raise SessionGone("the session is gone")
            if resp.status >= 400:
                raise McpError(f"HTTP {resp.status} {clip((await resp.text()).strip(), 200)}")
            if message["method"] == "initialize":
                self.session = resp.headers.get("Mcp-Session-Id")
            if "id" not in message:
                return None
            if resp.content_type == "text/event-stream":
                answer = await self.from_stream(resp, message["id"])
            else:
                answer = json.loads(await resp.text())
        if not isinstance(answer, dict) or not ("result" in answer or "error" in answer):
            raise McpError("not a JSON-RPC answer")
        if error := answer.get("error"):
            raise McpError(str(error.get("message") if isinstance(error, dict) else error)[:300])
        return answer["result"]

    @staticmethod
    async def from_stream(resp, wanted):
        """The answer to request `wanted` out of server-sent events, which may carry other messages before it."""
        data, rest = [], b""
        async for chunk in resp.content.iter_any():  # not by lines: aiohttp limits their length
            *lines, rest = (rest + chunk).split(b"\n")
            for line in lines:
                line = line.rstrip(b"\r")
                if line.startswith(b"data:"):
                    data.append(line[5:].strip())
                elif not line and data:
                    message, data = json.loads(b"\n".join(data)), []
                    if message.get("id") == wanted and "method" not in message:
                        return message
        raise McpError("the stream ended without an answer")

    async def request(self, http, method, params=None, timeout=SETUP_TIMEOUT):
        for again in (True, False):
            if self.protocol is None:
                await self.initialize(http)
            self.ids += 1
            try:
                return await self.post(http, {"id": self.ids, "method": method, "params": params or {}}, timeout)
            except SessionGone:
                self.session = self.protocol = None
                if not again:
                    raise

    async def initialize(self, http):
        self.ids += 1
        result = await self.post(http, {"id": self.ids, "method": "initialize", "params": {
            "protocolVersion": PROTOCOL, "capabilities": {},
            "clientInfo": {"name": "keryx-bridge", "version": __version__}}}, SETUP_TIMEOUT)
        self.protocol = str(result.get("protocolVersion") or PROTOCOL)
        await self.post(http, {"method": "notifications/initialized"}, SETUP_TIMEOUT)

    async def call(self, http, tool, arguments, timeout=None):
        """(text, whether it is an error) of a tool call."""
        result = await self.request(http, "tools/call", {"name": tool, "arguments": arguments},
                                    timeout or self.timeout)
        text = "\n".join(str(part.get("text") or "") for part in result.get("content") or []
                         if part.get("type") == "text").strip()
        if not text and result.get("structuredContent") is not None:
            text = json.dumps(result["structuredContent"], ensure_ascii=False)
        return text, bool(result.get("isError"))

    async def refresh(self, http):
        """Asks for the tools and the context. A server that does not answer offers nothing until it does."""
        before = (self.error, len(self.tools))
        try:
            tools, cursor = [], None
            while True:
                page = await self.request(http, "tools/list", {"cursor": cursor} if cursor else {})
                tools += page.get("tools") or []
                cursor = page.get("nextCursor")
                if not cursor:
                    break
            tools = [t for t in tools if any(fnmatch.fnmatchcase(t["name"], pattern) for pattern in self.allowed)]
            asked_at, context = time.time(), []
            for tool in self.wanted:
                text, failed = await self.call(http, tool, {}, SETUP_TIMEOUT)
                if failed:
                    raise McpError(f"{tool}: {clip(text, 200)}")
                context.append((tool, clip(text, CONTEXT_CHARS)))
            self.tools, self.context, self.asked_at, self.error = tools, context, asked_at, None
        except (McpError, aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError, KeyError, TypeError,
                AttributeError) as e:
            self.tools, self.context = [], []
            self.session = self.protocol = None  # it may have restarted
            self.error = str(e) or type(e).__name__
        if before != (self.error, len(self.tools)):
            log(f"MCP {self.name}: " + (f"away, {self.error}" if self.error else
                                        f"{len(self.tools)} tools for the voice model: "
                                        f"{', '.join(t['name'] for t in self.tools) or 'none is allowed'}"))


class Servers:
    """The servers of the config, for every conversation."""

    def __init__(self):
        self.servers = []
        self.stamp = None
        self.task = None

    def load(self):
        path = config_path()
        try:
            stamp = (path, path.stat().st_mtime_ns)
        except OSError:
            stamp = None
        if stamp == self.stamp:
            return
        self.stamp, self.servers = stamp, []
        if stamp is None:
            return
        try:
            config = json.loads(path.read_text())
            if not isinstance(config, dict):
                raise ValueError("not an object of servers by name")
        except (OSError, ValueError) as e:
            log(f"MCP: {path} is not used: {e}")
            return
        for name, spec in config.items():
            try:
                self.servers.append(Server(name, spec))
            except (ValueError, TypeError) as e:
                log(f"MCP: {path}: {e}")

    def refresh(self, http):
        """The task that asks every server anew, one at a time however many want it."""
        if self.task is None or self.task.done():
            self.load()
            self.task = asyncio.create_task(self.ask(list(self.servers), http))
        return self.task

    @staticmethod
    async def ask(servers, http):
        await asyncio.gather(*(server.refresh(http) for server in servers))

    def offered(self):
        """{function name: (server, its tool)}: xAI takes letters, digits, _ and -, up to 64 of them."""
        found = {}
        for server in self.servers:
            for tool in server.tools:
                found.setdefault(re.sub(r"[^A-Za-z0-9_-]", "_", f"{server.name}__{tool['name']}")[:64], (server, tool))
        return found

    def functions(self):
        return [{"type": "function", "name": name,
                 "description": clip(str(tool.get("description") or tool["name"]), DESCRIPTION_CHARS),
                 "parameters": {"type": "object", "properties": {},
                                **{k: v for k, v in (tool.get("inputSchema") or {}).items() if k != "$schema"}}}
                for name, (_, tool) in self.offered().items()]

    def prompt(self):
        """Lines on the servers that answer: what each is for, its functions, and what its context tools said."""
        offered, lines = self.offered(), []
        for server in self.servers:
            names = [name for name, (owner, _) in offered.items() if owner is server]
            if not names:
                continue
            lines.append(f"  - {server.name}{': ' + server.hint if server.hint else ''} (tools: {', '.join(names)})")
            for tool, text in server.context:
                lines.append(f"    What {tool} said at {time.strftime('%H:%M', time.localtime(server.asked_at))}:")
                lines += [f"      {line}" for line in text.splitlines()]
        return "\n".join(lines)

    async def call(self, http, name, arguments):
        """The answer to a function call of the model's, as it goes back to it."""
        server, tool = self.offered().get(name) or (None, None)
        if server is None:
            return {"error": "this service does not answer right now"}
        try:
            text, failed = await server.call(http, tool["name"], arguments)
        except asyncio.TimeoutError:
            return {"error": f"no answer within {server.timeout:g} s; it may or may not have been done"}
        except (McpError, aiohttp.ClientError, OSError, ValueError, TypeError, AttributeError) as e:
            return {"error": clip(str(e) or type(e).__name__, 300)}
        return {"error" if failed else "result": clip(text, RESULT_CHARS) or "done"}


servers = Servers()
