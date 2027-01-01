"""The conversation: held by xAI's realtime voice model, full duplex.

One WebSocket to xAI's Voice Agent API (wss://api.x.ai/v1/realtime) carries the board's microphone up and the
model's speech down for the whole conversation: the model hears the room while it talks, decides itself when the
user has finished or interrupts, and answers small talk and general questions in its own voice. Work it cannot do it
hands to Hermes with three tools:
`ask_hermes` starts a task (one request to Hermes' /chat/completions in the bridge's Hermes session, voice.py's
`hermes_stream`), `steer_hermes` changes the task under way (that request is dropped and a new one carries the
change) and `cancel_hermes` stops it. Hermes' answer is spoken sentence by sentence as it streams, each as a
`force_message`: the exact text in the model's voice, with no second pass through the model. The speaker's own
controls the model works itself, at once, without Hermes: the volume, muting the microphone, marking a false wake,
ending the conversation; and the music the speaker plays (music.py): what it is (now_playing; the prompt says what
played as the conversation began, and what comes next), the whole queue (get_queue), pausing, resuming and skipping
it (music_control), playing a Spotify URI on the speaker (play_music) and muting the music while it goes on
(mute_music). So it does the tools of the MCP servers in
the bridge's config (mcp.py), through the bridge.
Hermes gets a system prompt written for this division of labour (prompts/live-agent.md).

The session is opened with a short-lived client secret that the bridge mints itself for every conversation (xai.py):
on the xAI subscription it is signed in to, else on the API key. Nothing of Hermes' installation is used for it.

A LiveConversation is made by the Assistant (voice.py) for every wake word, around its microphone, speaker and
board, and ends on silence, a stop phrase (an utterance that is one ends it at once, here, without the model), the
end command, the stop button or a false wake; the model can also end it itself after a goodbye
(`end_conversation`). Requests to Hermes carry the voice ID tag of the utterance
that led to them, and the model is told who is speaking with the same tag as a line of the conversation: first from
the wake phrase in the board's wake clip, so that it knows before the first utterance is over, then whenever an
utterance changes it. When the session cannot start (no sign-in and no key, the limit, xAI away, settings it did not
take) there is no voice to say so: the speaker says a phrase recorded in advance for that kind of failure
(phrases.py), or plays the board's "end" sound while it is not recorded, and the conversation is over.

What the log shows: every time xAI's voice detection heard speech, whether Keryx was talking at
that moment, the microphone level, and how much of the transcript is words Keryx itself had said: speech "over
Keryx" made of its own words (or of nothing) is its echo interrupting it.
"""

import asyncio
import base64
import collections
import fnmatch
import json
import os
import pathlib
import re
import time
import traceback
import wave

import aiohttp
import numpy as np

from . import xai
from .mcp import servers
from .voice import (SENTENCE_END, STT_RATE, Exchange, apply_gain, dbfs, log, similar, speakable, state_file,
                    tags_closed, untagged, words)
from .voiceid import PAD as VOICE_PAD
from .xai import XaiError

UP_CHUNKS = 5  # of the microphone's 20 ms chunks per message to xAI: 100 ms, as xAI asks
PIECE = 0.1  # s of the answer per message to the board
LEAD = 0.6  # s of the answer kept ahead on the board: xAI sends speech many times faster than it is spoken
ANSWER_WAIT = 1.5  # s after the user stops that the model's own answer goes first, before anything we want said
ASKED_WAIT = 2.5  # s a response we asked for may stay unacknowledged before we stop waiting for it
MIC_STALL = 2.0  # s without microphone frames: the board has stopped streaming
SECRET_WAIT = 15.0  # s for the client secret, over every credential and try: a dead network must not hold a wake
CONNECT_WAIT = 10.0  # s xAI has to open the session's socket
MCP_WAIT = 1.0  # s the MCP servers get beyond the client secret, which they are asked alongside of
SETUP_WAIT = 5.0  # s xAI has to take the session's settings
WAKE_VOICE = 1.0  # s of the wake clip's end that voice ID hears: the wake phrase without the room before it
VOICE_NEWS = 0.15  # the model hears of the same speaker again when voice ID's confidence moved by this much
SERVICES_WAIT = 90  # s Hermes' CLI gets for one answer: its MCP servers, or the tools of one of them
SERVICE_TOOLS = 8  # names of a service's tools that go into the prompt
SERVICE_CHARS = 240  # of a service's description
TAIL_WAIT = 0.6  # s without more text after which the end of a sentence is said, though no next one has begun
TAIL = re.compile(r"[.!?…]+[»\"')]*\s*$")
THINKING_AGAIN = 45.0  # s after which the board is asked for its thinking loop again (it stops by itself after 60)
CONTEXT_TURNS, CONTEXT_CHARS = 6, 900  # how much of the spoken conversation goes to Hermes with a request
HISTORY_CHARS = 6000  # how much of the session's earlier conversations goes into the model's prompt

# in front of a request to Hermes that replaces the one it was working on; prompts/live-agent.md tells it that
# bracketed lines come from the bridge
CHANGED = "[The user changed the request you were working on: this is the request as changed]"

MINTING = set()  # client secrets being asked for, so that one a conversation stopped waiting for is not collected


def function(name, description, **arguments):
    return {"type": "function", "name": name, "description": description,
            "parameters": {"type": "object", "required": list(arguments),
                           "properties": {k: {"type": "string", "description": v} for k, v in arguments.items()}}}


TOOLS = [
    function("ask_hermes",
             "Hand the user's request to the agent, which can act, look things up and use the user's data and "
             "memory. Returns at once; the agent works in the background and its answer is spoken to the user "
             "automatically.",
             request="The user's whole request restated completely: every name, number, constraint and correction "
                     "they gave."),
    function("steer_hermes",
             "Change, extend or redirect the task the agent is already working on (\"actually make it Thursday\", "
             "\"also check the logs\") instead of starting a new one.",
             message="The user's change, restated completely."),
    function("cancel_hermes",
             "Stop the task the agent is working on, only when the user wants it stopped with nothing in its place."),
    function("new_session",
             "Start over with a clean slate, only when the user asks for it: everything said so far, in this "
             "conversation and the earlier ones, is forgotten by you and by the agent, and a task under way is "
             "stopped. What the agent keeps in its long-term memory stays. The conversation goes on.",
             also="What else the user asked for in the same utterance, restated completely; empty when nothing. You "
                  "get a turn to do it."),
    function("end_conversation",
             "Stop listening once your goodbye has been said. Call it in the same turn as a short goodbye, only when "
             "the user has made clear the conversation is over."),
]
# what the speaker does itself, at once, without the agent; each is offered only when the board can do it
VOLUME = function("set_volume",
                  "Change how loud the speaker is, right away. The volume goes from 0 to 100 in steps of half a "
                  "decibel: 10 is a clear step louder or quieter.",
                  level="The new volume, 0 to 100, or a change from the present one such as +10 or -10.")
MUTE = function("mute_microphone",
                "Turn the microphone off, so that the speaker hears nothing, not even its wake word, until it is "
                "unmuted or the time is up. It goes off once your goodbye has been said.",
                minutes="For how many minutes; 0 for until someone unmutes it.")
FALSE_WAKE = function("false_wake",
                      "The user says the speaker woke up by mistake, that nobody called it: marks the wake that "
                      "started this conversation as false, for training the wake word, and stops listening once you "
                      "have confirmed it in a few words.")
NOW_PLAYING = function("now_playing",
                       "What music the speaker is playing right now, as far as it is known: whether anything plays "
                       "and for how long, the title, artist and album, how far into the track it is, the playlist "
                       "and the program it comes from; or that a track is paused there (\"paused\": true), with "
                       "nothing sounding. With Spotify also what comes next: \"next\", the next few tracks, and "
                       "\"queued\", how many there are after the current one. The answer has only what is known.")
# the music's own controls (music.py): offered when the bridge plays music
MUSIC = [
    function("get_queue",
             "The whole queue of the music on this speaker, in the order it will play: what plays now, then every "
             "track after it with its title, artist and Spotify URI, up to 30 (it says when there are more). Tracks "
             "the user added to the queue come first (\"from\": \"queue\"), then the rest of the album or "
             "playlist that plays (\"from\": \"context\"), then what Spotify adds by itself once that is over "
             "(\"from\": \"autoplay\"). Only Spotify on this speaker has a queue."),
    function("music_control",
             "Work the music the speaker is playing, at once: pause it, resume what was paused, skip to the next "
             "track or go back to the previous one, turn shuffle on or off. The answer says what came of it and "
             "which track it is now.",
             action="One of: pause, resume, next, previous, shuffle_on, shuffle_off."),
    function("play_music",
             "Play something from Spotify on this speaker, or add it to the queue: a track, an album, an artist or "
             "a playlist, by its Spotify URI. You get the URI from Spotify's search or the user's playlists first; "
             "never make one up.",
             uri="The Spotify URI: spotify:track:<ID>, spotify:album:<ID>, spotify:artist:<ID> or "
                 "spotify:playlist:<ID>.",
             when="now to play it at once, in place of what plays; queue to add a track after what plays."),
    function("mute_music",
             "Silence the music without stopping it: it goes on playing, unheard, until it is unmuted, and your own "
             "voice is not affected. For \"выключи звук музыки\", \"приглуши совсем\"; not for pausing "
             "(music_control), and not the microphone (mute_microphone, which stops the speaker listening).",
             mute="on to silence the music, off to bring it back."),
]


def web_search(args):
    """xAI's own web search, in a list, or an empty one. xAI runs it by itself within the response: no call comes
    here and no event tells of it. The place is for "the weather" and "near me"."""
    if not args.live_web_search:
        return []
    city, _, country = (part.strip() for part in args.live_location.rpartition(","))
    place = {key: value for key, value in (("city", city), ("country", country)) if value}
    return [{"type": "web_search", **({"location": place} if place else {})}]


def hermes_home(args):
    """The Hermes home whose services the model is told of: --live-hermes-home, else the profile in the Hermes URL
    (…/p/<profile>/v1 → ~/.hermes/profiles/<profile>), else ~/.hermes."""
    if args.live_hermes_home:
        return pathlib.Path(args.live_hermes_home).expanduser()
    root = pathlib.Path("~/.hermes").expanduser()
    profile = re.search(r"/p/([^/]+)/", args.hermes + "/")
    if profile and (root / "profiles" / profile[1]).is_dir():
        return root / "profiles" / profile[1]
    return root


def failure(error):
    """(kind, words) of what kept a session from starting. The kind picks the phrase the speaker says (phrases.py):
    one of xai.py's reasons, or `failed` for anything else; the words are for the log. Never an exception's repr:
    that of a refused handshake has the request's headers, and the client secret is one of them."""
    if isinstance(error, XaiError):
        return error.reason, str(error)
    if isinstance(error, aiohttp.WSServerHandshakeError):
        kind = "limit" if error.status == 429 else "refused" if error.status in (401, 403) else \
            "unreachable" if error.status >= 500 else "failed"
        return kind, f"xAI did not open the session: HTTP {error.status} {error.message}"
    if isinstance(error, asyncio.TimeoutError):
        return "unreachable", f"xAI did not open the session within {CONNECT_WAIT:g} s"
    if isinstance(error, (aiohttp.ClientError, ConnectionError)):
        return "unreachable", f"xAI did not open the session: {type(error).__name__}: {error}"
    if isinstance(error, RuntimeError):
        return "failed", str(error)
    return "failed", f"{type(error).__name__}: {error}"


DESCRIBE = """You are asked by the voice bridge of the home speaker, not by a person: nothing you answer is said aloud.
Below are services connected to you (MCP servers), each with the tools it gives you. The speaker's voice model needs
to know what each is for, so that it hands you the right requests. For every service write one line, exactly in the
form `name: description`: what it is and what a person would ask it for, in English, at most 25 words, no markup.
Go by the lists below and by what you already know of these services; do not call any tool. Write nothing else."""


def config_stamp(args):
    """Which Hermes config a collection of services belongs to: its home and the config's time of change."""
    home = hermes_home(args)
    try:
        return [str(home), (home / "config.yaml").stat().st_mtime_ns]
    except OSError:
        return [str(home), None]


async def hermes_cli(args, *command):
    """The JSON a command of Hermes' own CLI prints, in the profile the speaker talks to. Seconds each."""
    hermes = pathlib.Path(args.live_hermes).expanduser()
    proc = await asyncio.create_subprocess_exec(
        str(hermes / "venv" / "bin" / "hermes"), *command, cwd=str(hermes),
        env={**os.environ, "HERMES_HOME": str(hermes_home(args))}, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), SERVICES_WAIT)
    except asyncio.TimeoutError:
        proc.kill()
        raise RuntimeError(f"hermes {' '.join(command)}: nothing within {SERVICES_WAIT} s") from None
    text = out.decode(errors="replace")
    start = re.search(r"^[\[{]", text, re.M)
    if not start:
        why = (err.decode(errors="replace").strip().splitlines() or ["no output"])[-1]
        raise RuntimeError(f"hermes {' '.join(command)}: {why[:300]}")
    return json.loads(text[start.start():])


def earlier(history, now, but=None):
    """The session's conversations before the one that began at `but`, for the model's prompt: oldest first, each
    under when it was, each phrase with who said it. The model starts every conversation with nothing; this is its
    memory of the session, as long as Hermes' own (--session-timeout). The newest HISTORY_CHARS of it."""
    lines, conversation, speaker = [], object(), None
    for turn in history:
        if turn.get("conversation") == but:
            continue
        if turn.get("conversation") != conversation:
            conversation, speaker = turn.get("conversation"), None
            lines.append(f"--- {time.strftime('%H:%M', time.localtime(turn['at']))}, "
                         f"{max(0, round((now - turn['at']) / 60))} min ago")
        who = "Keryx"
        if turn.get("who") == "user":
            speaker = turn.get("name") or speaker  # voice ID may have missed a phrase: the one before it stands
            who = "User" if not speaker else "A voice not recognised" if speaker == "unknown" else speaker
        lines.append(f"{who}: {turn.get('text')}")
    kept = []
    for line in reversed(lines):
        if sum(len(k) + 1 for k in kept) + len(line) > HISTORY_CHARS:
            kept.append("(what was said before this is left out)")
            break
        kept.append(line)
    return "\n".join(reversed(kept))


def chosen(name, selection):
    """Whether Hermes may use a server's tool, by the profile's `tools` of that server: only what `include` names
    when there is one, else all but what `exclude` names; exact names or fnmatch patterns, as Hermes takes them."""
    selection = selection if isinstance(selection, dict) else {}
    include, exclude = ([p] if isinstance(p, str) else [str(x) for x in p or []]
                        for p in (selection.get("include"), selection.get("exclude")))
    if include:
        return any(fnmatch.fnmatchcase(name, pattern) for pattern in include)
    return not any(fnmatch.fnmatchcase(name, pattern) for pattern in exclude)


class Services:
    """What is connected to Hermes, for the model's prompt: the MCP servers switched on in its profile, each with a
    line on what it is for and the names of some of its tools. The model then knows a service when the user names
    it or asks for what it does, and that it is the agent's to work.

    Collecting takes Hermes' CLI seconds per server and one request to Hermes, so it is done once and kept in a
    file beside the session file (services.json): `hermes mcp list` for what is on, `hermes mcp get --probe` for a
    server's tools, and Hermes itself for the one line on each. A conversation only reads what is in memory. The
    collection runs again, in the background, when the profile's config.yaml has changed, and then asks only the
    servers that are new or changed (or that did not answer last time, when the bridge starts); `keryx-bridge
    services --refresh` asks them all. Of a server's tools only those the profile lets Hermes use count (its
    `tools.include` / `tools.exclude`): the model is told what Hermes can do with a service, not all the service
    could. A description changed by hand in the file is kept as long as the server's entry in Hermes and that set
    of tools are the same; an empty one is asked for again."""

    def __init__(self):
        self.servers = None  # as in the file; None: not read yet
        self.stamp = None  # config_stamp() of the collection
        self.task = None

    @staticmethod
    def path():
        return state_file().with_name("services.json")

    def read(self):
        try:
            kept = json.loads(self.path().read_text())
            self.servers, self.stamp = [dict(s) for s in kept["servers"]], kept.get("config")
        except (OSError, ValueError, KeyError, TypeError):
            self.servers, self.stamp = [], None

    def lines(self, app, start=False):
        """The prompt's lines, one per service that is on. Never waits: a collection that is due starts in the
        background, and its result is for the conversations after it."""
        if self.servers is None:
            self.read()
        due = self.stamp != config_stamp(app.args) or \
            (start and any(s.get("enabled") and s.get("error") for s in self.servers))
        if due and (self.task is None or self.task.done()):
            self.task = asyncio.create_task(self.collect(app))
        return [self.line(s) for s in self.servers if s.get("enabled")]

    @staticmethod
    def line(server):
        names = [name for name, _ in server.get("tools") or []]
        tools = ", ".join(names[:SERVICE_TOOLS]) + (f" and {len(names) - SERVICE_TOOLS} more"
                                                    if len(names) > SERVICE_TOOLS else "")
        said = " ".join(str(server.get("description") or "").split())[:SERVICE_CHARS]
        return f"{server['name']}: " + " ".join(part for part in (
            said + ("" if not said or said[-1] in ".!?" else "."), f"Tools: {tools}." if tools else "") if part)

    async def collect(self, app, again=False):
        """again: ask every server that is on, not only the new, the changed and the ones that did not answer."""
        t0, args = time.monotonic(), app.args
        stamp = config_stamp(args)
        if self.servers is None:
            self.read()
        try:
            listed = await hermes_cli(args, "mcp", "list", "--json")
        except (OSError, ValueError, RuntimeError) as e:
            log(f"live: Hermes' MCP servers cannot be listed, the services stay as they were: {e!r}")
            self.stamp = stamp  # not tried again until the config changes or the bridge restarts
            return
        old = {s.get("name"): s for s in self.servers}
        servers = []
        for row in listed if isinstance(listed, list) else []:
            if not isinstance(row, dict) or not row.get("name"):
                continue
            key = f"{row.get('transport')} {row.get('target')}"
            was = old.get(str(row["name"]), {})
            was = was if was.get("key") == key else {}
            servers.append({"name": str(row["name"]), "enabled": bool(row.get("enabled")), "key": key,
                            "description": was.get("description") or "", "tools": was.get("tools") or [],
                            "error": was.get("error"), "collected": was.get("collected")})
        asked = [s for s in servers if s["enabled"] and (again or not s["collected"] or s["error"])]
        await asyncio.gather(*(self.probe(args, s) for s in asked))
        nameless = [s for s in servers if s["enabled"] and s["tools"] and not s["description"]]
        if nameless:
            await self.describe(app, nameless)
        self.servers, self.stamp = servers, stamp
        try:
            path = self.path()
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".json.new")
            temporary.write_text(json.dumps({"config": stamp, "servers": servers}, ensure_ascii=False, indent=1))
            temporary.replace(path)
        except OSError as e:
            log(f"live: cannot keep the services in {self.path()}: {e}")
        on = [s for s in servers if s["enabled"]]
        log(f"live: services for the model's prompt, in {self.path()}: "
            + (", ".join(s["name"] + (f" ({len(s['tools'])} tools)" if not s["error"] else " (no answer)")
                         for s in on) or "none")
            + (f"; off: {', '.join(s['name'] for s in servers if not s['enabled'])}" if len(on) < len(servers) else "")
            + f"; asked {len(asked)} of them, {time.monotonic() - t0:.0f} s")

    @staticmethod
    async def probe(args, server):
        try:
            got = await hermes_cli(args, "mcp", "get", server["name"], "--json", "--probe")
            probe = got.get("probe") if isinstance(got, dict) else None
            if not probe or not probe.get("ok"):
                raise RuntimeError(str((probe or {}).get("error") or "no answer")[:200])
            tools = [[str(t.get("name")), str(t.get("description") or "")] for t in probe.get("tools") or []]
            tools = [t for t in tools if chosen(t[0], got.get("tools"))]
            if [name for name, _ in tools] != [name for name, _ in server["tools"]]:
                server["description"] = ""  # it described other tools: Hermes is asked again
            server["tools"], server["error"] = tools, None
        except (OSError, ValueError, RuntimeError) as e:
            server["error"] = str(e)[:200]  # what it gave before stays
            log(f"live: the MCP server {server['name']} did not give its tools: {server['error']}")
        server["collected"] = time.strftime("%Y-%m-%d %H:%M")

    @staticmethod
    async def describe(app, servers):
        """One line on each of `servers` from Hermes, in a session of its own. Without Hermes they stay empty and
        are asked for at the next collection."""
        if app.hermes is None or not app.model:
            return
        listing = "\n\n".join(f"{s['name']} ({len(s['tools'])} tools): "
                              + "; ".join(f"{name} ({about})" if about else name for name, about in s["tools"][:40])
                              for s in servers)
        body = {"model": app.model, "stream": True,
                "messages": [{"role": "system", "content": DESCRIBE}, {"role": "user", "content": listing}]}
        headers = {**app.hermes, "X-Hermes-Session-Id": time.strftime("keryx-services-%Y%m%d-%H%M%S"),
                   "X-Hermes-Session-Key": app.args.session_key}
        text = ""
        try:
            timeout = aiohttp.ClientTimeout(total=180, sock_connect=10)
            async with app.session.post(f"{app.args.hermes}/chat/completions", json=body, headers=headers,
                                        timeout=timeout) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"HTTP {resp.status} {(await resp.text())[:200]}")
                async for raw in resp.content:
                    line = raw.decode(errors="replace").strip()
                    if line.startswith("data:") and line[5:].strip().startswith("{"):
                        choices = json.loads(line[5:]).get("choices") or [{}]
                        text += (choices[0].get("delta") or {}).get("content") or ""
        except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError, ValueError) as e:
            log(f"live: Hermes did not describe its services, they go by their tools: {e!r}")
            return
        wanted = {s["name"].lower(): s for s in servers}
        for line in text.splitlines():
            match = re.match(r"[\s\-*`]*([\w.\-]+)[`*]*\s*:\s*(.+)", line)
            if match and match[1].lower() in wanted:
                wanted[match[1].lower()]["description"] = match[2].strip(" `*")[:SERVICE_CHARS]


services = Services()


class LiveConversation:
    """From a wake word until nobody has spoken for --follow-up seconds, held by xAI's realtime voice model."""

    def __init__(self, app, number, start, frame):
        self.app = app
        self.args = app.args
        self.mic = app.mic
        self.speaker = app.speaker
        self.number = number
        self.start = start  # log lines inside the conversation count milliseconds from here
        self.began = round(time.time())  # the same moment on the wall clock: what its phrases are kept under
        self.frame = frame  # microphone frame of the wake word
        self.state = "listening"  # then "speaking", "thinking" and back, and "over" at the end
        self.sent = []  # 16 kHz chunks that went to xAI, for --save
        self.said = set()  # every word Keryx has said in this conversation, for telling its echo apart
        self.cursor0 = frame  # microphone frame where the stream to xAI (its second 0) begins
        self.user_talking = False
        self.voice = app.voiceid.tracker() if app.voiceid else None  # who is talking, over the conversation
        self.ending = None  # why the conversation is to end now, on purpose: listen() returns on it
        self.end_after_answer = None  # why it is to end once the answer in progress has been played
        self.failed = None  # the kind of failure, when no session with xAI started (phrases.py)
        self.ws = None
        self.response = None  # the response in progress: its id, or "asked" until the server has named ours
        self.asked_at = 0.0
        self.said_now = ""  # what the response in progress has said so far
        self.calls = {}  # tool calls of the response in progress, by call id
        self.pieces = asyncio.Queue()  # (generation, item, pcm) on the way to the speaker; pcm None ends an answer
        self.generation = 0  # goes up when what is queued and playing is cut
        self.opened = False  # an answer is open on the board
        self.items = {}  # (item id, content index) of speech -> [seconds received, seconds handed to the speaker]
        self.forced = collections.deque()  # texts to say word for word, when it is our turn
        self.owed = False  # the model called a tool without a word: it gets a turn to say what it is doing
        self.forcing = False  # the response we asked for last says a text of ours
        self.request = None  # the request Hermes is working on (`task` is the conversation's own, set by the Assistant)
        self.calling = 0  # calls of MCP tools under way
        self.asked = 0  # requests handed to Hermes in this conversation
        self.relayed = set()  # ids of the speech items that are Hermes' answer, not the model's own words
        self.relaying = False  # the response in progress says Hermes' words
        self.thinking = None  # when the board was last asked for its thinking loop, while it may still be on
        self.said_items = []  # (item id, role) of xAI's conversation, in order, to be able to forget them
        self.turns = []  # (who, text) as spoken, for Hermes to know what a request refers to
        self.heard = None  # the voice ID task of the user's latest utterance, or of the wake phrase before any
        self.told = None  # (name, confidence) of the voice tag the model was told last
        self.untold = None  # a voice tag that came before the session was up
        self.mute_after = None  # seconds to mute the microphone for (0: until unmuted), once the goodbye is said
        self.agent_prompt = pathlib.Path(self.args.live_agent_prompt).expanduser().read_text().strip()
        self.answer_due = 0.0  # until then the model's own answer to the user goes first
        self.stopped_at = None  # when the user last stopped talking, for the latency lines
        self.quiet_since = start
        self.mic_at = start  # when the microphone last gave frames
        self.utterances = {}  # item id -> what the experiment wants to know about each stretch of speech xAI heard
        self.tasks = set()

    @property
    def speaking(self):
        """Keryx is saying something, or about to: a response is running, or its speech is still on its way out."""
        return self.response is not None or self.playing() or not self.pieces.empty()

    @property
    def working(self):
        return self.request is not None and not self.request.done()

    @property
    def answering(self):
        return self.speaking or self.working or bool(self.forced)

    def playing(self):
        sounding = self.speaker.sounding
        return bool(sounding) and sounding[-1][1] is None

    def spawn(self, coroutine):
        """Runs something from code that cannot wait for it."""
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def post(self, event):
        self.spawn(self.send(event))

    async def send(self, event):
        if self.ws is not None and not self.ws.closed:
            try:
                await self.ws.send_str(json.dumps(event))
            except (ConnectionError, RuntimeError) as e:
                log(f"xAI ← {event['type']} not sent: {e!r}", self)

    # ------------------------------------------------------------ events from outside

    def on_wake(self, score):
        if self.failed:
            log(f"wake (score {score}) while saying that no conversation can start: not a new one", self)
            return
        self.quiet_since = None
        if self.speaking and self.args.barge_in:
            log(f"wake word (score {score}) over Keryx: stopping the answer", self)
            self.barge_in()
            self.post({"type": "response.cancel"})
        else:
            log(f"wake (score {score}): already listening", self)

    # ------------------------------------------------------------ the conversation

    def instructions(self):
        """The model's prompt with its parameters and the session's earlier conversations."""
        board = self.app.board
        prompt = pathlib.Path(self.args.live_prompt).expanduser().read_text().strip()
        prompt += f"\n- Now: {time.strftime('%A, %d %B %Y, %H:%M')}"
        if getattr(board, "volume", None) is not None:
            prompt += f"\n- Volume now: {board.volume} of 100"
        if getattr(board, "music_line", None):
            prompt += f"\n- Music from the speaker, as this conversation began: {board.music_line()}"
        prompt += f"\n- Web search of your own: {'on' if self.args.live_web_search else 'off'}"
        if self.args.live_location:
            prompt += f"\n- Where the speaker is: {self.args.live_location}"
        if lines := services.lines(self.app):
            prompt += "\n- Services connected to the agent:" + "".join(f"\n  - {line}" for line in lines)
        if own := servers.prompt():
            prompt += "\n- Services you work yourself:\n" + own
        if self.app.voiceid:
            prompt += (f"\n- Voice recognition: on; it knows {', '.join(self.app.voiceid.names[:-1])}, the people who "
                       "live here")
        else:
            prompt += "\n- Voice recognition: off"
        if past := earlier(self.app.history, time.time(), self.began):
            prompt += "\n\nEarlier conversations, oldest first:\n" + past
            log(f"live: {len(past)} chars of this session's earlier conversations go into the prompt", self)
        return prompt

    def session_update(self, voice):
        board = self.app.board
        tools = TOOLS + [tool for tool, able in ((VOLUME, hasattr(board, "set_volume")),
                                                 (MUTE, getattr(board, "mute_for", None)),
                                                 (FALSE_WAKE, getattr(board, "label_wake", None)),
                                                 (NOW_PLAYING, getattr(board, "now_playing", None))) if able]
        tools += [tool for tool in MUSIC if tool["name"] != "get_queue" or getattr(board, "music_queue", None)] \
            if getattr(board, "music_control", None) else []
        tools += web_search(self.args) + servers.functions()
        detection = {"type": "server_vad", "silence_duration_ms": self.args.live_silence}
        if self.args.live_threshold is not None:
            detection["threshold"] = self.args.live_threshold
        return {"type": "session.update", "session": {
            "voice": voice,
            "instructions": self.instructions(),
            "turn_detection": detection,
            # the microphone's reader gives 16 kHz whatever its own frame clock is (48 kHz on the USB card)
            "audio": {"input": {"format": {"type": "audio/pcm", "rate": STT_RATE},
                                "transcription": {"model": "grok-transcribe"}},
                      "output": {"format": {"type": "audio/pcm", "rate": self.speaker.rate}}},
            "tools": tools,
        }}

    async def run(self, score):
        print(flush=True)
        log(f"=== conversation {self.number}: wake (score {score}), mic {self.mic.level():.0f} dBFS "
            "over the last second", self)
        try:
            t0 = time.monotonic()
            ws = None
            try:
                asked = servers.refresh(self.app.session)
                secret = await self.secret()
                voice = self.args.live_voice or self.args.voice
                log(f"live: client secret by {secret['how']} in {(time.monotonic() - t0) * 1000:.0f} ms", self)
                await asyncio.wait({asked}, timeout=MCP_WAIT)  # a slower one keeps what it said last
                t0 = time.monotonic()
                ws = await asyncio.wait_for(self.app.session.ws_connect(
                    secret["url"], protocols=[f"xai-client-secret.{secret['token']}"], heartbeat=None,
                    max_msg_size=1 << 23), CONNECT_WAIT)
                await ws.send_str(json.dumps(self.session_update(voice)))
                # a socket is not a session yet: without the settings there is no persona and no tools
                if why := await self.configured(ws, voice):
                    raise RuntimeError(why)
            except (XaiError, RuntimeError, ValueError, KeyError, OSError, aiohttp.ClientError,
                    asyncio.TimeoutError) as e:
                if ws is not None:
                    self.spawn(ws.close())  # not waited for: a server that is not answering takes 10 s to close
                return await self.cannot_start(e)
            except asyncio.CancelledError:  # the conversation was dropped while it was being set up
                if ws is not None:
                    await ws.close()
                raise
            async with ws:
                self.ws = ws
                self.tell_voice()  # who called, if the wake clip has already said
                backlog = (self.mic.frames - self.frame) / self.mic.rate + self.args.preroll
                log(f"live: xAI session ready in {(time.monotonic() - t0) * 1000:.0f} ms, voice {voice}, "
                    f"{self.args.live_silence} ms of silence ends a turn"
                    + (f", threshold {self.args.live_threshold:g}" if self.args.live_threshold is not None else "")
                    + (f", microphone {self.args.live_mic_gain:+g} dB" if self.args.live_mic_gain else "")
                    + (f", microphone {self.args.live_duck:g} dB while Keryx talks" if self.args.live_duck else "")
                    + f"; sending {backlog:.2f} s of buffered audio, then live", self)
                first = self.frame - int(self.args.preroll * self.mic.rate)
                workers = [asyncio.create_task(self.send_audio(ws, first)), asyncio.create_task(self.play())]
                self.mic_at = time.monotonic()  # the microphone is watched from here on
                self.quiet_since = self.mic_at  # and so is silence: a slow start is not the user's
                try:
                    await self.listen(ws)
                finally:
                    for task in workers:
                        task.cancel()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - one broken conversation should not stop the loop
            log(f"ERROR: {e!r}", self)
            traceback.print_exc()
        finally:
            self.state = "over"
            await self.close()

    async def secret(self):
        """The client secret this conversation's session is opened with (xai.py): on the subscription the bridge is
        signed in to, else on the API key. Within SECRET_WAIT in all, or xAI counts as unreachable: a wake on a dead
        network does not wait for every try of every credential. What was asked goes on without the conversation,
        since a renewal of the sign-in under way has to be stored: xAI gives its new refresh token once."""
        minting = asyncio.ensure_future(xai.client_secret(self.app.session))
        MINTING.add(minting)
        minting.add_done_callback(MINTING.discard)
        minting.add_done_callback(lambda task: task.cancelled() or task.exception())  # seen, whoever still waits
        if not (await asyncio.wait({minting}, timeout=SECRET_WAIT))[0]:
            raise XaiError("unreachable", f"no client secret from xAI within {SECRET_WAIT:g} s")
        return minting.result()

    async def cannot_start(self, error):
        """No session with xAI, so no voice to say so: the speaker says why with the phrase recorded in advance for
        that kind of failure (phrases.py), at the pace it is spoken, or plays the board's "end" sound while that
        phrase is not recorded. Then the conversation is over; the next wake word tries anew."""
        self.failed, why = failure(error)
        log(f"live: no session with xAI ({self.failed}): {why}", self)
        phrases, speaker = self.app.phrases, self.speaker
        recorded = phrases.recorded(self.failed)
        if recorded is None:
            log(f"live: the phrase for it is not recorded yet ({phrases.folder}): the board's end sound instead",
                self)
            self.ending = f"no session with xAI ({self.failed})"  # close() plays the sound for an end on purpose
            phrases.start(self.app.session, self.app.xai)  # for the next time: this wake does not wait for it
            return
        text, pcm = recorded
        log(f"live: saying the recorded phrase for it, {len(pcm) / 2 / speaker.rate:.1f} s: {text!r}", self)
        if self.playing():
            await speaker.drain()  # something said on its own is still coming out
        speaker.first_sound = None
        step = int(PIECE * speaker.rate) * 2
        for start in range(0, len(pcm), step):
            while speaker.queued() > LEAD and not self.ending:
                await asyncio.sleep(0.02)
            if self.ending:  # the end command, a false wake by the wake check: close() stops what is playing
                log(f"conversation ended: {self.ending}", self)
                return
            await speaker.feed(pcm[start:start + step])
        await speaker.end()
        await speaker.drain()

    async def configured(self, ws, voice):
        """Waits for xAI to take the session's settings (`session.updated`); None, or why it did not: an error, the
        socket gone, or nothing within SETUP_WAIT. xAI takes a voice it does not know without a word and speaks as
        another: that only goes into the log."""
        deadline = time.monotonic() + SETUP_WAIT
        while (left := deadline - time.monotonic()) > 0:
            try:
                msg = await ws.receive(timeout=left)
            except asyncio.TimeoutError:
                break
            if msg.type != aiohttp.WSMsgType.TEXT:
                return f"the socket ended before the session was set up ({msg.type.name} {msg.data!r})"
            event = json.loads(msg.data)
            if event.get("type") == "error":
                return f"xAI refused the session: {json.dumps(event.get('error') or event, ensure_ascii=False)[:300]}"
            if event.get("type") == "session.updated":
                self.on_session(event)
                took = str((event.get("session") or {}).get("voice") or "")
                if took.lower() != voice.lower():
                    log(f"live: xAI does not know the voice {voice!r} and speaks as {took!r} (--live-voice)", self)
                return None
        return f"xAI did not take the session's settings within {SETUP_WAIT:g} s"

    async def close(self):
        # a conversation that ends in the middle of things (the stop button, a mute, the board gone, end --now)
        working, unheard = self.working, self.cut_short()
        self.drop_task("the conversation is over")
        if unheard:
            self.note("[The conversation ended while your previous answer was being spoken; the user may not have "
                      "heard all of it]")
        elif working:
            self.note("[The conversation ended before you answered the previous request]")
        self.summary()
        if self.thinking and not self.ending:
            await self.app.board.sound("stop", self)
        if self.ending:
            await self.app.board.sound("end", self)
        await self.app.board.listen_stop(self)
        if self.mute_after is not None and self.ending:
            muted = await self.app.board.mute_for(True, self.mute_after or None)
            log(f"microphone muted on request: the board says {muted}", self)
        self.save()

    def save(self):
        """--save: what went to xAI, as a WAV file."""
        directory = self.args.save
        if directory is None or not self.sent:
            return
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{time.strftime('%Y%m%d-%H%M%S')}.wav"
        with wave.open(str(path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(STT_RATE)
            w.writeframes(b"".join(self.sent))
        log(f"saved what went to xAI: {path}", self)

    def end(self, reason, after_answer=False):
        """Ends the conversation without waiting for silence: now, or once the answer in progress has been played
        (an answer cut short by the user cancels that)."""
        if after_answer and self.answering:
            log(f"the conversation ends after this answer: {reason}", self)
            self.end_after_answer = reason
        else:
            self.ending = reason

    def keryx_said(self, text):
        """Words Keryx says in this conversation, the model's, Hermes' or said on its own (server.py): a transcript
        made of them is its echo (`echo_share`)."""
        self.said.update(words(text))

    async def send_audio(self, ws, cursor):
        mic = self.mic
        read = mic.reader()
        cursor = max(cursor, mic.oldest())
        self.cursor0 = cursor
        duck = 10 ** (self.args.live_duck / 20) if self.args.live_duck else 1.0
        gain = 10 ** (self.args.live_mic_gain / 20)  # voice ID and the wake check hear the microphone as it is
        step = mic.chunk * UP_CHUNKS  # in the microphone's frames; what the reader makes of them is 16 kHz PCM
        sent, window = 0, []
        while True:
            n = (mic.frames - cursor) // step * step
            if n == 0:
                await asyncio.sleep(0.01)
                continue
            self.mic_at = time.monotonic()
            for start in range(cursor, cursor + n, step):
                pcm = apply_gain(read(start, start + step).tobytes(), gain)
                if duck != 1.0 and self.playing():
                    pcm = apply_gain(pcm, duck)
                self.sent.append(pcm)
                await ws.send_str(json.dumps({"type": "input_audio_buffer.append",
                                              "audio": base64.b64encode(pcm).decode("ascii")}))
                sent += len(pcm) // 2
                window.append(pcm)
            cursor += n
            if sum(len(pcm) for pcm in window) // 2 >= STT_RATE * self.args.meter:
                level = dbfs(np.frombuffer(b"".join(window), np.int16))
                log(f"xAI ← {sent / STT_RATE:5.1f} s sent, last {self.args.meter:g} s {level:.0f} dBFS "
                    f"({'Keryx talking' if self.playing() else 'quiet'})", self)
                window = []

    async def play(self):
        """Hands the answer to the speaker at the pace it is spoken: xAI sends it much faster, and what is not yet
        on the board can still be dropped when the user interrupts."""
        speaker, rate = self.speaker, self.speaker.rate
        while True:
            generation, item, pcm = await self.pieces.get()
            if generation != self.generation:
                continue  # cut while it waited
            if pcm is None:
                # responses that follow one another (Hermes' sentences) are one stretch of sound on the board
                more = not self.pieces.empty() or self.response is not None or self.forced
                if self.opened and not more:
                    await speaker.end()
                    self.opened = False
                continue
            if not self.opened:
                if self.playing():
                    await speaker.drain()  # the board is still finishing, or fading out, the answer before
                if generation != self.generation:
                    continue
                self.opened = True
                speaker.first_sound = None
            while speaker.queued() > LEAD and generation == self.generation:
                await asyncio.sleep(0.02)
            if generation != self.generation:
                continue
            await speaker.feed(pcm)
            if item in self.items:
                self.items[item][1] += len(pcm) / 2 / rate

    def cut(self):
        """Stops what Keryx is saying: drops what is queued, stops the board, and tells the model how much of each
        thing it was saying was heard, so it does not think it said the rest. Returns the ids of what was cut."""
        self.generation += 1
        while not self.pieces.empty():
            self.pieces.get_nowait()
        playing = self.playing()
        ahead = self.speaker.queued() if playing else 0.0  # handed to the speaker and not played yet
        dropped = self.speaker.clear() if playing else 0.0
        self.opened = False
        cut = []
        for item, (received, fed) in reversed(list(self.items.items())):
            heard = max(0.0, fed - ahead)
            ahead = max(0.0, ahead - fed)
            if heard < received - 0.05:
                cut.append(item[0])
                self.post({"type": "conversation.item.truncate", "item_id": item[0], "content_index": item[1],
                           "audio_end_ms": int(heard * 1000)})
                log(f"cut {'Hermes' if item[0] in self.relayed else 'the model'}'s words: {heard:.1f} of "
                    f"{received:.1f} s heard", self)
        if dropped:
            log(f"{dropped:.1f} s dropped from the board", self)
        self.items.clear()
        return cut

    def cut_short(self):
        """Stops what Keryx is saying (`cut`); whether words of Hermes' were being said, or still to be said."""
        hermes = bool(self.forced) or (self.relaying and self.response is not None)
        return any(item in self.relayed for item in self.cut()) or hermes

    def note(self, text):
        """What Hermes should know with its next request: it keeps its whole answers, heard or not."""
        log(f"note for Hermes: {text}", self)
        self.app.notes.append(text)

    def barge_in(self):
        """The user cut in on what Keryx was saying. When that was Hermes' answer, the rest of it is not said, the
        request is dropped if Hermes is still at it, and Hermes hears about it with the next request."""
        if self.cut_short():
            self.drop_task("the user cut in on Hermes' answer")
            self.note("[The user interrupted Keryx while your previous answer was being spoken; they may not have "
                      "heard all of it]")

    async def listen(self, ws):
        while True:
            now = time.monotonic()
            self.pump()
            # the moment after the user stops belongs to the model's answer, which is about to start
            busy = self.user_talking or self.answering or self.owed or self.calling or now < self.answer_due
            self.state = "speaking" if self.playing() else "thinking" if busy and not self.user_talking \
                else "listening"
            self.think(now)
            if self.opened and self.response is None and self.pieces.empty() and not self.forced and \
                    self.speaker.queued() <= 0:
                self.pieces.put_nowait((self.generation, None, None))  # an answer left open for more that never came
            if self.mute_after is not None and not busy:
                self.ending = "the microphone is muted on request"
            if self.end_after_answer and not busy:
                self.ending = self.end_after_answer
            if self.ending:
                log(f"conversation ended: {self.ending}", self)
                return
            if busy:
                self.quiet_since = None
            elif self.quiet_since is None:
                self.quiet_since = now
                log(f"listening for {'a follow-up' if self.utterances else 'the user'}", self)
            else:
                limit = self.args.follow_up if self.utterances else self.args.silence
                if now - self.quiet_since > limit:
                    log(f"nobody spoke for {limit:g} s", self)
                    return
            if now - self.mic_at > MIC_STALL:
                # the user should hear that Keryx no longer listens: this end gets the chime too
                self.ending = f"no microphone audio for {MIC_STALL:g} s: the board stopped streaming (its 120 s limit)"
                continue
            try:
                msg = await ws.receive(timeout=0.25)
            except asyncio.TimeoutError:
                continue
            if msg.type != aiohttp.WSMsgType.TEXT:
                log(f"xAI: socket ended ({msg.type.name} {msg.data!r} {msg.extra!r})", self)
                return
            event = json.loads(msg.data)
            handler = self.HANDLERS.get(event.get("type"))
            if handler is not None:
                handler(self, event)
            elif self.args.verbose and event.get("type") != "ping":
                log(f"xAI → {json.dumps(event, ensure_ascii=False)[:300]}", self)

    def think(self, now):
        """The board's quiet thinking loop while Hermes works and nobody is talking. Anything louder the board plays
        stops it, so it is asked for again after every word of the model's."""
        if not self.args.thinking_sound:
            return
        if self.thinking and self.playing():
            self.thinking = None
        quiet = not (self.user_talking or self.speaking or self.forced or self.owed)
        if self.working and quiet and (self.thinking is None or now - self.thinking > THINKING_AGAIN):
            self.thinking = now
            self.spawn(self.app.board.sound("thinking", self))
        elif self.thinking and not self.working:
            self.thinking = None
            self.spawn(self.app.board.sound("stop", self))

    def pump(self):
        """Starts what waits for our turn — a text to say word for word, then a turn the model is owed — once no
        response is running, the user is not talking and their own answer has had its chance to start."""
        now = time.monotonic()
        if self.response == "asked" and now - self.asked_at > ASKED_WAIT:
            log(f"xAI never acknowledged the response we asked for {ASKED_WAIT:g} s ago", self)
            self.response = None
        if self.response is not None or self.user_talking or now < self.answer_due:
            return
        if self.forced:
            text = self.forced.popleft()
            log(f"xAI ← force_message ({len(text)} chars): {text!r}", self)
            event = {"type": "conversation.item.create",
                     "item": {"type": "force_message", "role": "assistant", "interruptible": True,
                              "content": [{"type": "output_text", "text": text}]}}
        elif self.owed:
            self.owed = False
            log("xAI ← response.create: the model is owed a turn after a tool call", self)
            event = {"type": "response.create"}
        else:
            return
        self.response, self.asked_at, self.said_now = "asked", now, ""
        self.forcing = event["type"] != "response.create"
        self.post(event)

    # ------------------------------------------------------------ the agent

    def tool(self, call):
        """A tool call of the model's, answered at once: Hermes works in the background."""
        name, call_id = call.get("name"), call.get("call_id")
        try:
            arguments = json.loads(call.get("arguments") or "{}")
        except (TypeError, ValueError):
            arguments = {}
        arguments = arguments if isinstance(arguments, dict) else {}
        text = str(arguments.get("request") or arguments.get("message") or "").strip()
        log(f"xAI → tool {name}({', '.join(f'{k}={v!r}' for k, v in arguments.items())})", self)
        if name == "ask_hermes" and not text:
            output = {"error": "No request given."}
        elif name == "ask_hermes" and self.working:
            output = {"status": "busy", "note": "The task already running was not replaced and this request was not "
                                                "started. If it changes that task call steer_hermes; otherwise wait "
                                                "for its result."}
        elif name == "ask_hermes":
            self.delegate(text)
            output = {"status": "working"}
        elif name == "steer_hermes" and not text:
            output = {"error": "No change given."}
        elif name == "steer_hermes" and not self.working:
            # the task it means is over, its answer said: what the user adds to it is the next task, and the latest
            # of the conversation, which goes with every request, says what it adds to
            log("no task is running: the change is taken as a new task", self)
            self.delegate(text)
            output = {"status": "working", "note": "The earlier task was already finished, so this was started as a "
                                                   "new one."}
        elif name == "steer_hermes":
            self.drop_task("the user changed it")
            self.delegate(text, changed=True)
            output = {"status": "steered"}
        elif name == "cancel_hermes":
            if self.working:
                self.note("[The user cancelled the previous request while you were working on it]")
            self.drop_task("the user cancelled it")
            output = {"status": "cancelled"}
        elif name == "new_session":
            stopped = self.working
            self.forget()
            also = str(arguments.get("also") or "").strip()
            output = {"status": "new session", **({"note": "The task under way was stopped."} if stopped else {}),
                      **({"now": f"Do what else the user asked for, unless you already have: {also}"} if also else {})}
        elif name == "end_conversation":
            self.end_after_answer = "the model ended it"  # once what is being said, the goodbye, has been played
            output = {"status": "ending"}
        elif name in ("set_volume", "mute_microphone", "false_wake"):
            self.spawn(self.device(name, call_id, arguments, len(words(self.said_now)) >= 2))
            return  # answered when the board has
        elif name == "now_playing" and getattr(self.app.board, "now_playing", None):
            self.calling += 1
            self.spawn(self.music_tool(call_id, name, self.app.board.now_playing()))
            return  # answered when PipeWire and the player have
        elif name == "get_queue" and getattr(self.app.board, "music_queue", None):
            self.calling += 1
            self.spawn(self.music_tool(call_id, name, self.app.board.music_queue()))
            return  # answered when the player has
        elif name in ("music_control", "play_music", "mute_music") and getattr(self.app.board, "music_control", None):
            said = lambda key: str(arguments.get(key) or "").strip().lower()  # noqa: E731
            if name == "music_control":
                action, uri = said("action").replace(" ", "_"), None
                known = action in ("pause", "resume", "next", "previous", "shuffle_on", "shuffle_off")
            elif name == "play_music":
                action, uri = "queue" if said("when") == "queue" else "play", str(arguments.get("uri") or "").strip()
                known = True
            else:
                action, uri = {"on": "mute", "off": "unmute"}.get(said("mute")), None
                known = action is not None
            if known:
                self.calling += 1
                self.spawn(self.music_tool(call_id, name, self.app.board.music_control(action, uri)))
                return  # answered when the player has
            output = {"error": "action is one of pause, resume, next, previous, shuffle_on, shuffle_off"
                      if name == "music_control" else "mute is on or off"}
        elif name in servers.offered():
            self.calling += 1
            self.spawn(self.service(name, call_id, arguments))
            return  # answered when the server has
        else:
            output = {"error": f"Unknown tool: {name}"}
        log(f"xAI ← tool result {json.dumps(output)[:120]}", self)
        self.post({"type": "conversation.item.create",
                   "item": {"type": "function_call_output", "call_id": call_id, "output": json.dumps(output)}})
        refused = "error" in output or output.get("status") == "busy"
        if (len(words(self.said_now)) < 2 or refused or "now" in output) and name != "end_conversation":
            # a tool called in silence: the model gets a turn to say what it is doing. And one after a call that was
            # not carried out, whatever it has said: it has just promised the user something that is not happening
            self.owed = True

    async def device(self, name, call_id, arguments, spoke):
        """What the speaker does itself: the volume, the microphone, the wake log."""
        board = self.app.board
        try:
            if name == "set_volume":
                level = re.fullmatch(r"([+\-−]?)(\d{1,3})", str(arguments.get("level") or "").replace(" ", ""))
                if not level:
                    output = {"error": "level is a volume from 0 to 100, or a change such as +10 or -10"}
                else:
                    number = min(100, int(level[2]))
                    message = {"delta": -number if level[1] in ("-", "−") else number} if level[1] \
                        else {"value": number}
                    volume = await board.set_volume(message)
                    output = {"volume": volume} if volume is not None else {"error": "the speaker did not answer"}
            elif name == "mute_microphone":
                try:
                    minutes = max(0.0, float(str(arguments.get("minutes") or 0).replace(",", ".")))
                except ValueError:
                    minutes = 0.0
                self.mute_after = minutes * 60
                output = {"status": "the microphone goes off once your goodbye has been said"}
            else:
                wake = await board.label_wake("false")
                if wake:
                    self.end_after_answer = "a false wake, the user said"
                output = {"labelled": wake["id"]} if wake else {"error": "there is no wake to label"}
        except Exception as e:  # noqa: BLE001 - the model hears that it did not work
            log(f"ERROR in {name}: {e!r}", self)
            output = {"error": str(e)[:200]}
        log(f"xAI ← tool result {json.dumps(output)[:120]}", self)
        await self.send({"type": "conversation.item.create",
                         "item": {"type": "function_call_output", "call_id": call_id, "output": json.dumps(output)}})
        if not spoke or "error" in output:  # as in tool(): what it said was done was not
            self.owed = True

    async def music_tool(self, call_id, name, work):
        """What music plays now, or an order to it (music.py). As with a service's tool, the model speaks once it
        has the answer. (Not named `playing`: that is whether Keryx's own speech is coming out of the speaker.)"""
        try:
            try:
                output = await work
            except Exception as e:  # noqa: BLE001 - the model hears that it did not work
                log(f"ERROR in {name}: {e!r}", self)
                output = {"error": str(e)[:200]}
            log(f"xAI ← tool result {json.dumps(output, ensure_ascii=False)[:200]}", self)
            await self.send({"type": "conversation.item.create",
                             "item": {"type": "function_call_output", "call_id": call_id,
                                      "output": json.dumps(output, ensure_ascii=False)}})
        finally:
            self.calling -= 1
        if not self.calling:
            self.owed = True

    async def service(self, name, call_id, arguments):
        """A tool of an MCP server. The model says nothing before it has the answer, so it always gets a turn then:
        one for all the calls it made together."""
        t0 = time.monotonic()
        try:
            output = json.dumps(await servers.call(self.app.session, name, arguments), ensure_ascii=False)
            log(f"xAI ← {name} in {(time.monotonic() - t0) * 1000:.0f} ms: {output[:200]}", self)
            await self.send({"type": "conversation.item.create",
                             "item": {"type": "function_call_output", "call_id": call_id, "output": output}})
        finally:
            self.calling -= 1
        if not self.calling:
            self.owed = True

    def forget(self):
        """A new session in the middle of a conversation: Hermes gets a new chat, and the model loses the earlier
        conversations from its prompt and this one from its context. The utterance that asked for it stays, since it
        may ask for more, and so do the voice tags (the system's items)."""
        self.drop_task("a new session")
        old = self.app.session_id
        self.app.new_session()
        self.app.touch()
        log(f"new session on request: Hermes session {self.app.session_id} after {old}", self)
        said = [i for i, (who, _) in enumerate(self.turns) if who == "User"]
        self.turns = self.turns[said[-1]:] if said else []
        asked = [i for i, (_, role) in enumerate(self.said_items) if role == "user"]
        last = asked[-1] if asked else 0
        gone = [item for item, role in self.said_items[:last] if role != "system"]
        self.said_items = [kept for kept in self.said_items if kept[0] not in gone]
        self.post({"type": "session.update", "session": {"instructions": self.instructions()}})
        for item in gone:
            self.post({"type": "conversation.item.delete", "item_id": item})

    def delegate(self, request, changed=False):
        self.asked += 1
        self.request = asyncio.create_task(self.ask(request, Exchange(self.asked), changed))

    def drop_task(self, why):
        """Stops the request to Hermes, if one is running, and whatever of its answer was still to be said."""
        if self.working:
            log(f"request {self.asked} to Hermes dropped: {why}", self)
            self.request.cancel()
        self.request = None
        self.forced.clear()
        if self.thinking:
            self.thinking = None
            self.spawn(self.app.board.sound("stop", self))

    def context(self):
        """The latest of what was said aloud: the request Hermes gets is the model's restatement, and Hermes' own
        session holds only the requests before it, not the talk around them."""
        text = "\n".join(f"{who}: {said}" for who, said in self.turns[-CONTEXT_TURNS:])[-CONTEXT_CHARS:]
        return f"[The spoken conversation so far, newest last:\n{text}]" if text else ""

    async def ask(self, request, exchange, changed):
        """One request to Hermes; its answer is said sentence by sentence as it comes."""
        log(f"--- request {exchange.number} to Hermes{' (a change)' if changed else ''}: {request!r}", self)
        heard = await self.app.voice_tag(self.heard, self)  # who said the utterance that led to the request
        text = "\n".join(part for part in (self.context(), CHANGED if changed else "",
                                           f"{heard.text} {request}" if heard else request) if part)
        reply, spoken, t0 = "", "", time.monotonic()
        stream = self.app.hermes_stream(text, exchange, self, self.agent_prompt)
        following = None  # the read of the next piece of the answer
        try:
            while True:
                if following is None:
                    following = asyncio.ensure_future(anext(stream))
                # Hermes keeps the stream open for seconds after its last word, and the last sentence has no next
                # one to show that it is over: a sentence end with nothing after it for a moment is said as it is
                tail = reply[len(spoken):]
                ended = tail.strip() and TAIL.search(tail) and tags_closed(tail)
                if not (await asyncio.wait({following}, timeout=TAIL_WAIT if ended else None))[0]:
                    spoken = reply
                    self.say(tail)
                    continue
                try:
                    delta = following.result()
                except StopAsyncIteration:
                    break
                following = None
                if not reply:
                    log(f"Hermes → first words {(time.monotonic() - t0) * 1000:.0f} ms after the request", self)
                reply += delta
                pending = reply[len(spoken):]
                # the last sentence end outside a wrapping speech tag: each tag goes out whole
                ends = [m for m in SENTENCE_END.finditer(pending) if tags_closed(pending[:m.end()])]
                if ends:
                    spoken += pending[:ends[-1].end()]
                    self.say(pending[:ends[-1].end()])
            self.say(reply[len(spoken):])
            log(f"Hermes answered request {exchange.number} in {time.monotonic() - t0:.1f} s, "
                f"{len(reply.strip())} chars" + ("" if reply.strip() else ": nothing to say"), self)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - the conversation goes on
            log(f"ERROR from Hermes: {e!r}", self)
            traceback.print_exc()
            self.say("Не получилось: агент не ответил.")
        finally:
            if following is not None and not following.done():
                following.cancel()
                await asyncio.gather(following, return_exceptions=True)
            await stream.aclose()  # closes the request: Hermes stops working on it
            self.app.touch()

    def say(self, text):
        """Queues a text to be said word for word, in the model's voice."""
        if text := speakable(text).strip():
            self.forced.append(text)

    # ------------------------------------------------------------ what xAI sends

    def echo_share(self, text):
        """The share of a transcript's words that Keryx itself has said in this conversation, or None without
        words to judge by."""
        heard = [w for w in words(text) if len(w) > 2]
        if not heard:
            return None
        return sum(any(similar(w, said) for said in self.said) for w in heard) / len(heard)

    def hear_voice(self, utterance, text, turn=None):
        """Voice ID of an utterance from its sound: a task that gives its Heard, or None without voice ID or the
        utterance's times. xAI counts them in ms of the audio it was sent; the end comes after the silence that ended
        the turn. The voice ID log, if on, gets the utterance with its text."""
        if self.voice is None or utterance.get("start") is None or utterance.get("end") is None:
            return None
        rate = self.mic.rate
        start = utterance["start"] / 1000
        end = max(start, utterance["end"] / 1000 - self.args.live_silence / 1000)
        pcm = self.mic.reader()(int(self.cursor0 + (start - VOICE_PAD) * rate),
                                int(self.cursor0 + (end + VOICE_PAD) * rate))
        if len(pcm) < 0.3 * STT_RATE:
            return None
        return self.voice_task(pcm.astype(np.float32) / 32768, start, end, text, turn)

    def hear_wake(self, pcm):
        """Voice ID of the wake phrase, from the end of the board's wake clip (16 kHz PCM16 that ends where the wake
        word fired): who called is known before the session is up, and the model is told ahead of the first
        utterance, whose own voice ID comes only after the answer to it has begun. The first utterance's belief
        starts from it. Not kept in the voice ID log: the clip is in the wake log."""
        if self.voice is None or self.heard is not None or len(pcm) < STT_RATE:
            return
        audio = np.frombuffer(pcm, dtype=np.int16)[-int(WAKE_VOICE * STT_RATE):].astype(np.float32) / 32768
        end = self.args.preroll  # where the wake word fired, on the clock of the audio xAI gets
        self.heard = self.voice_task(audio, end - WAKE_VOICE, end, None)

    def voice_task(self, audio, start, end, text, turn=None):
        """Voice ID in a thread; its tag goes to the log and, when it is news, to the model. text None: the wake
        phrase."""
        voicelog = self.app.voicelog if text is not None else None

        def work():
            heard = self.voice.hear(audio, start, end)
            if voicelog is not None:
                voicelog.write(audio, heard, conversation=self.number, text=text)
            return heard

        task = asyncio.create_task(asyncio.to_thread(work))

        def done(t):
            if t.cancelled():
                return
            if t.exception():
                log(f"voice ID: ERROR {t.exception()!r}", self)
                return
            log(f"voice: {t.result().describe()}" + ("" if text is not None else ", the wake phrase"), self)
            self.tell_voice(t.result())
            if turn is not None:  # the phrase as it is kept for later conversations
                turn["name"] = t.result().name
                self.app.save_history()

        task.add_done_callback(done)
        return task

    def tell_voice(self, heard=None):
        """Tells the model who is speaking: the voice tag as a line of the conversation that is nobody's turn. Only
        when it is news: another speaker, or the same one much more or less surely. Before the session is up the
        tag waits for it."""
        heard = heard or self.untold
        if heard is None or self.state == "over":
            return
        if self.ws is None:
            self.untold = heard
            return
        self.untold = None
        if self.told and self.told[0] == heard.name and abs(self.told[1] - heard.confidence) < VOICE_NEWS:
            return
        self.told = (heard.name, heard.confidence)
        log(f"xAI ← {heard.text}: who is speaking", self)
        self.post({"type": "conversation.item.create",
                   "item": {"type": "message", "role": "system",
                            "content": [{"type": "input_text", "text": heard.text}]}})

    def on_speech_started(self, event):
        over = self.speaking
        self.user_talking = True
        self.quiet_since = None
        self.utterances[event.get("item_id")] = {"over": over, "text": None, "level": self.mic.level(0.5),
                                                 "start": event.get("audio_start_ms")}
        log(f"xAI → speech started{' OVER KERYX' if over else ''}: mic {self.mic.level(0.5):.0f} dBFS over the last "
            "0.5 s", self)
        if over and self.args.barge_in:
            self.barge_in()  # xAI has stopped its own response itself
        elif over:
            # xAI stops writing its answer whatever we do; what it has already sent, usually most of it, is played out
            log("talking over Keryx: what it has received of its answer is played out (--no-barge-in)", self)
        if self.end_after_answer or self.mute_after is not None:
            log("the user goes on: the conversation does not end "
                f"({self.end_after_answer or 'the microphone was to be muted'})", self)
            self.end_after_answer = self.mute_after = None

    def on_speech_stopped(self, event):
        self.user_talking = False
        if event.get("item_id") in self.utterances:
            self.utterances[event["item_id"]]["end"] = event.get("audio_end_ms")
        self.stopped_at = time.monotonic()
        self.answer_due = self.stopped_at + ANSWER_WAIT
        log("xAI → speech stopped", self)

    def on_transcript(self, event):
        if event.get("status") == "in_progress":
            return  # xAI repeats it while the user is still talking; the last one is the utterance
        text = str(event.get("transcript") or "").strip()
        utterance = self.utterances.setdefault(event.get("item_id"), {"over": False, "text": None, "level": None})
        utterance["text"] = text
        share = self.echo_share(text)
        utterance["echo"] = share
        own = "" if share is None else f"; {share:.0%} of its words are Keryx's own" + \
            (" — its echo?" if share >= 0.6 and utterance["over"] else "")
        log(f"xAI → heard{' over Keryx' if utterance['over'] else ''}: {text!r}{own}", self)
        if not text:
            return
        print(f"\n    you:   {text}\n", flush=True)
        self.app.touch()  # a phrase: the Hermes session's idle time counts from the last one
        self.turns.append(("User", text))
        self.heard = self.hear_voice(utterance, text, self.app.remember(self, "user", text)) or self.heard
        phrases = self.app.stop_phrases
        if phrases is not None and (phrase := phrases.match(text)):
            log(f"the stop phrase «{phrase}»", self)
            self.drop_task("the stop phrase")
            self.cut()
            self.post({"type": "response.cancel"})
            self.note(f"[The user ended the conversation by saying «{text}»]")
            self.end(f"stop phrase «{phrase}»")

    def on_response_created(self, event):
        self.relaying = self.response == "asked" and self.forcing
        self.response = (event.get("response") or {}).get("id") or "unnamed"
        self.said_now, self.calls = "", {}
        self.answer_due = 0.0
        after = f" {(time.monotonic() - self.stopped_at) * 1000:.0f} ms after the user stopped" \
            if self.stopped_at and not self.relaying else ""
        log(f"xAI → response {self.response[:8]}{' (Hermes words)' if self.relaying else ''}{after}", self)

    def on_audio(self, event):
        pcm = base64.b64decode(event.get("delta") or event.get("audio") or "")
        item = (event.get("item_id"), int(event.get("content_index") or 0))
        if item not in self.items:
            for old in list(self.items)[:-8]:
                del self.items[old]
            self.items[item] = [0.0, 0.0]
            if self.relaying:
                self.relayed.add(item[0])
            elif self.stopped_at:
                log(f"xAI → first audio {(time.monotonic() - self.stopped_at) * 1000:.0f} ms after the user "
                    "stopped", self)
                self.stopped_at = None
        rate = self.speaker.rate
        self.items[item][0] += len(pcm) / 2 / rate
        step = int(PIECE * rate) * 2
        for i in range(0, len(pcm), step):
            self.pieces.put_nowait((self.generation, item, pcm[i:i + step]))

    def on_said_delta(self, event):
        self.said_now += event.get("delta") or ""
        self.keryx_said(untagged(event.get("delta") or ""))  # before its echo can come back

    def on_said(self, event):
        text = str(event.get("transcript") or "").strip()
        self.keryx_said(untagged(text))
        if text:
            self.turns.append(("Keryx", untagged(text)))
            self.app.remember(self, "keryx", untagged(text))
            print(f"\n    keryx: {text}\n", flush=True)

    def on_item(self, event):
        item = event.get("item") or {}
        if item.get("id") and all(item["id"] != known for known, _ in self.said_items):
            self.said_items.append((item["id"], item.get("role")))

    def on_item_done(self, event):
        item = event.get("item") or {}
        if item.get("type") == "function_call" and item.get("call_id"):
            self.calls[item["call_id"]] = item

    def on_response_done(self, event):
        self.app.touch()  # Keryx's phrase counts as the user's does
        response = event.get("response") or {}
        status = response.get("status")
        usage = event.get("usage") or response.get("usage") or {}
        log(f"xAI → response {str(response.get('id'))[:8]} {status}"
            + (f", {usage['output_audio_seconds']:.1f} s of speech" if usage.get("output_audio_seconds") else ""),
            self)
        for item in response.get("output") or []:
            if isinstance(item, dict) and item.get("type") == "function_call" and item.get("call_id"):
                self.calls.setdefault(item["call_id"], item)
        self.response, self.relaying = None, False
        calls, self.calls = self.calls, {}
        # a new session first: it stops the task under way, not one asked for in the same breath
        for call in sorted(calls.values(), key=lambda c: c.get("name") != "new_session"):
            if call.get("status", status) == "completed":  # not one of a response the user cut short
                self.tool(call)
        self.pump()  # before the answer is closed: what comes next is the same stretch of sound
        self.pieces.put_nowait((self.generation, None, None))

    def on_error(self, event):
        log(f"xAI → error: {json.dumps(event.get('error') or event, ensure_ascii=False)[:400]}", self)

    def on_session(self, event):
        detection = (event.get("session") or {}).get("turn_detection") or {}
        log(f"xAI → {event['type']}: model {(event.get('session') or {}).get('model')}, turn detection "
            f"{json.dumps(detection)}", self)

    HANDLERS = {
        "session.updated": on_session,
        "conversation.item.added": on_item,
        "conversation.item.created": on_item,
        "input_audio_buffer.speech_started": on_speech_started,
        "input_audio_buffer.speech_stopped": on_speech_stopped,
        "conversation.item.input_audio_transcription.completed": on_transcript,
        "response.created": on_response_created,
        "response.output_audio.delta": on_audio,
        "response.audio.delta": on_audio,
        "response.output_audio_transcript.delta": on_said_delta,
        "response.audio_transcript.delta": on_said_delta,
        "response.output_audio_transcript.done": on_said,
        "response.audio_transcript.done": on_said,
        "response.output_item.done": on_item_done,
        "response.done": on_response_done,
        "error": on_error,
    }

    # ------------------------------------------------------------ report

    def summary(self):
        if self.failed:
            log(f"=== conversation {self.number} over: no session with xAI ({self.failed}); say \"Hey Keryx\" to try "
                "again", self)
            return
        heard = list(self.utterances.values())
        over = [u for u in heard if u["over"]]
        echo = [u for u in over if not u["text"] or (u.get("echo") or 0) >= 0.6]
        seconds = sum(len(pcm) for pcm in self.sent) / 2 / STT_RATE
        log(f"=== conversation {self.number} over: {self.asked} requests to Hermes; xAI heard speech {len(heard)} "
            f"times, {len(over)} of them over Keryx, {len(echo)} of those look like its own echo (no words, or "
            f"mostly Keryx's own); {seconds:.1f} s of audio to xAI; say \"Hey Keryx\" to start another", self)
        for u in over:
            share = "no words" if not u["text"] else "no words to judge by" if u.get("echo") is None \
                else f"{u['echo']:.0%} Keryx's own words"
            log(f"    over Keryx at {u['level']:.0f} dBFS: {u['text']!r} ({share})", self)
