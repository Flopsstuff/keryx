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

What plays is told to whoever asks (now_playing: the voice model's tool and prompt, Hermes' device status,
`<path>/status`), as far as this machine knows it: the program whose stream is linked to the sink and the tags it
gave PipeWire, and the title, artist, album and position of an MPRIS player on the session bus, when there is one.
Spotify's receiver (Soloist) has no MPRIS: when the stream is its own it is asked itself (`soloist ctl now --json`),
and also when nothing sounds, since it alone knows of a track that is paused.

The same sources take orders (Music.control: the voice model's music_control and play_music, `<path>/music-control`,
`music.sh pause`): pause, resume, the next and the previous track, shuffle, and playing or queueing a Spotify URI, go
to the receiver over its local control (`soloist ctl …`), with no round trip through Spotify's Web API; the first
four also to an MPRIS player. What plays from anything else cannot be worked from here. Muting the music is another
matter and needs no source: the board is told a level at which nothing is heard (`music_set`), so whatever plays
goes on unheard and its own volume stays as it was. It lasts until it is unmuted, new music is asked for, or the
bridge restarts.
"""

import asyncio
import collections
import json
import math
import os
import shutil
import socket
import time

import numpy as np
from aiohttp import web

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
INFO_TIMEOUT_S = 1.5  # for pw-dump or busctl to answer
QUIET_S = 3  # silent for longer, nothing "is playing", though the board's channel stays open for KERYX_MUSIC_IDLE
PAUSED_EVERY_S = 10  # and what they say of music that is paused
MPRIS = "org.mpris.MediaPlayer2"
RECEIVER = "soloist"  # Spotify's Connect receiver, by its program's name: `soloist ctl now --json` tells what it holds
NAMELESS = ("", "-", "playback", "audiostream", "audio stream", "audio-src", "output")  # media.name that says nothing
MUTED_DB = -120.0  # the level the board gets while the music is muted: not heard
SETTLE_S = 2.5  # how long an order to a player may take to show in what it says of itself
# what Music.control takes: for the model's tools, <path>/music-control and `keryx-bridge music`
ACTIONS = ("pause", "resume", "next", "previous", "shuffle_on", "shuffle_off", "play", "queue", "mute", "unmute")
WITH_URI = ("play", "queue")
MPRIS_CALLS = {"pause": "Pause", "resume": "Play", "next": "Next", "previous": "Previous"}
SPOTIFY_KINDS = ("track", "album", "artist", "playlist", "episode", "show")
GOING = ("playing", "buffering")  # what Spotify's receiver calls a track that plays, or is about to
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


async def output(*command):
    """What a command prints, or None when it is not there, fails or takes longer than INFO_TIMEOUT_S."""
    try:
        proc = await asyncio.create_subprocess_exec(*command, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.DEVNULL)
    except OSError:
        return None
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), INFO_TIMEOUT_S)
    except asyncio.TimeoutError:
        out = None
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    return out.decode(errors="replace") if out is not None and proc.returncode == 0 else None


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


def plain(value):
    """busctl's JSON without its types: {"type": "s", "data": "x"} -> "x", also inside arrays and dictionaries."""
    if isinstance(value, dict) and set(value) == {"type", "data"}:
        return plain(value["data"])
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [plain(v) for v in value]
    return value


async def players():
    """The MPRIS players on the session bus: [{"pid", "status", "title", "artist", "album", "position_s",
    "duration_s", "player"}], each with what it gave."""
    try:
        names = [(row["name"], row.get("pid")) for row in json.loads(await output("busctl", "--user", "--json=short",
                                                                                  "list") or "[]")
                 if isinstance(row, dict) and str(row.get("name", "")).startswith(MPRIS + ".")]
    except (TypeError, ValueError, KeyError):
        return []

    async def one(name, pid):
        ask = ("busctl", "--user", "--json=short", "get-property", name, "/org/mpris/MediaPlayer2")
        state, position, identity = await asyncio.gather(
            output(*ask, MPRIS + ".Player", "PlaybackStatus", "Metadata"),
            output(*ask, MPRIS + ".Player", "Position"),  # optional, so asked apart: a failure costs only this
            output(*ask, MPRIS, "Identity"))
        try:
            status, tags = (plain(json.loads(line)) for line in (state or "").splitlines()[:2])
            tags = tags if isinstance(tags, dict) else {}
        except ValueError:
            return None
        artist = tags.get("xesam:artist")
        length = tags.get("mpris:length")
        try:
            at = plain(json.loads(position)) if position else None
            who = plain(json.loads(identity)) if identity else None
        except ValueError:
            at = who = None
        player = {"pid": pid, "bus": name, "status": status, "title": tags.get("xesam:title"),
                  "artist": ", ".join(map(str, artist)) if isinstance(artist, list) else artist,
                  "album": tags.get("xesam:album"),
                  "position_s": round(at / 1e6) if isinstance(at, (int, float)) else None,
                  "duration_s": round(length / 1e6) if isinstance(length, (int, float)) and length > 0 else None,
                  "player": who or name[len(MPRIS) + 1:]}
        return {k: v for k, v in player.items() if v not in (None, "")}

    return [p for p in await asyncio.gather(*(one(name, pid) for name, pid in names)) if p]


def receiver_program():
    """Spotify's receiver on this machine, or None: on the service's PATH, or where a user's own install puts it
    (~/.local/bin, or ~/.local/opt/soloist, where bridge/README.md unpacks it and its unit runs it from)."""
    homes = (os.path.expanduser(f"~/.local/bin/{RECEIVER}"), os.path.expanduser(f"~/.local/opt/{RECEIVER}/{RECEIVER}"))
    return shutil.which(RECEIVER) or next((home for home in homes if os.access(home, os.X_OK)), None)


def held(text, now=None):
    """What Spotify's receiver holds, from the JSON of `soloist ctl now --json` (a `playback_state`): {"status":
    "playing"|"paused", "active", "title", "artist", "album", "position_s", "duration_s", "uri", "context"}, each
    when it is there, and for Music.control "can" (the actions it offers now), "shuffle" and "context_uri"; None
    when it holds nothing or says something else."""
    try:
        state = json.loads(text)
        item = state["item"]
        name = lambda entity: ((entity.get("decorations") or {}).get("identity") or {}).get("name")  # noqa: E731
        about = item.get("decorations") or {}  # the item's name, and under it its album, artists and length
        artists = [name(c.get("entity") or {}) for c in about.get("creators") or [] if isinstance(c, dict)]
        length = (about.get("playback") or {}).get("duration_ms")
        position, context = state.get("position") or {}, state.get("context") or {}
        at = position.get("position_ms")
        if isinstance(at, (int, float)) and state.get("status") == "playing" and position.get("timestamp_ms"):
            # the position is as of its timestamp: brought to now, at the speed it plays
            passed = (time.time() if now is None else now) * 1000 - position["timestamp_ms"]
            at += max(0, passed) * (position.get("speed") or 1)
        if isinstance(at, (int, float)) and isinstance(length, (int, float)) and length > 0:
            at = min(at, length)
        info = {"status": state.get("status"), "active": bool(state.get("is_active")), "title": name(item),
                "can": sorted(state.get("available_actions") or {}),
                "shuffle": bool((state.get("options") or {}).get("shuffle")),
                "artist": ", ".join(a for a in artists if a),
                "album": name((about.get("parent") or {}).get("entity") or {}),
                "position_s": round(at / 1000) if isinstance(at, (int, float)) else None,
                "duration_s": round(length / 1000) if isinstance(length, (int, float)) and length > 0 else None,
                "uri": item.get("uri"), "context_uri": context.get("uri"),
                "context": f'{context.get("entity_type") or "context"} "{name(context)}"' if name(context) else None}
    except (TypeError, ValueError, KeyError, AttributeError):
        return None
    return {k: v for k, v in info.items() if v not in (None, "")} if info.get("title") or info.get("uri") else None


def upcoming(text):
    """What Spotify's receiver plays next, from the JSON of `soloist ctl queue <n> --json` (a `queue_changed`), in
    order: [{"title", "artist", "uri", "from"}], "from" being "queue" for what was added to the queue, "context" for
    the rest of the album or playlist that plays and "autoplay" for what Spotify adds by itself after it; None when
    it says something else."""
    try:
        name = lambda entity: ((entity.get("decorations") or {}).get("identity") or {}).get("name")  # noqa: E731
        tracks = []
        for entry in json.loads(text)["upcoming"]:
            item = entry.get("item") or {}
            artists = [name(c.get("entity") or {}) for c in (item.get("decorations") or {}).get("creators") or []
                       if isinstance(c, dict)]
            track = {"title": name(item), "artist": ", ".join(a for a in artists if a), "uri": item.get("uri"),
                     "from": entry.get("source")}
            if track["title"] or track["uri"]:
                tracks.append({k: v for k, v in track.items() if v})
    except (TypeError, ValueError, KeyError, AttributeError):
        return None
    return tracks


def ahead(tracks):
    """For now_playing, of the tracks that come next (upcoming(), asked for QUEUE_MAX + 1): the first NEXT_TOLD by
    title and artist, and how many there are in all, "queued_more" when there are more than QUEUE_MAX."""
    if tracks is None:
        return {}
    told_of = [{k: t[k] for k in ("title", "artist") if t.get(k)} for t in tracks[:NEXT_TOLD]]
    return {"next": told_of, "queued": min(len(tracks), QUEUE_MAX)} | \
        ({"queued_more": True} if len(tracks) > QUEUE_MAX else {})


PRIVATE = ("pid", "bus", "status", "active", "can", "shuffle", "context_uri")  # of a player: not for now_playing


def named(player):
    """The track a player holds, for the answer to an order: its title, artist and album."""
    return {k: player[k] for k in ("title", "artist", "album") if player and player.get(k)}


def spotify_uri(text):
    """A Spotify URI from what was given, a URI or a link to open.spotify.com; None when it is neither."""
    text = str(text or "").strip()
    if text.startswith("https://open.spotify.com/"):
        parts = text[len("https://open.spotify.com/"):].split("?")[0].strip("/").split("/")
        parts = parts[1:] if parts and parts[0].startswith("intl-") else parts
        text = "spotify:" + ":".join(parts[:2])
    parts = text.split(":")
    good = len(parts) == 3 and parts[0] == "spotify" and parts[1] in SPOTIFY_KINDS and parts[2].isalnum()
    return text if good else None


def clock(seconds):
    return f"{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}" if seconds >= 3600 \
        else f"{seconds // 60}:{seconds % 60:02d}"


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
        self.receiver = receiver_program()  # Spotify's receiver, asked for its track; None where there is none
        self.last_bus = None  # the MPRIS player that sounded here last, by its bus name; None for anything else
        self.of_receiver = False  # what plays, or is paused, is Spotify's receiver's: it has a queue to tell
        self.muted = False  # the music is muted on the board (MUTED_DB): until unmuted, or the bridge restarts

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
        """POST <path>/music-control with {"action": "pause"|"resume"|"next"|"previous"|"shuffle_on"|"shuffle_off"|
        "mute"|"unmute"}, or {"action": "play"|"queue", "uri": "spotify:…"}: what came of it, as control() tells."""
        if not self.authorized(request):
            return web.json_response({"error": "bad token"}, status=401)
        try:
            body = await request.json()
        except ValueError:
            body = None
        action = body.get("action") if isinstance(body, dict) else None
        if action not in ACTIONS:
            return web.json_response({"error": f"send an action: {', '.join(ACTIONS)}; play and queue with a uri"},
                                     status=400)
        answer = await self.control(action, body.get("uri"))
        return web.json_response(answer, status=409 if "error" in answer else 200)

    def spawn(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def run(self):
        if self.command is None:
            log(f"music: off ({self.off})")
            return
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
        {"playing": true, "for_s": 95, "app": "pw-play", "file": "song.mp3", "artist": "…"}, with an MPRIS player or
        Spotify's receiver also "title", "album", "position_s", "duration_s", and "player" or "uri" and "context";
        {"playing": false} when nothing does, with "paused": true and the track when Spotify's receiver holds one.
        With Spotify's receiver also what comes next: "next", the first NEXT_TOLD tracks by title and artist, and
        "queued", how many there are (up to QUEUE_MAX; "queued_more" beyond)."""
        heard = self.audible()
        if not heard and not self.receiver:
            self.info, self.info_at = {"playing": False}, time.monotonic()
        elif bool(self.info.get("playing")) != heard or time.monotonic() - self.info_at > INFO_FRESH_S:
            if self.looking is None:
                self.looking = asyncio.ensure_future(self.look())
                self.looking.add_done_callback(lambda _: setattr(self, "looking", None))
            await asyncio.shield(self.looking)
        return self.info | ({"for_s": round(time.monotonic() - self.since)} if self.info.get("playing") else {}) \
            | ({"muted": True} if self.muted else {})

    # ------------------------------------------------------------ orders to what plays

    async def control(self, action, uri=None):
        """Carries out one of ACTIONS and tells what came of it, in a few words a model can pass on: {"status":
        "paused", "title": …}, {"status": "nothing is playing"}, {"error": …}. Never raises."""
        try:
            if action in ("mute", "unmute"):
                return await self.mute(action == "mute")
            if action in WITH_URI:
                wanted = spotify_uri(uri)
                if wanted is None:
                    return {"error": "uri must be a Spotify URI such as spotify:track:<ID>, spotify:album:<ID>, "
                                     "spotify:artist:<ID> or spotify:playlist:<ID>"}
                if not self.receiver:
                    return {"error": "there is no Spotify receiver on this speaker"}
                answer = await self.order_receiver(action, wanted)
                if action == "play" and "error" not in answer and self.muted:
                    answer |= await self.mute(False)  # asked for music: it is to be heard
            else:
                kind, bus = await self.source()
                if kind == "receiver":
                    answer = await self.order_receiver(action)
                elif kind == "mpris":
                    answer = await self.order_player(action, bus)
                else:
                    answer = {"error": f"what plays comes from {bus}, which cannot be worked from here"} if bus \
                        else {"status": "nothing is playing, and nothing is paused"}
            log(f"music: {action}{f' {uri}' if uri else ''}: {json.dumps(answer, ensure_ascii=False)[:160]}")
            self.info_at = 0.0  # what plays has changed: the next question looks again
            self.spawn(self.now_playing())
            return answer | ({"muted": True, "note": "The music is muted on the speaker: nothing of it is heard "
                              "until it is unmuted."} if self.muted else {})
        except Exception as e:  # noqa: BLE001 - whoever asked hears that it did not work
            log(f"music: {action} failed ({e!r})")
            return {"error": str(e)[:200] or e.__class__.__name__}

    async def source(self):
        """Who takes the orders now: ("receiver", None), ("mpris", its bus name), (None, the program that plays and
        cannot be worked) or (None, None) when nothing plays and nothing is paused."""
        if self.audible():
            dump, known = await asyncio.gather(output("pw-dump"), players())
            stream = (linked(dump, self.sink) or [{}])[0]
            if stream.get("binary") == RECEIVER and self.receiver:
                return "receiver", None
            player = self.player_of(stream, known)
            return ("mpris", player["bus"]) if player else (None, stream.get("app") or "a program without controls")
        # nothing sounds: what is paused can be resumed. First the player that sounded here last, if it is the one
        # paused (Spotify's receiver would otherwise take a "resume" meant for it, and pull the account's playback
        # over from wherever it is). Then the receiver, also when it is not Spotify's device now: after a restart
        # it is not, and resuming is what makes it so. Only then the one player that happens to be paused: a media
        # session on this machine's desktop is not what the speaker was playing.
        paused = [p for p in await players() if p.get("status") == "Paused"]
        if self.last_bus and any(p["bus"] == self.last_bus for p in paused):
            return "mpris", self.last_bus
        if self.receiver and await self.spotify():
            return "receiver", None
        return ("mpris", paused[0]["bus"]) if len(paused) == 1 else (None, None)

    @staticmethod
    def player_of(stream, known):
        """The MPRIS player whose stream it is; or, for a stream that says nothing of itself, the only one that plays
        (a player elsewhere on this machine must not lend its title to somebody else's stream)."""
        player = next((p for p in known if p.get("pid") and p.get("pid") == stream.get("pid")), None)
        going = [p for p in known if p.get("status") == "Playing"]
        if player is None and len(going) == 1 and not stream.get("title") and not stream.get("file"):
            player = going[0]
        return player

    async def settled(self, look, done):
        """Asks `look` until `done` holds of its answer, for SETTLE_S; the last answer either way."""
        until = time.monotonic() + SETTLE_S
        while True:
            state = await look()
            if (state is not None and done(state)) or time.monotonic() > until:
                return state
            await asyncio.sleep(0.15)

    async def order_receiver(self, action, uri=None):
        """An order to Spotify's receiver, over its local control. `soloist ctl` says nothing of what came of it, so
        the receiver is asked before, for whether there is anything to do, and after, for what it did."""
        before = await self.spotify() or {}
        can, status = before.get("can") or [], before.get("status")
        if action == "queue":
            if await output(self.receiver, "ctl", "add-to-queue", uri) is None:
                return {"error": "Spotify's receiver did not take it"}
            return {"status": "added to the queue"}
        if action == "play":
            if await output(self.receiver, "ctl", "play", uri) is None:
                return {"error": "Spotify's receiver did not take it"}
            was = before.get("uri"), before.get("context_uri")

            def started(s):
                # an artist plays as a list of its own, with the artist's ID in its name; or just: not what it was
                return s.get("status") in GOING and (
                    uri in (s.get("uri"), s.get("context_uri")) or uri.split(":")[2] in str(s.get("context_uri"))
                    or (s.get("uri"), s.get("context_uri")) != was)
            now = await self.settled(self.spotify, started)
            if not now or not started(now):  # settled() gives its last answer also when the time is up
                return {"error": "Spotify did not start it: the receiver may be offline, or the URI is not playable"}
            return {"status": "playing"} | named(now)
        if not before:
            return {"status": "nothing is playing, and nothing is paused: there is nothing to " + action.split("_")[0]}
        if not before.get("active") and action != "resume":
            # not Spotify's device at the moment: what it tells is the account's playback, on a phone perhaps
            return {"status": "nothing is playing on this speaker"
                    + ("; Spotify is playing on another device" if status in GOING else "")}
        if action == "pause":
            if status not in GOING:
                return {"status": "already paused"} | named(before)
            await output(self.receiver, "ctl", "pause")
            now = await self.settled(self.spotify, lambda s: s.get("status") == "paused") or {}
            return ({"status": "paused"} if now.get("status") == "paused"
                    else {"error": "Spotify did not pause it"}) | named(now or before)
        if action == "resume":
            if status in GOING and before.get("active"):
                return {"status": "already playing"} | named(before)
            await output(self.receiver, "ctl", "play")  # this also makes the speaker Spotify's active device again
            now = await self.settled(self.spotify, lambda s: s.get("status") in GOING and s.get("active")) or {}
            return ({"status": "playing"} if now.get("status") in GOING and now.get("active")
                    else {"error": "Spotify did not resume it on this speaker"}) | named(now or before)
        if action in ("next", "previous"):
            if action == "next" and "skip_next" not in can:
                return {"status": "there is no next track"} | named(before)
            await output(self.receiver, "ctl", "next" if action == "next" else "prev")
            now = await self.settled(self.spotify, lambda s: s.get("uri") != before.get("uri")) or {}
            if not now.get("uri"):  # it stopped answering, or tells of no track: not a change of track
                return {"error": "Spotify's receiver does not tell what plays now"}
            if now.get("uri") == before.get("uri"):
                # Spotify's "previous" goes back to the start of the track when there is none before it
                return {"status": "the same track, from its start" if action == "previous"
                        else "the track did not change"} | named(now)
            return {"status": "playing" if now.get("status") in GOING else now.get("status") or "changed"} \
                | named(now)
        on = action == "shuffle_on"
        await output(self.receiver, "ctl", "shuffle", "on" if on else "off")
        now = await self.settled(self.spotify, lambda s: bool(s.get("shuffle")) == on) or {}
        return {"shuffle": bool(now.get("shuffle"))} if now else {"error": "Spotify's receiver does not answer"}

    async def order_player(self, action, bus):
        """An order to an MPRIS player: pause, resume, next, previous."""
        if action not in MPRIS_CALLS:
            return {"error": f"this player cannot {action.replace('_', ' ')} from here"}
        if await output("busctl", "--user", "call", bus, "/org/mpris/MediaPlayer2", MPRIS + ".Player",
                        MPRIS_CALLS[action]) is None:
            return {"error": "the player did not take it"}
        wanted = {"pause": ("Paused", "Stopped"), "resume": ("Playing",)}.get(action)

        async def look():
            return next((p for p in await players() if p.get("bus") == bus), None)

        now = await self.settled(look, lambda p: wanted is None or p.get("status") in wanted) or {}
        return {"status": str(now.get("status") or "done").lower()} | named(now)

    async def spotify(self):
        """What Spotify's receiver holds (held()), or None."""
        return held(await output(self.receiver, "ctl", "now", "--json")) if self.receiver else None

    async def coming(self):
        """What Spotify's receiver plays after the current track (upcoming()), up to QUEUE_MAX + 1 of them; None
        when it does not tell."""
        if not self.receiver:
            return None
        text = await output(self.receiver, "ctl", "queue", str(QUEUE_MAX + 1), "--json")
        return upcoming(text) if text else None

    async def queue(self):
        """The whole queue for whoever asks (the model's get_queue, GET <path>/music-queue): what plays or is
        paused, then {"queue": [{"n", "title", "artist", "uri", "from"}], "count"} in the order it will play, up to
        QUEUE_MAX tracks, "more" when there are more. Only Spotify's receiver tells one; never raises."""
        try:
            now = await self.now_playing()
            current = {k: now[k] for k in ("playing", "paused", "title", "artist") if k in now}
            if not self.of_receiver:
                return current | {"queue": [], "note": "What plays now has no queue that can be read: only Spotify "
                                  "on this speaker has one." if now.get("playing") else "Nothing is playing or "
                                  "paused in Spotify on this speaker, so there is no queue."}
            tracks = await self.coming()
            if tracks is None:
                return current | {"error": "Spotify's receiver did not tell its queue"}
            answer = current | {"queue": [{"n": n} | t for n, t in enumerate(tracks[:QUEUE_MAX], 1)],
                                "count": min(len(tracks), QUEUE_MAX)}
            return answer | ({"more": f"There are more than {QUEUE_MAX} tracks; these are the first."}
                             if len(tracks) > QUEUE_MAX else {})
        except Exception as e:  # noqa: BLE001 - whoever asked hears that it did not work
            log(f"music: the queue could not be told ({e!r})")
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
            log(f"music: what plays could not be told ({e!r})")
            info = {"playing": heard}
        if info is not None and self.audible() == heard:
            if (info.get("playing") or info.get("paused") or self.info.get("paused")) and \
                    {k: v for k, v in info.items() if k != "position_s"} != \
                    {k: v for k, v in self.info.items() if k != "position_s"}:
                log(f"music: {told(info)}")
            self.info, self.info_at = info, time.monotonic()

    async def of_pause(self):
        """Nothing sounds: all there can be is a track paused in Spotify's receiver while this speaker is its
        device."""
        track, tracks = await asyncio.gather(self.spotify(), self.coming())
        track = track or {}
        self.of_receiver = track.get("status") == "paused" and bool(track.get("active"))
        if not self.of_receiver:
            return {"playing": False}
        return {"playing": False, "paused": True, "app": "Spotify"} | {k: v for k, v in track.items()
                                                                       if k not in PRIVATE} | ahead(tracks)

    async def of_stream(self):
        """Music sounds: whose stream it is and what that program says of it; None to let the last answer stand."""
        dump, known = await asyncio.gather(output("pw-dump"), players())
        streams = linked(dump, self.sink)
        stream = streams[0] if streams else {}
        player = self.player_of(stream, known)
        ours = stream.get("binary") == RECEIVER
        tracks = None
        if player is None and ours:
            # no MPRIS there: the receiver is asked itself, also for what it plays next
            player, tracks = await asyncio.gather(self.spotify(), self.coming())
        if not stream and player is None and self.info.get("playing"):
            return None  # nothing is linked any more: the player has just stopped, and what it played still stands
        self.of_receiver = ours and player is not None
        self.last_bus = None if ours else (player or {}).get("bus")  # whom a later "resume" means: source()
        info = {"playing": True} | {k: v for k, v in stream.items() if k not in ("pid", "binary")}
        info |= {k: v for k, v in (player or {}).items() if k not in PRIVATE} | (ahead(tracks) if ours else {})
        if ours and (player or {}).get("status") == "paused":
            # paused a moment ago: its last sound has not faded from audible() yet
            info = {"playing": False, "paused": True} | {k: v for k, v in info.items() if k != "playing"}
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
            elif self.receiver and (self.info.get("playing") or self.info.get("paused") and age > PAUSED_EVERY_S):
                # the music has just gone quiet, or is paused in Spotify's receiver: is a track still held there?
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
