"""Hermes (github.com/NousResearch/hermes-agent) as the speaker's agent, over its API server and nothing else of it.

The bridge and Hermes may run on different machines, so the one thing of Hermes' that is used here is its HTTP API
(HERMES_URL, HERMES_API_KEY): `GET /models` and `GET /capabilities` to see that it is there and what it can do; its
runs API for a request, `POST /runs`, which answers with the run's id, and `GET /runs/{id}/events`, the run's
events as a stream; and `POST /chat/completions`, streamed, for the bridge's own question (below). No command of
Hermes', no file of its, no path on its disk. (The other way round Hermes reaches the speaker through the bridge's
own MCP server, mcpserver.py.)

A request carries only what is new: Hermes keeps the history itself, under the session id the core gives (the run's
`session_id`), and its long-term memory for the voice channel under `X-Hermes-Session-Key`
(KERYX_HERMES_SESSION_KEY). The id stays good for as long as the core keeps it: Hermes compresses a session under
the id it was given, so `moved` is never called on this route. The system prompt (the run's `instructions`) is the
file written for the division of labour with the voice model (prompts/live-agent.md, or
KERYX_LIVE_AGENT_PROMPT_PATH), which Hermes layers on top of its own, and it ends with a "Device status" section:
the speaker's state as the core hands it over, appended line by line, the date and time last, so that the rest stays
the same from one request to the next. The notes go in front of the request in the run's `input`. In the stream,
`message.delta` events are the answer's text, handed on as it comes; `tool.started` and `tool.completed` tell what
Hermes is doing and go to the log.

A run goes on at Hermes whether anyone reads its events or not. So a request that is dropped (its stream closed, the
task reading it cancelled, an error on the way) is stopped in so many words, `POST /runs/{id}/stop`, by a task of
its own that whoever dropped the request does not wait for. A change to the request under way goes to its run
(`steer()`, `POST /runs/{id}/steer`): Hermes takes it in at its next tool call and answers the request as changed.
When it is already writing its answer it finishes that one and answers the change after it, in the same stream; and
a change it did not get to at all comes back with the run's last event (`pending_steer`) and is asked as one more
run in the same session, its answer following the first. A Hermes without the steer (`run_steer` in its
/capabilities) works all the same: the core then drops the request and asks anew. A run that stops to have a person
approve something cannot be answered from a speaker: it is stopped and the request fails, with what was asked for
in the log.

What services Hermes has (its MCP servers) the voice model is told in its prompt, so that it knows a service when
the user names one and hands the request over. They are learned by asking Hermes itself: one request, in a session
of its own, to list them with a line on each and the names of a few of its tools, as JSON. That takes Hermes some
ten seconds, so it is never done when a conversation starts: the answer is kept in a file beside the session file
(services.json), a conversation only reads what is kept (the file again when it has changed), and Hermes is asked
when the file is not there (once it is first reached) and when a person runs `keryx-bridge services --refresh`. A
description that stands in the file is never replaced, so one written by hand stays for as long as Hermes still
lists the service; empty it to have Hermes' own again. An answer that is not the list asked for changes nothing. The
bridge's own MCP server, which Hermes has as the service `keryx`, is left out of the lines: those are the voice
model's own tools.
"""

import asyncio
import json
import pathlib
import re
import time

import aiohttp

from ..voice import CONFIG, PACKAGE, Exchange, config_path, env, log, state_file
from . import Agent

DEFAULT_URL = "http://127.0.0.1:8642/v1"
OWN = "keryx"  # the bridge's own MCP server, as Hermes has it: not a service the voice model hands over
SERVICES_WAIT = 180  # s Hermes gets to list its services
SERVICE_TOOLS = 8  # names of a service's tools that go into the prompt
SERVICE_CHARS = 240  # of a service's description
RUNS = ("run_submission", "run_events_sse", "run_stop")  # of /capabilities: what a request takes
SHORT_WAIT = 10  # s for the short requests: /capabilities, a run's start, a steer, a stop
# the run is over with one of these; nothing comes after it
ENDS = ("run.completed", "run.failed", "run.cancelled", "run.interrupted")
ENVELOPE = ("event", "run_id", "timestamp", "seq")  # of every event: not what it tells

LIST = """You are asked by the voice bridge of the home speaker, not by a person: nothing you answer is said aloud.
The speaker's voice model needs to know which services are connected to you, so that it hands you the right requests.
A service here is an MCP server connected to you: its tools are among the tools you have, named after the server.
Your built-in tools (the terminal, files, the web, memory, skills and the like) are not services.
Answer with one JSON array and nothing else. Each service is an object with three keys: "name", the server's name;
"description", what it is and what a person would ask it for, in English, at most 25 words, no markup; "tools", a
list of up to 8 of its tools' names, the most telling first.
Go by the tools you have and by what you already know of these services; do not call any tool. With no such service
answer []."""
ASK = "List the services connected to you."


def listed(text):
    """The services of Hermes' answer, [{"name", "description", "tools"}], or None when it is not the list that was
    asked for. Words around the array (a code fence, a sentence) do not matter."""
    start, end = text.find("["), text.rfind("]")
    try:
        rows = json.loads(text[start:end + 1]) if 0 <= start < end else None
    except ValueError:
        return None
    if not isinstance(rows, list):
        return None
    services = []
    for row in rows:
        name = row.get("name") if isinstance(row, dict) else None
        if not isinstance(name, str) or not re.fullmatch(r"[\w.\-]+", name.strip()):
            return None
        name, tools = name.strip(), row.get("tools")
        # a tool's name as the server has it: Hermes sees it behind the server's, mcp_<server>_<tool>
        prefix = re.compile(r"mcp_+" + re.escape(name) + r"_+", re.I)
        services.append({"name": name,
                         "description": " ".join(str(row.get("description") or "").split())[:SERVICE_CHARS],
                         "tools": [prefix.sub("", tool.strip(), count=1) for tool in tools
                                   if isinstance(tool, str) and tool.strip()] if isinstance(tools, list) else []})
    return services


class Hermes(Agent):
    name = "hermes"
    label = "Hermes"

    @classmethod
    def add_arguments(cls, parser):
        parser.add_argument("--hermes", default=env("HERMES_URL", DEFAULT_URL),
                            help=f"Hermes API base URL (default HERMES_URL, else {DEFAULT_URL})")
        parser.add_argument("--hermes-timeout", type=float, default=120.0,
                            help="seconds Hermes may stay silent mid-answer (default 120)")
        parser.add_argument("--session-key", default=env("KERYX_HERMES_SESSION_KEY", "keryx"),
                            help="X-Hermes-Session-Key: the scope of Hermes' long-term memory for the voice channel "
                                 "(default KERYX_HERMES_SESSION_KEY, else keryx)")
        parser.add_argument("--live-agent-prompt", type=config_path,
                            default=config_path(env("KERYX_LIVE_AGENT_PROMPT_PATH",
                                                    str(PACKAGE / "prompts" / "live-agent.md"))),
                            help="Hermes' system prompt for the tasks the voice model hands it (default "
                                 "KERYX_LIVE_AGENT_PROMPT_PATH, else the bundled prompts/live-agent.md)")

    @classmethod
    def configured(cls):
        return bool(env("HERMES_URL", "") or env("HERMES_API_KEY", ""))

    def __init__(self, args, http):
        super().__init__(args, http)
        self.url = args.hermes
        key = env("HERMES_API_KEY", "")
        self.headers = {"Authorization": f"Bearer {key}"} if key else {}
        self.model = None  # what Hermes calls itself in /models; None until it has answered as it should
        self.steers = False  # whether it takes a change to a run under way (/capabilities)
        self.run = None  # the id of the run ask() is giving the answer of
        self.stopping = set()  # the tasks that stop dropped runs, held until they are done
        self.took = 0.0  # s the last /models took
        self.prompt_path = pathlib.Path(args.live_agent_prompt).expanduser()
        if not self.prompt_path.is_file():
            raise SystemExit(f"--live-agent-prompt: no such file {self.prompt_path}")
        self.servers = None  # Hermes' services as they are kept; None: not read yet
        self.stamp = None  # the file's time of change when it was last read; None without a file
        self.collecting = None  # the asking under way in the background

    def described(self):
        steer = "takes a change to a request under way" if self.steers else \
            "has no steer: a change to a request under way drops it and asks anew"
        return f"Hermes at {self.url}, model {self.model!r} ({self.took * 1000:.0f} ms), {steer}"

    def check(self):
        try:
            prompt = (True, "Hermes' prompt", f"{self.prompt_path}, {len(self.prompt())} chars")
        except (OSError, ValueError) as e:
            prompt = (False, "Hermes' prompt", f"KERYX_LIVE_AGENT_PROMPT_PATH: {e}")
        key = (True, "HERMES_API_KEY", "set") if self.headers else \
            (None, "HERMES_API_KEY is not set", "requests go to Hermes without a key")
        return [key, prompt]

    def prompt(self):
        """Hermes' system prompt, read for every request: a change of the file needs no restart."""
        return self.prompt_path.read_text().strip()

    # ------------------------------------------------------------ whether it is there

    async def reach(self):
        t0 = time.monotonic()
        try:
            async with self.http.get(f"{self.url}/models", headers=self.headers,
                                     timeout=aiohttp.ClientTimeout(total=10)) as resp:
                status, body = resp.status, await resp.text()
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            return self.away(False, f"Hermes does not answer at {self.url} ({type(e).__name__}"
                             + (f": {e}" if str(e) else "") + "): is it running there with its API server on "
                             "(API_SERVER_ENABLED=true), and is HERMES_URL its address?")
        where = CONFIG or "the bridge's settings"
        if status in (401, 403):
            return self.away(True, f"Hermes at {self.url} does not take the key (HTTP {status}): HERMES_API_KEY in "
                             f"{where} " + ("has to be" if self.headers else "is not set; it is")
                             + " the API_SERVER_KEY of Hermes' own .env")
        if status == 429 or status >= 500:  # Hermes restarting, or a proxy in front of it: away, not a wrong address
            return self.away(False, f"Hermes at {self.url} answers HTTP {status}: it may be starting, or busy")
        try:
            if status != 200:
                raise ValueError(f"HTTP {status}")
            model = json.loads(body)["data"][0]["id"]
        except (ValueError, KeyError, IndexError, TypeError) as e:
            return self.away(True, f"{self.url}/models does not answer as Hermes' API server does ({e}): HERMES_URL "
                             f"in {where} has to be its address with the /v1 at the end (http://<host>:8642/v1, or "
                             "…/p/<profile>/v1 for another profile of it)")
        took = time.monotonic() - t0
        # what this Hermes can do: a request is a run, and a change to one under way a steer where it has that
        try:
            async with self.http.get(f"{self.url}/capabilities", headers=self.headers,
                                     timeout=aiohttp.ClientTimeout(total=SHORT_WAIT)) as resp:
                status, body = resp.status, await resp.text()
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            return self.away(False, f"Hermes at {self.url} answered /models and then not /capabilities "
                             f"({type(e).__name__}" + (f": {e}" if str(e) else "") + ")")
        if status == 429 or status >= 500:
            return self.away(False, f"Hermes at {self.url} answers /capabilities with HTTP {status}: it may be "
                             "starting, or busy")
        try:
            features = json.loads(body)["features"] if status == 200 else {}
            missing = [name for name in RUNS if not features.get(name)]
        except (ValueError, KeyError, TypeError, AttributeError):
            features, missing = {}, list(RUNS)
        if missing:
            return self.away(True, f"Hermes at {self.url} has no runs API, which the bridge hands its requests to "
                             f"(GET /capabilities: HTTP {status}, without {', '.join(missing)}): that Hermes is "
                             "too old for this bridge and has to be updated")
        self.model, self.took, self.steers = model, took, bool(features.get("run_steer"))
        self.up, self.why, self.wrong = True, None, False
        return None

    def away(self, wrong, why):
        self.up, self.why, self.wrong = False, why, wrong
        return why

    async def reached(self):
        """Hermes is there: its services are asked for now if none are kept, while no conversation waits for them."""
        if not self.services_file().exists() and (self.collecting is None or self.collecting.done()):
            self.collecting = asyncio.create_task(self.collect())

    # ------------------------------------------------------------ a request

    async def ask(self, text, session, notes=(), status=(), exchange=None, conversation=None, moved=None):
        conv, exchange = conversation, exchange or Exchange(0)
        if self.model is None and (why := await self.reach()):  # not reached yet: this request was the next try
            self.gone(why)  # watch() may have reached it a moment before this try failed: it is to ask again
            raise RuntimeError(why)
        instructions = self.prompt() + "\n" + "\n".join(status)  # the prompt ends with its "Device status" section
        # only the new request: Hermes takes the history from the session
        content = "\n".join(list(notes) + [text])
        headers = {**self.headers, "X-Hermes-Session-Key": self.args.session_key}
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=self.args.hermes_timeout)
        try:
            while content is not None:
                # no `model`: on this route Hermes would take it for an order to answer with another model
                body = {"input": content, "session_id": session, "instructions": instructions}
                log(f"Hermes ← POST /runs: session {session}, {len(content)} chars", conv)
                # the start is left to finish when this task is cancelled in the middle of it: the run has begun at
                # Hermes by then, and only its id, which the answer has, can stop it
                starting = asyncio.ensure_future(self.start(body, headers, conv))
                try:
                    run = await asyncio.shield(starting)
                except asyncio.CancelledError:
                    starting.add_done_callback(lambda started: started.cancelled() or started.exception()
                                               or self.stop(started.result(), conv))
                    raise
                self.run, content, over, events, chars, waiting = run, None, False, 0, 0, time.monotonic()
                try:
                    async with self.http.get(f"{self.url}/runs/{run}/events", headers=self.headers,
                                             timeout=timeout) as resp:
                        if resp.status != 200:
                            raise RuntimeError(f"Hermes: the events of {run}: HTTP {resp.status} "
                                               f"{(await resp.text())[:500]}")
                        async for raw in resp.content:
                            line = raw.decode(errors="replace").strip()
                            if getattr(self.args, "verbose", False) and line:
                                log(f"Hermes → {line[:300]}", conv)
                            if not line.startswith("data:"):  # a comment (": keepalive"), the event's number, a gap
                                if line and not line.startswith((":", "id:", "event:", "retry:")):
                                    log(f"Hermes → unexpected line {line[:200]!r}", conv)
                                continue
                            try:
                                event = json.loads(line[5:])
                                kind = event["event"]  # the event's name is in its data: there is no `event:` line
                            except (ValueError, KeyError, TypeError):
                                log(f"Hermes → not an event: {line[5:].strip()[:200]!r}", conv)
                                continue
                            events += 1
                            if kind == "message.delta":
                                if delta := event.get("delta"):
                                    if "first_token" not in exchange.marks:
                                        log("Hermes → first token after "
                                            f"{(time.monotonic() - waiting) * 1000:.0f} ms", conv)
                                    exchange.mark("first_token")
                                    chars += len(delta)
                                    yield delta
                                continue
                            told = json.dumps({key: value for key, value in event.items() if key not in ENVELOPE},
                                              ensure_ascii=False)
                            if kind == "tool.started":
                                exchange.mark("first_tool")
                                log(f"Hermes → tool: {told[:300]}", conv)
                            elif kind in ("tool.completed", "run.steered", "run.queued", "replay.truncated",
                                          "clarify.request"):
                                log(f"Hermes → {kind}: {told[:300]}", conv)
                            elif kind == "approval.request":
                                # the run waits for a person to allow something, and a speaker has no way to ask
                                # one: leaving here stops it
                                asked = {key: str(event[key])[:300] for key in ("kind", "command", "description")
                                         if event.get(key)}
                                log(f"Hermes → approval.request, which a speaker cannot answer: the run is stopped. "
                                    f"Asked for: {json.dumps(asked, ensure_ascii=False)}", conv)
                                raise RuntimeError("Hermes asked for an approval, which the speaker cannot give: "
                                                   f"{asked.get('description') or asked.get('command') or kind}")
                            elif kind in ENDS:
                                over = True
                                log(f"Hermes → {kind}: {events} events, {chars} chars", conv)
                                if kind != "run.completed":  # failed, shut down with its gateway, stopped by another
                                    raise RuntimeError(f"Hermes: {kind}: "
                                                       f"{str(event.get('error') or told)[:500]}")
                                # a change Hermes took and did not get to: it is asked now, and answered after this
                                if content := event.get("pending_steer") or None:
                                    log(f"Hermes → a change it did not get to ({len(content)} chars) is asked as "
                                        "one more run", conv)
                                break
                        else:
                            log(f"Hermes → stream closed without the run's end: {events} events, {chars} chars",
                                conv)
                finally:
                    if self.run == run:
                        self.run = None
                    if not over:  # dropped, or failed on the way: Hermes works on until it is told to stop
                        self.stop(run, conv)
        except (aiohttp.ClientConnectionError, asyncio.TimeoutError) as e:
            # it could not be reached, or went away in the middle: watch() finds out and says when it is back
            self.gone(f"Hermes does not answer at {self.url} ({type(e).__name__}" + (f": {e}" if str(e) else "") + ")")
            raise

    async def start(self, body, headers, conv):
        """Starts a run and gives its id."""
        async with self.http.post(f"{self.url}/runs", json=body, headers=headers,
                                  timeout=aiohttp.ClientTimeout(total=SHORT_WAIT)) as resp:
            status, answer = resp.status, await resp.text()
        if status in (401, 403):  # the key: watch() says what to mend, in words
            self.gone(f"Hermes at {self.url} does not take the key (HTTP {status})")
        try:
            run = json.loads(answer)["run_id"] if status == 202 else None
        except (ValueError, KeyError, TypeError):
            run = None
        if not run or not isinstance(run, str):
            log(f"Hermes → HTTP {status}, and no run", conv)
            raise RuntimeError(f"Hermes: HTTP {status} {answer[:500]}")
        log(f"Hermes → HTTP {status}: {run}", conv)
        return run

    def stop(self, run, conv=None):
        """Has Hermes stop a run nobody waits for any more, without anyone waiting for that either: whoever dropped
        the request is on its way out, cancelled or closing the stream, and is neither held up nor told."""
        task = asyncio.ensure_future(self.stopped(run, conv))
        self.stopping.add(task)  # the loop holds a task weakly: it is kept here until it is done
        task.add_done_callback(self.stopping.discard)

    async def stopped(self, run, conv):
        log(f"Hermes ← POST /runs/{run}/stop", conv)
        try:
            async with self.http.post(f"{self.url}/runs/{run}/stop", headers=self.headers,
                                      timeout=aiohttp.ClientTimeout(total=SHORT_WAIT)) as resp:
                log(f"Hermes → HTTP {resp.status} {' '.join((await resp.text()).split())[:200]}", conv)
        except Exception as e:  # noqa: BLE001 - nobody is there to be told
            log(f"Hermes → {run} was not stopped and may work on there: {type(e).__name__}"
                + (f": {e}" if str(e) else ""), conv)

    async def steer(self, text, conversation=None):
        conv, run = conversation, self.run
        if run is None:
            log("Hermes: no request under way to hand the change to", conv)
            return False
        if not self.steers:
            log("Hermes: this Hermes takes no change to a run under way (no run_steer in its /capabilities)", conv)
            return False
        log(f"Hermes ← POST /runs/{run}/steer: {len(text)} chars", conv)
        try:
            async with self.http.post(f"{self.url}/runs/{run}/steer", json={"text": text}, headers=self.headers,
                                      timeout=aiohttp.ClientTimeout(total=SHORT_WAIT)) as resp:
                status, body = resp.status, await resp.text()
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            log(f"Hermes → the change did not get there: {type(e).__name__}" + (f": {e}" if str(e) else ""), conv)
            return False
        try:
            answer = json.loads(body)
            took = status == 200 and answer["accepted"] is True
            code = None if took else answer["error"]["code"]
        except (ValueError, KeyError, TypeError):
            took, code = False, " ".join(body.split())[:200]
        log(f"Hermes → HTTP {status}: the change " + ("is with the run" if took else f"was not taken, {code}"), conv)
        return took

    # ------------------------------------------------------------ its services, for the voice model's prompt

    @staticmethod
    def services_file():
        return state_file().with_name("services.json")

    def read_services(self):
        """Takes the file when it has changed since it was last read: a stat() otherwise."""
        path = self.services_file()
        try:
            stamp = path.stat().st_mtime_ns
        except OSError:
            stamp = None
        if self.servers is not None and stamp == self.stamp:
            return
        self.stamp, self.servers = stamp, []
        if stamp is None:
            return
        try:
            self.servers = [dict(s) for s in json.loads(path.read_text())["servers"] if str(s["name"]).strip()]
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            log(f"Hermes' services: {path} cannot be read, the voice model is told of none: {e!r}. Mend it, or have "
                "it written anew with `keryx-bridge services --refresh`")

    def services(self):
        self.read_services()
        # `enabled`: a file written before the services were learned over the API lists the ones that are off too
        return [self.line(s) for s in self.servers
                if s.get("enabled", True) and str(s["name"]).strip().lower() != OWN]

    @staticmethod
    def line(server):
        # a tool is its name; in a file of before, its name and its description
        names = [str(tool if isinstance(tool, str) else tool[0]) for tool in server.get("tools") or []]
        tools = ", ".join(names[:SERVICE_TOOLS]) + (f" and {len(names) - SERVICE_TOOLS} more"
                                                    if len(names) > SERVICE_TOOLS else "")
        said = " ".join(str(server.get("description") or "").split())[:SERVICE_CHARS]
        return f"{server['name']}: " + " ".join(part for part in (
            said + ("" if not said or said[-1] in ".!?" else "."), f"Tools: {tools}." if tools else "") if part)

    async def collect(self, again=False):
        """Asks Hermes for its services and keeps the answer, when no file of them is there yet, or `again`."""
        path = self.services_file()
        if path.exists() and not again:
            return None
        t0 = time.monotonic()
        self.read_services()
        try:
            if self.model is None and (why := await self.reach()):
                raise RuntimeError(why)
            answer = await self.complete(LIST, ASK, time.strftime("keryx-services-%Y%m%d-%H%M%S"))
        except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError, ValueError) as e:
            why = str(e) or type(e).__name__
            log(f"Hermes' services: Hermes did not list them, the lines stay as they were: {why}")
            return False, f"Hermes did not list its services: {why}"
        services = listed(answer)
        if services is None:
            log("Hermes' services: the answer is not the list that was asked for, the lines stay as they were: "
                f"{' '.join(answer.split())[:300]!r}")
            return False, "Hermes' answer is not the list that was asked for; the lines stay as they were"
        old = {str(s["name"]).lower(): s for s in self.servers}
        kept = []
        for service in services:
            was = str(old.get(service["name"].lower(), {}).get("description") or "").strip()
            if was:  # what stands in the file stays: a person may have written it
                kept += [service["name"]] if was != service["description"] else []
                service["description"] = was
        new = [s["name"] for s in services if s["name"].lower() not in old]
        gone = [s["name"] for name, s in old.items() if all(name != n["name"].lower() for n in services)]
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".json.new")
            temporary.write_text(json.dumps({"agent": self.name, "collected": time.strftime("%Y-%m-%d %H:%M"),
                                             "servers": services}, ensure_ascii=False, indent=1) + "\n")
            temporary.replace(path)
        except OSError as e:
            log(f"Hermes' services: cannot keep them in {path}: {e}")
            return False, f"cannot keep the services in {path}: {e}"
        self.servers, self.stamp = None, None  # read from the file, as a conversation will
        told = ", ".join(f"{s['name']} ({len(s['tools'])} tools)" for s in services) or "none"
        changes = "".join(f"; {what}: {', '.join(names)}" for what, names in (
            ("new", new if old else []), ("no longer there", gone), ("descriptions kept as they stood", kept))
            if names)
        log(f"Hermes' services for the voice model's prompt, in {path}: {told}{changes}; asked in "
            f"{time.monotonic() - t0:.0f} s")
        return True, f"Hermes listed {len(services)} services in {time.monotonic() - t0:.0f} s{changes}"

    async def complete(self, system, text, session):
        """A request of the bridge's own, outside any conversation and in a session of its own: the whole answer."""
        body = {"model": self.model, "stream": True,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": text}]}
        headers = {**self.headers, "X-Hermes-Session-Id": session, "X-Hermes-Session-Key": self.args.session_key}
        log(f"Hermes ← POST /chat/completions: session {session}, {len(text)} chars, the bridge's own question")
        answer = ""
        async with self.http.post(f"{self.url}/chat/completions", json=body, headers=headers,
                                  timeout=aiohttp.ClientTimeout(total=SERVICES_WAIT, sock_connect=10)) as resp:
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status} {(await resp.text())[:200]}")
            async for raw in resp.content:
                line = raw.decode(errors="replace").strip()
                if line.startswith("data:") and line[5:].strip().startswith("{"):
                    chunk = json.loads(line[5:])
                    if "error" in chunk:  # as in ask(): half an answer is not the answer
                        raise RuntimeError(f"Hermes stream error: {str(chunk['error'])[:200]}")
                    choices = chunk.get("choices") or [{}]
                    answer += (choices[0].get("delta") or {}).get("content") or ""
        return answer
