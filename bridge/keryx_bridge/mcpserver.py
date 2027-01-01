"""The bridge's own MCP server: the speaker as a set of tools, for the bridge's agent and for others.

The outward face of the registry of capabilities (capabilities.py), on the bridge's HTTP port at `<path>/mcp`: an
agent on any machine sets the volume, mutes the microphone, says something, ends the conversation or works the
music by calling a tool, and needs no terminal on the bridge's machine for it. (The other direction, the MCP servers
whose tools the voice model calls, is mcp.py.)

MCP over Streamable HTTP, the small part of it that tools need: `initialize`, `notifications/initialized`, `ping`,
`tools/list` and `tools/call`. Every POST is answered with plain JSON; there is no SSE stream (GET is answered 405,
as the protocol allows) and no session: nothing is remembered between requests, so a client may come back after
the bridge restarted without noticing. A tool's answer is the capability's, as JSON in one text part, with
`isError` when it has an "error".

Who may call is in the settings file (settings.py), a table a client:

    [clients.hermes]
    token_env = "KERYX_CLIENT_HERMES_TOKEN"    the setting (bridge.env) with the token this client sends

and the client sends that token as `Authorization: Bearer …`. Anything else gets 401: no token, an unknown one, and
the board's own (KERYX_BRIDGE_TOKEN), which opens the board's endpoints and nothing here, even if a client were
given the same one. With no client in the file nobody gets in. Every call is logged with the client's name. What a
client may do is not told apart yet: each sees every tool that is offered outside.
"""

import json
import secrets
import time

from aiohttp import web

from . import __version__
from .capabilities import OUTSIDE, Caller
from .settings import settings
from .voice import log

PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")  # the versions of MCP this speaks, the newest first
INSTRUCTIONS = (
    "Keryx is a voice speaker at home: people talk to it aloud and it answers in a voice of its own. These tools "
    "act on that speaker itself, at once and without asking anyone: its volume, its microphone, what it says aloud, "
    "the conversation it is in, its wake log and its music. Use them when the user asks for such a thing, or when "
    "what you are doing needs it.")
PARSE_ERROR, INVALID_REQUEST, NO_METHOD, INVALID_PARAMS = -32700, -32600, -32601, -32602


def error(number, code, message):
    return {"jsonrpc": "2.0", "id": number, "error": {"code": code, "message": message}}


class McpServer:
    def __init__(self, bridge):
        self.bridge = bridge
        self.registry = bridge.capabilities
        self.url = None
        self.told = None  # {client: why it is not let in or None}, as the log last said it

    def allowed(self):
        """{name: (client, why it is not let in or None)} of the settings file as it is now. The log says who may
        use the server, or that it is off, whenever that is not what it said last."""
        settings.load()
        found = {name: (client, client.shut_out(self.bridge.token)) for name, client in settings.clients.items()}
        state = {name: why for name, (_, why) in found.items()}
        if state != self.told:
            self.told = state
            for name, why in state.items():
                if why:
                    log(f"MCP server: the client {name} is not let in: {why}")
            names = [name for name, why in state.items() if why is None]
            if names:
                log(f"MCP server: {self.url} for {', '.join(names)}; tools: "
                    f"{', '.join(tool['name'] for tool in self.tools())}")
            else:
                log(f"MCP server: off, no client it could let in is in {settings.path} ([clients.<name>] with a "
                    "token_env, see bridge/keryx.toml.example)")
        return found

    def announce(self, url):
        """Says who may use the server at `url`, or that it is off: as the bridge starts."""
        self.url = url
        self.allowed()

    def client(self, request):
        """The name of the client whose token the request carries, or None."""
        given = request.headers.get("Authorization", "").removeprefix("Bearer ").strip().encode()
        if not given:
            return None
        for name, (client, why) in self.allowed().items():
            if why is None and secrets.compare_digest(given, client.token().encode()):
                return name
        return None

    def tools(self):
        return self.registry.tools()

    async def handle(self, request):
        """POST <path>/mcp: one JSON-RPC message (or a list of them, as the older versions of the protocol allow)."""
        client = self.client(request)
        if client is None:
            log(f"MCP server: a request from {request.remote} without a client's token: 401")
            return web.json_response({"error": "bad token"}, status=401, headers={"WWW-Authenticate": "Bearer"})
        try:
            message = json.loads(await request.text())
        except ValueError:
            return web.json_response(error(None, PARSE_ERROR, "not JSON"), status=400)
        if isinstance(message, list):
            answers = [answer for one in message if (answer := await self.answer(client, one)) is not None]
        else:
            answers = await self.answer(client, message)
        if not answers:
            return web.Response(status=202)  # notifications, and answers of the client's: nothing to say to them
        wrong = isinstance(answers, dict) and (answers.get("error") or {}).get("code") == INVALID_REQUEST
        return web.json_response(answers, status=400 if wrong else 200)

    async def answer(self, client, message):
        """The answer to one message: None for a notification or an answer of the client's."""
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return error(None, INVALID_REQUEST, "not a JSON-RPC 2.0 message")
        method, number = message.get("method"), message.get("id")
        if not isinstance(method, str) or "id" not in message:
            return None
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if method == "initialize":
            wanted, program = params.get("protocolVersion"), params.get("clientInfo")
            protocol = wanted if wanted in PROTOCOLS else PROTOCOLS[0]
            program = program if isinstance(program, dict) else {}
            log(f"MCP server: {client} connects, MCP {protocol}, its program: "
                f"{' '.join(str(program[key]) for key in ('name', 'version') if program.get(key)) or 'not said'}")
            result = {"protocolVersion": protocol, "capabilities": {"tools": {"listChanged": False}},
                      "serverInfo": {"name": "keryx", "title": "Keryx, the voice speaker", "version": __version__},
                      "instructions": INSTRUCTIONS}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": self.tools()}
        elif method == "tools/call":
            name, arguments = params.get("name"), params.get("arguments")
            arguments = arguments if isinstance(arguments, dict) else {}
            if not isinstance(name, str) or name not in self.registry.offered(OUTSIDE):
                log(f"MCP server: {client} → {name}: no such tool")
                return error(number, INVALID_PARAMS, f"Unknown tool: {name}")
            t0 = time.monotonic()
            log(f"MCP server: {client} → {name}({', '.join(f'{k}={v!r}' for k, v in arguments.items())})")
            output = await self.registry.call(name, arguments, Caller(client=client))
            text = json.dumps(output, ensure_ascii=False)
            log(f"MCP server: {client} ← {name} in {(time.monotonic() - t0) * 1000:.0f} ms: {text[:200]}")
            result = {"content": [{"type": "text", "text": text}], "isError": "error" in output}
        else:
            return error(number, NO_METHOD, f"Method not found: {method}")
        return {"jsonrpc": "2.0", "id": number, "result": result}
