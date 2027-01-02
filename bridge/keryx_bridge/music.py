"""Music on the board: what plays into a PipeWire sink on this machine comes out of the speaker.

The bridge runs `pw-record` as a sink of its own (KERYX_MUSIC_SINK, "keryx"): any program here plays into it as into
a sound card (`pw-play --target keryx song.mp3`, a player set to the device "Keryx"). PipeWire brings whatever it
gets to 48 kHz mono, and sends nothing while nothing plays, so the sink costs nothing when idle and exists only
while the bridge runs.

The music has a channel of its own to the board, open only while something plays: at the first sound the bridge
sends `music_start` over the WebSocket, the board then connects a second time, `GET <path>/music` with its token, and
gets the audio as the answer's body, in real time (the second or so it took to connect first, so that the start of a
track is not lost). After KERYX_MUSIC_IDLE of silence the bridge sends `music_stop` and the board goes back to
sleep. The answers' channel is untouched: the board mixes the two and turns the music down while a conversation is
on or Keryx speaks. The board, not the bridge, absorbs the difference between the two clocks.

Five settings shape that mix (SETTINGS below): how many times quieter the music gets during a conversation, how fast
it goes down and comes back, its level against the answers', and how long it takes to fade in when it starts and out
when it ends (the board fades the last of what it has queued, so a player that stops is not a cut). They start from
KERYX_MUSIC_DUCK, _ATTACK, _RELEASE, _GAIN and _FADE, can be changed while music plays (`<path>/music-settings`,
`music.sh`), which the board follows at once (`music_set`), and what was changed is kept in the bridge's state
directory, where it wins over the environment.

That is the channel, and it knows nothing of who plays. What plays, what there is to play and the orders to it go
through music providers (the package `providers`, whose own words say what a provider is): a streaming service's
receiver on this machine, a player on the session bus, later a player with a local library. This module is the
one place that knows them. Which are on is `providers` in the [music] table of the settings file (keryx.toml,
settings.py), their names in order of preference (an empty list for none); without that key every provider that can
work on this machine is on. The file is followed: providers named there later are on from then, without a restart.

All of it is offered as one set of music tools, the same for the voice model and for the clients of the bridge's own
MCP server (capabilities.py: search_music, music_library, play_music, music_control, now_playing, get_queue,
mute_music), each only where it can come to something: the ones that find and play by what the providers that are
on can do, the ones that need the channel (the mute, the mix) where there is one. A machine without PipeWire has no
channel and plays nothing, and its providers still find music. People have the same through `<path>/music-search`,
`<path>/music-library`, `<path>/music-control` and `<path>/music-queue`, which `keryx-bridge music` and `music.sh`
call.

What plays is told to whoever asks (now_playing: the voice model's tool and prompt, the agent's device status,
`<path>/status`), as far as this machine knows it: the program whose stream is linked to the sink and the tags it
gave PipeWire, and, when that stream is a provider's own, what the provider says of it: the title, artist, album and
position, and with some what comes next. While nothing sounds, a provider that knows of a track it holds paused for
this speaker is asked too.

The providers take the orders (Music.control: the music tools, `<path>/music-control`, `music.sh pause`).
Pause, resume, the next and the previous track, shuffle, repeat and seek go to whichever plays now: the provider
whose stream sounds; and when nothing sounds, to the one that can be resumed (source() says which). What plays from
a program that no provider knows cannot be worked from here. Playing or queueing something by its id goes to the
provider whose name the id starts with (`<name>:…`), and one provider plays at a time: when one starts, what another
was playing is paused. An order a provider cannot carry out is answered in words.

What there is to play is asked of every provider that can tell, at once (Music.search, Music.library: the music
tools, `<path>/music-search`, `<path>/music-library`): each has a time of its own to answer in, so a slow or failing
one costs its own results only, and is named in the answer; what is found is labelled with its provider and grouped
in the providers' order. Each result has an id, which is what playing it takes.

Muting the music is another matter and needs no provider: the board is told a level at which nothing is heard
(`music_set`), so whatever plays goes on unheard and its own volume stays as it was. It lasts until it is unmuted,
new music is asked for, or the bridge restarts.
"""

import asyncio
import collections
import json
import math
import os
import shutil
import socket
import time

import aiohttp
import numpy as np
from aiohttp import web

from .providers import (KINDS, KNOWN, LIBRARY, LIBRARY_PARTS, NEEDS, ORDERS, PAUSED, PERIODS, PLAY, PRIVATE, QUEUE,
                        SEARCH, TOP, clock, output)
from .settings import settings as joined
from .voice import duration, env, log, state_file

RATE = 48000
READ = 3840  # bytes a read from pw-record: 40 ms
SILENT = 4  # a peak up to this is silence: dither, not music
BACKLOG_S = 1.0  # kept for a board that is still connecting: the start of the track
QUEUE_S = 2.0  # kept for a board whose connection has stalled; older audio is dropped
RETRY_S = 5  # before starting pw-record again, or asking the board again after its channel broke
OFF = ("0", "off", "no", "false")
INFO_EVERY_S = 5  # while music plays, how old what the prompts say of it may be
INFO_FRESH_S = 2  # asked again within this, now_playing gives the same answer
QUIET_S = 3  # silent for longer, nothing "is playing", though the board's channel stays open for KERYX_MUSIC_IDLE
PAUSED_EVERY_S = 10  # and what they say of music that is paused
NAMELESS = ("", "-", "playback", "audiostream", "audio stream", "audio-src", "output")  # media.name that says nothing
MUTED_DB = -120.0  # the level the board gets while the music is muted: not heard
# what Music.control takes: for the music tools, <path>/music-control and `keryx-bridge music`
ACTIONS = ("pause", "resume", "stop", "next", "previous", "shuffle_on", "shuffle_off", "play", "queue", "mute",
           "unmute", "repeat_off", "repeat_all", "repeat_one", "seek")
STOPPED = ("paused", "already paused", "stopped")  # a provider's words for "nothing of it sounds any more"
WITH_URI = ("play", "queue")  # these come with the id of what to play; "seek" with a value, the position in seconds
QUEUE_MAX = 30  # how many upcoming tracks the queue is told to: beyond it only that there are more
NEXT_TOLD = 3  # and how many of them now_playing and the prompt's line name
# name: (the environment's name, default, least, most, unit)
SETTINGS = {
    "duck": ("KERYX_MUSIC_DUCK", 4.0, 1.0, 100.0, "times quieter during a conversation"),
    "attack": ("KERYX_MUSIC_ATTACK", 30.0, 0.0, 5000.0, "ms to go down"),
    "release": ("KERYX_MUSIC_RELEASE", 400.0, 0.0, 10000.0, "ms to come back"),
    "gain": ("KERYX_MUSIC_GAIN", -6.0, -60.0, 0.0, "dB against the answers"),
    "fade": ("KERYX_MUSIC_FADE", 200.0, 0.0, 2000.0, "ms to fade in at the start and out at the end"),
}


def settings_file():
    """Where the music settings changed while the bridge ran are kept."""
    return state_file().with_name("music.json")


def checked(values):
    """({name: number} of the settings in `values`, None) or (None, what is wrong with them)."""
    if not isinstance(values, dict) or not values or set(values) - set(SETTINGS):
        return None, f"send any of {', '.join(SETTINGS)} as numbers"
    good = {}
    for name, value in values.items():
        _, _, least, most, unit = SETTINGS[name]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not least <= value <= most:
            return None, f"{name} is {least:g}..{most:g} ({unit})"
        good[name] = float(value)
    return good, None


def settings():
    """(the pw-record command or None, the sink's name, why it is off or None)."""
    sink = env("KERYX_MUSIC_SINK", "keryx")
    if env("KERYX_MUSIC", "auto").lower() in OFF:
        return None, sink, "KERYX_MUSIC is off"
    program = shutil.which("pw-record")
    if program is None:
        return None, sink, "no pw-record here (PipeWire)"
    properties = f'{{ media.class = Audio/Sink node.name = "{sink}" node.description = "Keryx" }}'
    # --target 0: linked to nothing by itself, it is a sink that others play into
    return [program, "--raw", "--rate", str(RATE), "--channels", "1", "--format", "s16", "--target", "0",
            "-P", properties, "-"], sink, None


def linked(dump, sink):
    """The streams of a `pw-dump` that play into the sink, the running ones first: what each says of itself."""
    try:
        objects = [o for o in json.loads(dump) if isinstance(o, dict)]
    except (TypeError, ValueError):
        return []
    props = {o.get("id"): (o.get("info") or {}).get("props") or {} for o in objects}
    kind = {o.get("id"): str(o.get("type", "")).rsplit(":", 1)[-1] for o in objects}
    state = {o.get("id"): (o.get("info") or {}).get("state") for o in objects}
    sinks = {i for i, p in props.items() if kind[i] == "Node" and p.get("node.name") == sink}
    sources = []
    for o in objects:
        info = o.get("info") or {}
        if kind[o.get("id")] == "Link" and info.get("input-node-id") in sinks:
            if info.get("output-node-id") not in sources:
                sources.append(info.get("output-node-id"))
    streams = []
    for node in sorted(sources, key=lambda n: state.get(n) != "running"):
        p = props.get(node) or {}
        client = props.get(p.get("client.id")) or {}
        name = str(p.get("media.title") or "")
        file = str(p.get("media.filename") or "")
        if not file and str(p.get("media.name") or "").startswith("/"):
            file = str(p.get("media.name"))
        file = "" if file == "-" else file  # standard input
        app = p.get("application.name") or client.get("application.name") or p.get("node.name")
        called = str(p.get("media.name") or "")  # a player's own name for its stream: often the title, or nothing
        stream = {"app": app, "pid": client.get("application.process.id") or client.get("pipewire.sec.pid"),
                  "binary": client.get("application.process.binary"),
                  "title": name, "artist": p.get("media.artist"), "album": p.get("media.album"),
                  # the name only: where the user keeps files is nobody's business
                  "file": os.path.basename(file) if file and not name else None,
                  "stream": called if not name and not file and called.lower() not in NAMELESS
                  and called != app and not called.startswith("/") else None}
        streams.append({k: v for k, v in stream.items() if v not in (None, "")})
    return streams


def ahead(tracks):
    """For now_playing, of the tracks that come next (a provider's queue, asked for QUEUE_MAX + 1): the first
    NEXT_TOLD by title and artist, and how many there are in all, "queued_more" when there are more than QUEUE_MAX."""
    if tracks is None:
        return {}
    told_of = [{k: t[k] for k in ("title", "artist") if t.get(k)} for t in tracks[:NEXT_TOLD]]
    return {"next": told_of, "queued": min(len(tracks), QUEUE_MAX)} | \
        ({"queued_more": True} if len(tracks) > QUEUE_MAX else {})


def told(info):
    """What now_playing told, as one line for a prompt."""
    muted = "; the music is muted on the speaker: whatever plays is not heard until it is unmuted" \
        if info.get("muted") else ""
    if not info.get("playing") and not info.get("paused"):
        return "nothing is playing" + muted
    what = f'"{info["title"]}"' if info.get("title") else f'the file {info["file"]}' if info.get("file") \
        else f'"{info["stream"]}"' if info.get("stream") else ""
    what += f' by {info["artist"]}' if what and info.get("artist") else ""
    what += f' (album "{info["album"]}")' if what and info.get("album") else ""
    if info.get("position_s") is not None:
        what += f', at {clock(info["position_s"])}' + (f' of {clock(info["duration_s"])}'
                                                       if info.get("duration_s") else "")
    what += f', in the {info["context"]}' if what and info.get("context") else ""
    source = info.get("player") or info.get("app")
    then = ""
    if info.get("queued"):  # what comes after it, where the player tells: the next few, and how many more
        named_next = [f'"{t["title"]}"' for t in info.get("next") or [] if t.get("title")]
        rest = info["queued"] - len(named_next)
        more = f"{'at least ' if info.get('queued_more') else ''}{rest} more in the queue" if rest > 0 else ""
        then = "; next: " + ", ".join(named_next) + (f"; {more}" if more else "") if named_next \
            else f"; {more}"
    elif "queued" in info:
        then = "; nothing is queued after it"
    if info.get("paused"):
        return (f"paused{f' in {source}' if source else ''}{f': {what}' if what else ''}; "
                "nothing sounds until it is resumed") + then + muted
    return (f"playing, {what}" if what else "something is playing, its title is not known") \
        + (f", from {source}" if source else "") + then + muted


def chosen(listed, have=(), say=None):
    """The providers that are on, in order of preference: the ones `listed` names, which is `providers` of the
    settings file's [music] table, or with None (the key is not there) every provider there is that can work on this
    machine. `have`: the providers that were on before, which stay the objects they are. `say`: who is told what is
    to be known of the list, the log without it."""
    setting, have = "[music] providers of the settings file", {provider.name: provider for provider in have}
    say = say or (lambda remark: log(f"music: {remark}"))
    if isinstance(listed, str):
        listed = listed.split(",")  # one name, or several as the setting before this one had them
    if listed is not None and not isinstance(listed, list):
        say(f"{setting} is a list of names, not {listed!r}: taken as not said")
        listed = None
    if listed is None:
        return [have.get(name) or cls() for name, cls in KNOWN.items() if cls.here() is None]
    providers = []
    for name in dict.fromkeys(str(name).strip().lower() for name in listed):
        if name in KNOWN:
            if (why := KNOWN[name].here()) and name not in have:
                say(f"the provider {name} is on as {setting} says, though {why}")
            providers.append(have.get(name) or KNOWN[name]())
        elif name and name not in OFF + ("none",):
            say(f"{setting} names {name!r}, which is no provider here ({', '.join(KNOWN)}): left out")
    return providers


class Music:
    def __init__(self, link, authorized):
        self.link, self.authorized = link, authorized
        self.command, self.sink, self.off = settings()
        self.values = self.load()  # SETTINGS, as they are now
        self.idle = duration(env("KERYX_MUSIC_IDLE", "10s"))
        self.sounding = False  # something plays: from the first sound until `idle` of silence
        self.since = self.last_sound = 0.0
        self.carry = b""  # half a sample from the last read
        self.chunks, self.queued = collections.deque(), 0  # audio for the board, and its bytes
        self.more = asyncio.Event()
        self.stream = None  # the board's GET that is being answered
        self.stream_transport = None  # and its connection, to drop it when a board connects anew: on_board()
        self.dropped = 0
        self.tasks = set()
        self.info, self.info_at = {"playing": False}, 0.0  # what now_playing last told, and when
        self.looking = None  # the look under way, shared by those who ask meanwhile
        self.last = None  # (the provider whose stream sounded here last, what it said of it); None for anything else
        self.holder = None  # the provider whose music plays or is paused, when it tells of it: it may have a queue
        self.http = None  # the session the providers search with, made when first needed: close()
        self.muted = False  # the music is muted on the board (MUTED_DB): until unmuted, or the bridge restarts
        # after "stop": [the provider's name, the track it still holds paused], which is no longer told of; the
        # track is filled in when it is first seen there. Until music plays again, or another order is given
        self.done = None
        self.on, self.said = [], None  # the providers that are on, and what the settings file said when they were made
        self.follow()

    @property
    def providers(self):
        """Who can find music, and tell and work what plays, in order of preference: as the settings file says now."""
        return self.follow()

    def follow(self):
        """The providers that are on, made anew when the settings file names others than it did (it is read again
        whenever it changes, and looking costs one stat()). A provider that stays on stays the object it is."""
        joined.load()
        said = [joined.music.get("providers")]  # in a list, so that "not said" is not "never looked"
        if said != self.said:
            changed, self.said = self.said is not None, said
            self.on = chosen(said[0], self.on)
            if self.last is not None and self.last[0] not in self.on:
                self.last = None
            if self.holder not in self.on:
                self.holder = None
            if changed:
                log(f"music: the settings file names other providers: now {self.named()}")
        return self.on

    def named(self):
        """The providers that are on, for a log line: their names, and what each is good for here."""
        return ", ".join(f"{p.name} ({'finds music; ' if SEARCH in p.can else ''}"
                         f"{'cannot play here: ' + why if (why := p.here()) else 'plays'})" for p in self.on) or "none"

    def load(self):
        """The settings: the environment's, or else the defaults, under what was changed and saved."""
        values = {}
        for name, (variable, default, least, most, _) in SETTINGS.items():
            try:
                values[name] = min(most, max(least, float(env(variable, str(default)))))
            except ValueError:
                log(f"music: {variable} is not a number, taking {default:g}")
                values[name] = default
        try:
            saved, _ = checked(json.loads(settings_file().read_text()))
        except (OSError, ValueError):
            saved = None
        return values | (saved or {})

    def board_settings(self):
        """The settings as the board takes them: music_start and music_set."""
        v = self.values
        return {"gain_db": MUTED_DB if self.muted else v["gain"], "duck_db": round(20 * math.log10(v["duck"]), 1),
                "attack_ms": v["attack"], "release_ms": v["release"], "fade_ms": v["fade"]}

    def described(self):
        v = self.values
        return (f"{v['duck']:g} times quieter during a conversation (down in {v['attack']:g} ms, back in "
                f"{v['release']:g} ms), at {v['gain']:g} dB, fading in and out over {v['fade']:g} ms")

    async def change(self, values):
        """Takes new settings (checked): the board follows at once, and they are kept for the next start."""
        changed = {name: value for name, value in values.items() if self.values[name] != value}
        self.values |= values
        if not changed:
            return
        log(f"music: {', '.join(f'{name} {value:g}' for name, value in changed.items())}; now {self.described()}")
        try:
            # only what was ever changed here: the rest goes on following the environment
            path = settings_file()
            try:
                kept, _ = checked(json.loads(path.read_text()))
            except (OSError, ValueError):
                kept = None
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps((kept or {}) | changed))
        except OSError as e:
            log(f"music: the settings were not saved ({e!r}): they last until the bridge restarts")
        await self.tell_board()

    async def tell_board(self):
        """The settings, and the mute, to the board: at once, also on music that is playing."""
        if self.link.ws is not None and not self.link.ws.closed and self.link.music:
            # also when nothing plays: the board keeps them, and music_start repeats them anyway
            if await self.link.send({"type": "music_set", **self.board_settings()}):
                log(f"board ← music_set {json.dumps(self.board_settings())}")

    async def mute(self, on):
        """Mutes the music on the board, or brings it back at the level it had (the gain setting, also one changed
        meanwhile). Whatever plays goes on, and its own volume is not touched."""
        if self.muted != on:
            self.muted = on
            log(f"music: {'muted on the board; what plays goes on unheard' if on else 'unmuted'}")
            await self.tell_board()
        return {"muted": on}

    async def http_settings(self, request):
        """GET <path>/music-settings: the five settings. POST with any of them as JSON changes those."""
        if not self.authorized(request):
            return web.json_response({"error": "bad token"}, status=401)
        if request.method == "POST":
            try:
                body = await request.json()
            except ValueError:
                body = None
            values, wrong = checked(body)
            if values is None:
                return web.json_response({"error": wrong}, status=400)
            await self.change(values)
        return web.json_response(self.values | {"muted": self.muted})

    async def http_control(self, request):
        """POST <path>/music-control with {"action": …} (one of ACTIONS), for "play" and "queue" with "id", the
        id of what to play ("uri" is taken too, as it was called before), and for "seek" with "value", the position
        in seconds: what came of it, as control() tells."""
        if not self.authorized(request):
            return web.json_response({"error": "bad token"}, status=401)
        try:
            body = await request.json()
        except ValueError:
            body = None
        action = body.get("action") if isinstance(body, dict) else None
        if action not in ACTIONS:
            return web.json_response({"error": f"send an action: {', '.join(ACTIONS)}; play and queue with an id, "
                                      "seek with a value (the position in seconds)"}, status=400)
        answer = await self.control(action, body.get("id") or body.get("uri"), body.get("value"))
        return web.json_response(answer, status=409 if "error" in answer else 200)

    async def http_search(self, request):
        """GET <path>/music-search?q=WORDS with the token, optionally with kinds=track,album (of providers.KINDS;
        tracks without it) and limit=N of each kind (3): what every provider that can search found, as search()
        tells."""
        if not self.authorized(request):
            return web.json_response({"error": "bad token"}, status=401)
        asked = request.query
        try:
            limit = int(asked.get("limit", "3"))
        except ValueError:
            limit = None
        if not asked.get("q", "").strip() or limit is None:
            return web.json_response({"error": "send q, the words to search for, and optionally kinds "
                                      f"({', '.join(KINDS)}, with commas) and limit, a number"}, status=400)
        answer = await self.search(asked["q"], asked.get("kinds") or ("track",), limit)
        return web.json_response(answer, status=409 if "error" in answer else 200)

    async def http_library(self, request):
        """GET <path>/music-library?what=playlists|saved|items with the token, for "items" with id=<the playlist's
        id>, optionally with limit=N and offset=N: the user's own music, as library() tells."""
        if not self.authorized(request):
            return web.json_response({"error": "bad token"}, status=401)
        asked = request.query
        try:
            limit = int(asked["limit"]) if "limit" in asked else None
            offset = int(asked.get("offset", "0"))
        except ValueError:
            return web.json_response({"error": "limit and offset are numbers"}, status=400)
        if asked.get("what") not in LIBRARY_PARTS:
            return web.json_response({"error": f"send what: {', '.join(LIBRARY_PARTS)}; items with id, the id of a "
                                      "playlist"}, status=400)
        answer = await self.library(asked["what"], asked.get("id"), limit, offset, asked.get("period"))
        return web.json_response(answer, status=409 if "error" in answer else 200)

    def spawn(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def run(self):
        log(f"music: the providers that are on: {self.named()} ("
            + ("as [music] providers of the settings file says)" if self.said[0] is not None else
               "every one that can work here: the settings file has no [music] providers)"))
        if self.command is None:
            log(f"music: nothing plays from this machine ({self.off}): there is no channel to the board")
            try:
                return await asyncio.Event().wait()  # until the bridge ends: the providers find music all the same
            finally:
                await self.close()
        log(f"music: what plays into the PipeWire sink {self.sink!r} here goes to the board, {self.described()}; the "
            f"channel closes after {self.idle:g} s of silence")
        watch = asyncio.create_task(self.watch())
        try:
            while True:
                proc = await asyncio.create_subprocess_exec(*self.command, stdout=asyncio.subprocess.PIPE,
                                                            stderr=asyncio.subprocess.PIPE)
                try:
                    while data := await proc.stdout.read(READ):
                        self.on_audio(data)
                finally:
                    if proc.returncode is None:
                        proc.terminate()
                    await proc.wait()
                said = (await proc.stderr.read()).decode(errors="replace").strip().splitlines()
                log(f"music: pw-record ended ({said[-1] if said else proc.returncode}); again in {RETRY_S} s")
                await asyncio.sleep(RETRY_S)
        finally:
            watch.cancel()
            await self.close()

    async def close(self):
        """Ends the session the providers searched with, if there was one."""
        if self.http is not None and not self.http.closed:
            await self.http.close()
        self.http = None

    def on_audio(self, data):
        data = self.carry + data
        whole = len(data) & ~1  # whole samples only, so that dropping a chunk never shifts the stream by a byte
        data, self.carry = data[:whole], data[whole:]
        if not data:
            return
        samples = np.frombuffer(data, "<i2")
        now = time.monotonic()
        if max(int(samples.max()), -int(samples.min())) > SILENT:
            self.last_sound = now
            if not self.sounding:
                self.sounding, self.since = True, now
                log(f"music: something plays into the sink {self.sink!r}")
                self.spawn(self.start())
                self.spawn(self.now_playing())
        if not self.sounding:
            return
        self.chunks.append(data)
        self.queued += len(data)
        limit = int((QUEUE_S if self.stream is not None else BACKLOG_S) * RATE) * 2
        while self.queued > limit:
            old = self.chunks.popleft()
            self.queued -= len(old)
            if self.stream is not None:
                self.dropped += len(old)
        self.more.set()

    async def now_playing(self):
        """What plays now, as far as this machine can tell; only what is known:
        {"playing": true, "for_s": 95, "app": "pw-play", "file": "song.mp3", "artist": "…"}; when the stream is a
        provider's own also "provider", its name, and what it says: "title", "album", "position_s", "duration_s",
        and "player" or "uri" and "context"; {"playing": false} when nothing does, with "paused": true and the
        track when a provider holds one paused for this speaker. Of a provider that has a queue also what comes
        next: "next", the first NEXT_TOLD tracks by title and artist, and "queued", how many there are (up to
        QUEUE_MAX; "queued_more" beyond)."""
        heard = self.audible()
        if not heard and not self.pausing():
            self.info, self.info_at = {"playing": False}, time.monotonic()
        elif bool(self.info.get("playing")) != heard or time.monotonic() - self.info_at > INFO_FRESH_S:
            if self.looking is None:
                self.looking = asyncio.ensure_future(self.look())
                self.looking.add_done_callback(lambda _: setattr(self, "looking", None))
            await asyncio.shield(self.looking)
        return self.info | ({"for_s": round(time.monotonic() - self.since)} if self.info.get("playing") else {}) \
            | ({"muted": True} if self.muted else {})

    # ------------------------------------------------------------ orders to what plays

    async def control(self, action, uri=None, value=None):
        """Carries out one of ACTIONS and tells what came of it, in a few words a model can pass on: {"status":
        "paused", "title": …}, {"status": "nothing is playing"}, {"error": …}. `uri`: with "play" and "queue", the
        id of what to play, which says by its first word whose it is; `value`: with "seek", the position in
        seconds. Never raises."""
        try:
            if action in ("mute", "unmute"):
                return await self.mute(action == "mute")
            if action != "stop":
                self.done = None  # an order to the music: the user is not done with it after all
            if action in WITH_URI:
                provider, wanted, wrong = self.addressed(uri)
                if provider is None:
                    return {"error": wrong}
                other, whose = await self.sounding_other(provider) if action == "play" else (None, None)
                answer = await provider.play(wanted, "queue" if action == "queue" else "now")
                if action == "play" and "error" not in answer:
                    if other is not None:
                        answer |= await self.give_way(other, whose)  # one provider plays at a time
                    if self.muted:
                        answer |= await self.mute(False)  # asked for music: it is to be heard
            elif action in ORDERS or action in NEEDS:
                provider, whose = await self.source()
                if provider is not None and action == "stop":
                    answer = await self.stop(provider, whose)
                elif provider is not None:
                    answer = await provider.control(action, value, whose)
                elif action == "stop" and not whose and self.muted:
                    answer = {"status": "nothing is playing"} | await self.mute(False)  # done with it all the same
                else:
                    answer = {"error": f"what plays comes from {whose}, which cannot be worked from here"} if whose \
                        else {"status": "nothing is playing, and nothing is paused"}
            else:
                return {"error": f"action is one of {', '.join(ACTIONS)}"}
            given = uri if action in WITH_URI else value
            log(f"music: {action}{f' {given}' if given not in (None, '') else ''}: "
                f"{json.dumps(answer, ensure_ascii=False)[:160]}")
            self.info_at = 0.0  # what plays has changed: the next question looks again
            self.spawn(self.now_playing())
            return answer | ({"muted": True, "note": "The music is muted on the speaker: nothing of it is heard "
                              "until it is unmuted."} if self.muted else {})
        except Exception as e:  # noqa: BLE001 - whoever asked hears that it did not work
            log(f"music: {action} failed ({type(e).__name__}: {e})")
            return {"error": str(e)[:200] or e.__class__.__name__}

    async def stop(self, provider, whose):
        """The user is done with the music, which is more than a pause: what plays is stopped, by a provider that
        can only pause (Spotify) as a pause; the track it then holds paused is no longer told of, to the voice
        model, the agent or anyone (`done`: until music plays again or another order is given; "resume" still
        brings it back); and the music's mute is lifted, since it would silence whatever plays next."""
        answer = await provider.control("stop", None, whose)
        if "error" in answer and provider.name == "mpris":
            answer = await provider.control("pause", None, whose)  # a player without Stop
        if answer.get("status") in STOPPED:
            answer = answer | {"status": "stopped"}
            self.done = [provider.name, None]
        if "error" not in answer and answer.get("status") != "playing" and self.muted:
            answer |= await self.mute(False)
        return answer

    def over(self, provider, track):
        """Whether `track`, which `provider` holds paused, is the one the user was done with: not to be told of."""
        if self.done is None or self.done[0] != provider.name:
            return False
        key = track.get("uri") or (track.get("title"), track.get("artist"))
        if self.done[1] is None:
            self.done[1] = key
        if self.done[1] != key:
            self.done = None  # another track is paused there now: somebody chose it since
        return self.done is not None

    def actions(self):
        """Of ACTIONS, the ones that can come to something with the providers that are on: for whoever offers
        them. Muting needs no provider."""
        can = set().union(*(provider.can for provider in self.providers))
        return tuple(action for action in ACTIONS if action in ("mute", "unmute")
                     or self.providers and (action in ORDERS or NEEDS.get(action) in can)
                     or action in WITH_URI and PLAY in can)

    def can(self, ability):
        """Whether any provider that is on has the ability (providers.ABILITIES: "search", "library", "queue", …)."""
        return any(ability in provider.can for provider in self.providers)

    def addressed(self, text, ability=PLAY):
        """Whose id `text` is, to play it (PLAY) or to read what is in it (LIBRARY): (the provider, the id as that
        provider takes it, None); or (None, None, why it cannot be done here, in words)."""
        for provider in self.providers:
            if (wanted := provider.id_of(text)) is not None:
                if ability in provider.can:
                    return provider, wanted, None
                return None, None, provider.here() or f"{provider.label} cannot do that on this speaker"
        for name, cls in KNOWN.items():  # a provider there is, but not on: the answer says why
            if all(provider.name != name for provider in self.providers) and cls.id_of(text) is not None:
                return None, None, cls.here() or f"{cls.label} is not among the music providers that are on here"
        if ability == LIBRARY:
            return None, None, "id must be the id of a playlist, as search or the playlists gave it"
        ids = [p.ids for p in self.providers if ability in p.can and p.ids] \
            or [cls.ids for cls in KNOWN.values() if ability in cls.can and cls.ids]
        return None, None, "id must be " + "; or ".join(ids) if ids else "nothing here plays music by its id"

    async def sounding_other(self, provider):
        """Before `provider` is told to play: (the other provider whose music sounds now, what it said of it), the
        one a "pause" would go to; (None, None) when nothing sounds, or it is `provider`'s own or nobody's."""
        if not self.audible():
            return None, None
        try:
            other, whose = await self.source()
        except Exception as e:  # noqa: BLE001 - not knowing who plays is no reason not to play
            log(f"music: who plays now could not be told ({type(e).__name__}: {e})")
            return None, None
        return (other, whose) if other is not None and other is not provider else (None, None)

    async def give_way(self, other, whose):
        """One provider plays at a time: another has just started, so what `other` was playing is paused. What came
        of it, for the answer to the order that started the music."""
        name = (whose or {}).get("player") or other.label
        try:
            answer = await other.control("pause", None, whose)
        except Exception as e:  # noqa: BLE001 - the music that was asked for plays all the same
            answer = {"error": repr(e)}
        log(f"music: {name} was playing and is paused for it: {json.dumps(answer, ensure_ascii=False)[:120]}")
        # a player may take the order and play on: then both sound, and the answer is not to say otherwise
        return {"still_playing": name} if "error" in answer or answer.get("status") == "playing" \
            else {"paused_other": name}

    async def source(self):
        """Who takes the orders now: (the provider, what it said of its music, to give back with the order);
        (None, the program that plays and cannot be worked); or (None, None) when nothing plays and nothing is
        paused."""
        if self.audible():
            stream = (linked(await output("pw-dump"), self.sink) or [{}])[0]
            provider, whose = await self.owner(stream)
            return (provider, whose) if provider is not None \
                else (None, stream.get("app") or "a program without controls")
        # nothing sounds: what is paused can be resumed. First by the provider that sounded here last, if what it
        # played is what is paused (another would otherwise take a "resume" meant for it, and a streaming service
        # pull the account's playback over from wherever it is). Then by the first provider, in their order, that
        # has music of its own to resume; each says for itself what that takes (providers: resumable()). Only then
        # by one that guesses: a player that happens to be paused on this machine's desktop is not what the
        # speaker was playing.
        if self.last is not None:
            provider, whose = self.last
            if (again := await provider.resumable(whose)) is not None:
                return provider, again
        return await self.first(lambda provider: provider.resumable())

    async def owner(self, stream):
        """Whose stream it is, of those PipeWire shows: (the provider, what it said of it), or (None, None) for a
        stream nobody knows."""
        return await self.first(lambda provider: provider.owns(stream))

    async def first(self, ask):
        """(the provider, its answer) of the first provider, in their order, that answers `ask` and is sure of it,
        or else of the first that guesses ("guess" in its answer); (None, None) when none answers."""
        guessed = None, None
        for provider in self.providers:
            whose = await ask(provider)
            if whose is not None and not whose.get("guess"):
                return provider, whose
            if whose is not None and guessed[0] is None:
                guessed = provider, whose
        return guessed

    def pausing(self):
        """Some provider knows, while nothing sounds, of a track it holds paused for this speaker."""
        return any(PAUSED in provider.can for provider in self.providers)

    async def coming(self, provider):
        """What the provider plays after the current track, up to QUEUE_MAX + 1 tracks; None when it does not tell
        or has no queue."""
        return await provider.queue(QUEUE_MAX + 1) if QUEUE in provider.can else None

    async def queue(self):
        """The whole queue for whoever asks (the model's get_queue, GET <path>/music-queue): what plays or is
        paused, then {"queue": [{"n", "title", "artist", "uri", "from"}], "count"} in the order it will play, up to
        QUEUE_MAX tracks, "more" when there are more. Only a provider that has a queue tells one; never raises."""
        try:
            now = await self.now_playing()
            current = {k: now[k] for k in ("playing", "paused", "title", "artist") if k in now}
            holder = self.holder
            if holder is None or QUEUE not in holder.can:
                # who could have told one: of the providers that are on, or else of those there are
                able = [provider.label for provider in self.providers if QUEUE in provider.can] \
                    or [cls.label for cls in KNOWN.values() if QUEUE in cls.can]
                names = " and ".join(able)
                if now.get("playing"):
                    note = "What plays now has no queue that can be read" + (
                        f": only {names} on this speaker {'has' if len(able) == 1 else 'have'} one." if able else ".")
                else:
                    note = f"Nothing is playing or paused{f' in {names}' if able else ''} on this speaker, so " \
                        "there is no queue."
                return current | {"queue": [], "note": note}
            tracks = await self.coming(holder)
            if tracks is None:
                return current | {"error": f"{holder.player} did not tell its queue"}
            answer = current | {"queue": [{"n": n} | t for n, t in enumerate(tracks[:QUEUE_MAX], 1)],
                                "count": min(len(tracks), QUEUE_MAX)}
            return answer | ({"more": f"There are more than {QUEUE_MAX} tracks; these are the first."}
                             if len(tracks) > QUEUE_MAX else {})
        except Exception as e:  # noqa: BLE001 - whoever asked hears that it did not work
            log(f"music: the queue could not be told ({type(e).__name__}: {e})")
            return {"error": str(e)[:200] or e.__class__.__name__}

    # ------------------------------------------------------------ what there is to play

    async def search(self, query, kinds=("track",), limit=3):
        """Asks every provider that can search, at once: {"results": [{"provider": "<name>", "id": "<name>:…",
        "kind": "track", "title": …, …}]}, up to `limit` of each of `kinds` (providers.KINDS) from each provider,
        grouped in the providers' order; the id is what control("play", id) takes. "failed": {"<name>": why} names
        the providers that did not answer, and "error" says it when none did. Never raises."""
        query = " ".join(str(query or "").split())
        kinds = tuple(dict.fromkeys(kind.strip().lower() for kind in
                                    (kinds.split(",") if isinstance(kinds, str) else kinds or ()) if kind.strip()))
        if not query:
            return {"error": "nothing to search for: the query is empty"}
        if not kinds or set(kinds) - set(KINDS):
            return {"error": f"kinds are any of {', '.join(KINDS)}"}
        return await self.ask(SEARCH, f"search {query!r}", lambda provider, http:
                              provider.search(http, query, kinds, limit))

    async def library(self, what, id=None, limit=None, offset=0, period=None):
        """The user's own music, of every provider that has a library: `what` is "playlists" or "saved" (the saved
        tracks), or "items" with the `id` of a playlist, which goes to the provider whose id it is; and of what
        they listen to, "recent" (the tracks played last, the latest first) or "top_tracks" and "top_artists" (the
        most played first, over `period`, one of PERIODS: half a year without it). Answers as search() does, with
        "total": {"<name>": how many there are in all} where a provider tells; `limit` and `offset` page through
        them (without `limit`, as many as each provider gives by itself). A provider that has a library and not
        this part of it is named in "failed". Never raises."""
        if what not in LIBRARY_PARTS:
            return {"error": f"what is one of {', '.join(LIBRARY_PARTS)}"}
        if period not in (None, "") and (what not in TOP or period not in PERIODS):
            return {"error": f"period goes with {' and '.join(TOP)}, and is one of {', '.join(PERIODS)}"}
        page = ({} if limit is None else {"limit": limit}) | {"offset": offset or 0}
        if what in TOP:
            return await self.ask(LIBRARY, what, lambda provider, http:
                                  provider.top(http, TOP[what], period or "half_year", **page))
        if what == "items":
            only, wanted, wrong = self.addressed(id, LIBRARY)
            if only is None:
                return {"error": wrong}
            return await self.ask(LIBRARY, f"items of {wanted}", lambda provider, http:
                                  provider.items(http, wanted, **page), only)
        return await self.ask(LIBRARY, what, lambda provider, http: getattr(provider, what)(http, **page))

    async def ask(self, ability, what, call, only=None):
        """Asks the providers that have `ability` (or `only` that one) with `call(provider, http)`, all at once and
        each for no longer than its own `timeout`; the answer of search() and library()."""
        try:
            providers = [only] if only is not None else [p for p in self.providers if ability in p.can]
            if not providers:
                return {"error": "nothing on this speaker has a library to read" if ability == LIBRARY
                        else "nothing on this speaker can search for music"}
            if self.http is None or self.http.closed:
                self.http = aiohttp.ClientSession()
            http = self.http

            async def one(provider):
                task = asyncio.ensure_future(call(provider, http))
                task.add_done_callback(lambda t: t.cancelled() or t.exception())  # also when nobody waits for it
                try:
                    # not wait_for: a provider that is slow to give up must not hold the others' answers back
                    done, _ = await asyncio.wait({task}, timeout=provider.timeout)
                    if not done:
                        return None, f"did not answer in {provider.timeout:g} s"
                    found = task.result()
                    return (found if isinstance(found, list) else list(found)), None
                except Exception as e:  # noqa: BLE001 - its own results are all that a failing provider costs
                    return None, " ".join(str(e).split())[:300] or e.__class__.__name__
                finally:
                    task.cancel()

            answers = await asyncio.gather(*(one(provider) for provider in providers))
            results, total, failed = [], {}, {}
            for provider, (found, wrong) in zip(providers, answers):
                if wrong is not None:
                    failed[provider.name] = wrong
                    continue
                results += [{"provider": provider.name} | item for item in found]
                if isinstance(getattr(found, "total", None), int):
                    total[provider.name] = found.total
            log(f"music: {what}: " + ", ".join(
                f"{p.name} {f'failed ({wrong})' if wrong is not None else f'{len(found)}'}"
                for p, (found, wrong) in zip(providers, answers)))
            answer = {"results": results} | ({"total": total} if total else {}) | ({"failed": failed} if failed else {})
            if len(failed) == len(providers):  # nobody answered: said as one sentence
                answer["error"] = "; ".join(wrong if len(failed) == 1 else f"{name}: {wrong}"
                                            for name, wrong in failed.items())
            return answer
        except Exception as e:  # noqa: BLE001 - whoever asked hears that it did not work
            log(f"music: {what} failed ({type(e).__name__}: {e})")
            return {"error": str(e)[:200] or e.__class__.__name__}

    async def http_queue(self, request):
        """GET <path>/music-queue with the token: queue()."""
        if not self.authorized(request):
            return web.json_response({"error": "bad token"}, status=401)
        answer = await self.queue()
        return web.json_response(answer, status=409 if "error" in answer else 200)

    async def look(self):
        heard = self.audible()
        try:
            info = await (self.of_stream() if heard else self.of_pause())
        except Exception as e:  # noqa: BLE001 - whatever PipeWire or a player says, the music itself goes on
            log(f"music: what plays could not be told ({type(e).__name__}: {e})")
            info = {"playing": heard}
        if info is not None and self.audible() == heard:
            if (info.get("playing") or info.get("paused") or self.info.get("paused")) and \
                    {k: v for k, v in info.items() if k != "position_s"} != \
                    {k: v for k, v in self.info.items() if k != "position_s"}:
                log(f"music: {told(info)}")
            self.info, self.info_at = info, time.monotonic()

    async def of_pause(self):
        """Nothing sounds: all there can be is a track that a provider holds paused while this speaker is the
        device it plays on."""
        for provider in self.providers:
            if PAUSED not in provider.can:
                continue
            track, tracks = await asyncio.gather(provider.now(), self.coming(provider))
            track = track or {}
            if track.get("status") == "paused" and bool(track.get("active", True)):
                self.holder = provider
                if self.over(provider, track):
                    return {"playing": False}
                return {"playing": False, "paused": True, "app": provider.label, "provider": provider.name} \
                    | {k: v for k, v in track.items() if k not in PRIVATE} | ahead(tracks)
        self.holder = None
        return {"playing": False}

    async def of_stream(self):
        """Music sounds: whose stream it is and what that provider says of it; None to let the last answer stand."""
        done = self.done  # as it is before the asking: a "stop" given meanwhile is not undone by what was heard before
        streams = linked(await output("pw-dump"), self.sink)
        stream = streams[0] if streams else {}
        provider, whose = await self.owner(stream)
        held = tracks = None
        if provider is not None:
            # what it plays and, of a provider that has a queue, what it plays next
            held, tracks = await asyncio.gather(provider.now(whose), self.coming(provider))
        if not stream and held is None and self.info.get("playing"):
            return None  # nothing is linked any more: the player has just stopped, and what it played still stands
        self.holder = provider if held is not None else None
        self.last = (provider, whose) if provider is not None else None  # whom a later "resume" means: source()
        info = {"playing": True} | {k: v for k, v in stream.items() if k not in ("pid", "binary")}
        info |= ({"provider": provider.name} if provider is not None else {}) \
            | {k: v for k, v in (held or {}).items() if k not in PRIVATE} | ahead(tracks)
        if provider is not None and PAUSED in provider.can and (held or {}).get("status") == "paused":
            # paused a moment ago: its last sound has not faded from audible() yet
            if self.over(provider, held):
                return {"playing": False}
            info = {"playing": False, "paused": True} | {k: v for k, v in info.items() if k != "playing"}
        elif (provider is not None or stream) and self.done is done:
            self.done = None  # music plays again
        if info.get("title"):
            info.pop("file", None)
            info.pop("stream", None)
        if len(streams) > 1:
            info["also"] = [s.get("app") for s in streams[1:] if s.get("app")]
        return info

    def line(self):
        """One line for a prompt, from the last look (at most INFO_EVERY_S old while music plays, PAUSED_EVERY_S
        while it is paused)."""
        muted = {"muted": True} if self.muted else {}
        if self.info.get("paused") and time.monotonic() - self.info_at < 3 * PAUSED_EVERY_S:
            return told(self.info | muted)
        return told(({"playing": False} if not self.audible() else self.info if self.info.get("playing")
                     else {"playing": True}) | muted)

    def audible(self):
        """Music is heard now: not the silence after it, in which the channel is still open."""
        return self.sounding and time.monotonic() - self.last_sound < QUIET_S

    async def watch(self):
        while True:
            await asyncio.sleep(1)
            age = time.monotonic() - self.info_at
            if self.audible():
                if age > INFO_EVERY_S:
                    self.spawn(self.now_playing())  # so that a conversation's prompt has it without waiting
            elif self.pausing() and (self.info.get("playing") or self.info.get("paused") and age > PAUSED_EVERY_S):
                # the music has just gone quiet, or is paused in a provider: is a track still held there?
                self.spawn(self.now_playing())
            if self.sounding and time.monotonic() - self.last_sound > self.idle:
                log(f"music: nothing for {self.idle:g} s, over after {self.last_sound - self.since:.0f} s")
                self.sounding = False
                self.chunks.clear()
                self.queued = 0
                self.more.set()  # ends the board's GET
                if self.link.ws is not None and not self.link.ws.closed and self.link.music:
                    await self.link.send({"type": "music_stop"})
                    log("board ← music_stop")

    async def start(self, pause=0):
        """Asks the board to open its music channel, if there is music and a board that plays it."""
        await asyncio.sleep(pause)
        if not self.sounding or self.stream is not None:
            return
        if self.link.ws is None or self.link.ws.closed:
            log("music: no board connected; it starts when one is")
        elif not self.link.music:
            log("music: the board's firmware does not play music (no \"music\" in its hello)")
        elif await self.link.send({"type": "music_start", "rate": RATE, **self.board_settings()}):
            log(f"board ← music_start {RATE} Hz, {json.dumps(self.board_settings())}")

    def on_board(self):
        """A board has connected: music that is playing goes on there. A stream still held is the connection
        before's (the board closes its music channel with its WebSocket), and its handler may be writing into a
        socket that died without a word, for minutes: it is given up here, or start() would wait for it and the
        music stay silent on the board that is back."""
        if self.stream is not None:
            self.stream = None  # its handler sees the stream is no longer its own, and ends
            self.more.set()
            if self.stream_transport is not None:
                self.stream_transport.abort()  # also when it is held up in a write
                self.stream_transport = None
        if self.sounding:
            self.spawn(self.start())

    def on_report(self, message):
        """{"type":"music",…} from the board: how its channel is doing, and once that it has closed."""
        log(f"board → music {'playing' if message.get('playing') else 'not playing'}, "
            f"{message.get('buffered_ms')} ms queued (at least {message.get('low_ms')}), "
            f"{message.get('ppm', 0):+d} ppm, ran dry {message.get('ran_dry')} times, "
            f"skipped {message.get('skipped_ms')} ms, "
            f"{message.get('bytes', 0) / 2 / RATE:.1f} s received"
            + ("" if message.get("open") else f"; closed: {message.get('ended')}"))
        if not message.get("open") and self.sounding and message.get("ended") != "stopped":
            self.spawn(self.start(RETRY_S))  # it broke while the music goes on

    async def http_stream(self, request):
        """GET <path>/music with the token: the music as the body, 48 kHz mono PCM16 LE, for as long as it plays."""
        if not self.authorized(request):
            return web.json_response({"error": "bad token"}, status=401)
        if not self.sounding:
            return web.json_response({"error": "no music is playing"}, status=409)
        response = web.StreamResponse(headers={"Content-Type": f"audio/L16;rate={RATE};channels=1"})
        await response.prepare(request)
        sock = request.transport.get_extra_info("socket") if request.transport else None
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        me = self.stream = object()  # a newer GET takes the stream over
        self.stream_transport = request.transport
        self.dropped, sent = 0, 0
        log(f"music: {request.remote} takes the stream, {self.queued / 2 / RATE:.2f} s were waiting for it")
        try:
            while self.sounding and self.stream is me:
                if not self.chunks:
                    self.more.clear()
                    await self.more.wait()
                    continue
                chunk = self.chunks.popleft()
                self.queued -= len(chunk)
                await response.write(chunk)
                sent += len(chunk)
        except ConnectionError as e:
            log(f"music: the board's connection broke ({e.__class__.__name__})")
        finally:
            if self.stream is me:  # not a newer GET's, and not one given up in on_board()
                self.stream = self.stream_transport = None
            log(f"music: stream to {request.remote} over, {sent / 2 / RATE:.1f} s of audio"
                + (f", {self.dropped / 2 / RATE:.1f} s dropped (the board was not taking it)" if self.dropped else ""))
        return response
