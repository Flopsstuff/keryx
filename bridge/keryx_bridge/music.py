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
"""

import asyncio
import collections
import json
import math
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
        self.dropped = 0
        self.tasks = set()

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
        return {"gain_db": v["gain"], "duck_db": round(20 * math.log10(v["duck"]), 1), "attack_ms": v["attack"],
                "release_ms": v["release"], "fade_ms": v["fade"]}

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
        if self.link.ws is not None and not self.link.ws.closed and self.link.music:
            # also when nothing plays: the board keeps them, and music_start repeats them anyway
            if await self.link.send({"type": "music_set", **self.board_settings()}):
                log(f"board ← music_set {json.dumps(self.board_settings())}")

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
        return web.json_response(self.values)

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

    async def watch(self):
        while True:
            await asyncio.sleep(1)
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
        """A board has connected: music that is playing goes on there."""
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
            if self.stream is me:
                self.stream = None
            log(f"music: stream to {request.remote} over, {sent / 2 / RATE:.1f} s of audio"
                + (f", {self.dropped / 2 / RATE:.1f} s dropped (the board was not taking it)" if self.dropped else ""))
        return response
