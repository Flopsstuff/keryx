"""The voice bridge for the Keryx board on Wi-Fi: a WebSocket server running the voice pipeline (voice.py).

The board connects to ws://<host>:8765/keryx and keeps the connection (protocol v1, agreed with the firmware):

board → bridge
  {"type":"hello","id":"keryx-a1b2c3","token":"…","firmware":"…"}   first message; a wrong token closes with 4001;
                                                   "saved_log":true when the board saved its journal while it had no
                                                   bridge: read here with `log saved`, logged, then cleared
  {"type":"wake","score":0.97,"preroll_ms":500}   then 16 kHz mono PCM16 frames of 20 ms: preroll_ms of audio from
                                                   before the wake, then live, until listen_stop; a wake during a
                                                   running stream comes with preroll_ms 0 and no extra audio
  {"type":"played"}                                the board has finished playing (after play_end or play_stop)
  {"type":"volume","value":N}                      the board's volume after any change (also "volume" in hello)
  {"type":"mute","value":true|false}               the microphone muted or not, after any change (also "muted" in
                                                   hello); muted, the board neither wakes nor streams
  {"type":"stop"}                                  the stop button: end the conversation (the answer stops, then
                                                   listen_stop); nothing to do when there is none
  {"type":"console","id":N,"output":"…"}           what a console line printed (the answer to the one below)
  {"type":"music","open":true,"buffered_ms":N,…}   how the music channel is doing, every 10 s while it is open, and
                                                   once that it has closed ("open":false,"ended":"…"); a firmware
                                                   that plays music says "music":1 in its hello
bridge → board
  {"type":"ready"}                                 the answer to a good hello
  {"type":"listen_stop"}                           stop streaming the microphone
  {"type":"sound","name":"thinking"|"stop"|"wake"|"end"}   the board's own sounds; "end" (a conversation ended on
                                                   purpose) also closes the LED ring
  {"type":"play_start","rate":24000}, binary PCM16 mono of any size, {"type":"play_end"}   one answer
  {"type":"play_stop"}                             cut the answer now
  {"type":"volume","value":0..100} or "delta":±n   set the board's volume (100 = 0 dB, 0.5 dB a step)
  {"type":"mute","value":true|false}               mute or unmute the microphone (only the microphone: playback
                                                   goes on); without "value" a query
  {"type":"console","id":N,"line":"…"}             run a line of the board's serial console; the board allows only
                                                   a safe set (status, ring, volume, … — not set, erase, reboot)
  {"type":"music_start","rate":48000,"gain_db":-6,"duck_db":12,"attack_ms":30,"release_ms":400,"fade_ms":200}
                                                   music plays (music.py): the board then connects a second time,
                                                   GET <path>/music with the token, and gets it as the body: 48 kHz
                                                   mono PCM16 LE in real time, mixed with the answers at gain_db,
                                                   duck_db lower during a conversation (down in attack_ms, back in
                                                   release_ms), fading in at its start and out at its end (fade_ms)
  {"type":"music_set","duck_db":12,…}              any of those five settings, at any time: they act at once
  {"type":"music_stop"}                            the music is over: close that connection

HTTP control on the same port, with the same token as `Authorization: Bearer …`: GET <path>/status (with "music",
whether any plays, and "now_playing", what it is as far as that is known: music.py);
POST <path>/volume with {"value": 0..100} or {"delta": n}, which answers with the volume the board reports back;
POST <path>/say with {"text": "…"} and optionally {"volume": 0..100} or {"volume_delta": ±n}, which says it on the
board (at that volume, or that far from the board's, on the board's scale) and answers once it has been played;
POST <path>/mute with {"value": true|false} and optionally {"for": seconds}, after which the bridge unmutes;
POST <path>/console with {"line": "…"}, which runs it on the board's console and answers with what it printed;
POST <path>/end, optionally with {"now": true}, which ends the conversation without waiting for silence: once the
answer in progress has been played, or at once with "now" (as the stop button does);
GET <path>/music-settings, the music's five settings (and "muted"), and POST <path>/music-settings with any of
{"duck": times, "attack": ms, "release": ms, "gain": dB, "fade": ms}, which changes them at once and for good;
POST <path>/music-control with {"action": "pause"|"resume"|"next"|"previous"|"shuffle_on"|"shuffle_off"|"mute"|
"unmute"}, or {"action": "play"|"queue", "uri": "spotify:…"}, an order to what plays, or the music's mute on the
board, answered with what came of it (music.py); GET <path>/music-queue, what plays and every track queued after it.

Wake log (wakelog.py): at every detection of the wake word the board POSTs <path>/wake-clip with the token, the
header X-Keryx-Score and the last 3 s the wake word heard as the body (16 kHz mono PCM16 LE, the ASR beam), beside
the WebSocket; with the wake check (wakecheck.py) xAI transcribes it, and a conversation the wake started without
Keryx in that transcript is ended as a false wake; GET <path>/wakes?count=N lists the latest, and
POST <path>/wake-label with {"label": "false"|"true"|null} and optionally {"id": "…"} labels one (the latest when no
id is given).

With KERYX_NTFY_URL set the bridge also says the messages of an ntfy topic (announce.py).

The bridge checks the token against the KERYX_BRIDGE_TOKEN setting. Everything else (Hermes, xAI, the options)
lives in voice.py.
"""

import asyncio
import base64
import io
import json
import os
import pathlib
import secrets
import socket
import sys
import time
import wave

import aiohttp
import numpy as np
from aiohttp import web

from .announce import Announcer
from .mcp import servers
from .music import Music
from .voice import CONFIG, PACKAGE, STT_RATE, Assistant, apply_gain, dbfs, env, log, speakable, untagged
from .wakecheck import DEFAULT_KEYTERMS, TAIL, stands, transcribe
from .wakelog import LABELS, WakeLog

KEEP_S = 120  # seconds of the board's microphone kept for STT
REPO = PACKAGE.parents[1]
INSTALLED = pathlib.Path(sys.argv[0]).name == "keryx-bridge"  # run as the command, not from source
# where the bridge lives, so that Hermes, on the same machine, can look into it or change it when asked
BRIDGE_LINES = [
    f"bridge code: {REPO} (git checkout of the Keryx repository: the bridge is bridge/keryx_bridge, this prompt "
    "bridge/keryx_bridge/prompts/voice.md, the board's firmware firmware/)",
    f"bridge config: {CONFIG} (holds API keys: never print or send them)" if CONFIG else "bridge config: none",
] + ([
    "bridge service: systemd user unit keryx-bridge; logs: journalctl --user -u keryx-bridge; after changing the "
    f"code: cd {REPO} && bridge/install.sh (restarts the service, which ends the current conversation)",
] if os.environ.get("INVOCATION_ID") else []) + ([
    f"volume control: {REPO}/set_volume.sh 0..100|+n|-n (no argument prints the current volume)",
    f"microphone control: {REPO}/mute.sh [30m|2h] stops Keryx listening (optionally for a while), {REPO}/unmute.sh "
    "starts it again; when the user asks you not to listen, say a short goodbye first, then mute",
    f"board console: {REPO}/console.sh <command> runs a command on the board and prints its answer, e.g. "
    "`ring brightness` (the LED ring's day/night brightness: `ring brightness night 5 22:00`), `status`, `config`; "
    "only a safe set is allowed",
    f"wake log: {REPO}/wake_label.sh lists the latest wakes (id, time, score, label); `wake_label.sh false` labels "
    "the latest one false, `wake_label.sh false <id>` another one; `true` for a real one, `none` takes it off",
    f"ending a conversation: {REPO}/end.sh makes Keryx stop listening once your answer has been played, instead of "
    "waiting for silence: use it when the user says the conversation is over, with a short goodbye in the same "
    "answer; `end.sh --now` cuts everything at once",
    f'speak on your own: {REPO}/say.sh [--volume N] "text" (says it on the speaker, after any answer in progress; '
    "for reminders, timers or anything the user asked to be told later; --volume 0..100 says it at that volume, on "
    "the same scale as the volume above, and --volume -20 / +10 that far from it, without changing it: use a low "
    "one at night or when asked to be quiet)",
] if INSTALLED else [])
# and the music, where the bridge has any (music.py): the same orders the live voice model gives with its own tools
MUSIC_LINES = [
    "music control: this speaker is the Spotify Connect device named Keryx. Play, pause, skip and queue with your "
    "Spotify tools (search, then play), always on that device, so that the music comes out of this speaker. "
    f"What belongs to the speaker itself is {REPO}/music.sh: `mute` / `unmute` silence the music without stopping "
    "it (the microphone is another thing), `now` prints what plays from any source and what comes next, and without "
    "arguments it prints how the music is mixed with your voice. Each answers with what came of it",
] if INSTALLED else []


class BoardMic:
    """The board's microphone stream as voice.py's microphone: 16 kHz PCM16 as it arrives over the WebSocket."""

    rate = STT_RATE
    chunk = STT_RATE // 50

    def __init__(self):
        self.data = bytearray()
        self.base = 0  # frame number of data[0]

    @property
    def frames(self):
        return self.base + len(self.data) // 2

    def append(self, pcm):
        self.data += pcm[:len(pcm) // 2 * 2]
        extra = len(self.data) // 2 - KEEP_S * self.rate
        if extra > self.rate * 10:
            del self.data[:extra * 2]
            self.base += extra

    def oldest(self):
        return self.base

    def slice(self, start, end):
        start, end = max(start, self.base), max(end, self.base)
        return np.frombuffer(bytes(self.data[(start - self.base) * 2:(end - self.base) * 2]), np.int16)

    def reader(self):
        return self.slice

    def level(self, seconds=1.0):
        return dbfs(self.slice(self.frames - int(seconds * self.rate), self.frames))


class Link:
    """The board's current WebSocket, if it is connected; voice.py's board for the sound commands."""

    def __init__(self):
        self.ws = None
        self.id = None
        self.firmware = None
        self.music = False  # the firmware plays music (music.py): "music" in its hello
        self.volume = None  # 0..100 as the board last reported it
        self.volume_changed = asyncio.Event()
        self.muted = None  # the microphone, as the board last reported it
        self.muted_until = None  # epoch seconds when the bridge will unmute, for a timed mute
        self.mute_changed = asyncio.Event()
        self.console_waiting = {}  # id -> future of the board's output
        self.console_id = 0
        # what the bridge can do besides: the live voice model's own controls (live.py), set by the Bridge
        self.mute_for = None  # async (value, seconds or None) -> the state the board reports
        self.label_wake = None  # async (label) -> the wake it labelled, or None
        self.now_playing = None  # async () -> what music plays, as far as it is known (music.py)
        self.music_line = None  # () -> the same as one line for a prompt
        self.music_control = None  # async (action, uri) -> what came of an order to the music, or of muting it
        self.music_queue = None  # async () -> what plays and every track queued after it

    async def send(self, message, conversation=None):
        if self.ws is None or self.ws.closed:
            log(f"board ← {message['type']}: no board connected, not sent", conversation)
            return False
        await self.ws.send_str(json.dumps(message))
        return True

    async def sound(self, name, conversation=None):
        if await self.send({"type": "sound", "name": name}, conversation):
            log(f"board ← sound {name}", conversation)

    async def listen_stop(self, conversation=None):
        if await self.send({"type": "listen_stop"}, conversation):
            log("board ← listen_stop", conversation)

    def status(self):
        """Lines for the "Device status" section of the voice prompt: the board's state and where the bridge lives."""
        lines = []
        if self.ws is None:
            lines.append("board: not connected")
        else:
            if self.volume is not None:
                lines.append(f"volume: {self.volume} of 100 (100 is the loudest; 0.5 dB a step)")
            if self.muted is not None:
                until = (f" until {time.strftime('%H:%M', time.localtime(self.muted_until))}"
                         if self.muted and self.muted_until else "")
                lines.append(f"microphone: {'muted' + until if self.muted else 'on'}")
        # after the lines that never change, so that those stay the same from one request to the next
        return (lines + BRIDGE_LINES + (MUSIC_LINES if self.music_control is not None else [])
                + ([f"music playing from this speaker now: {self.music_line()}"]
                   if self.ws is not None and self.music and self.music_line is not None else []))

    async def set_mute(self, value):
        """Mutes or unmutes the microphone; returns the state the board reports back, or None after 2 s."""
        self.mute_changed.clear()
        if not await self.send({"type": "mute", "value": bool(value)}):
            return None
        log(f"board ← mute {bool(value)}")
        try:
            await asyncio.wait_for(self.mute_changed.wait(), 2)
        except asyncio.TimeoutError:
            log("board: no mute reply within 2 s (firmware without mute?)")
            return None
        return self.muted

    async def console(self, line, timeout=15):
        """Runs a line on the board's console; returns what it printed, or None if it did not answer in time."""
        self.console_id += 1
        number = self.console_id
        future = asyncio.get_running_loop().create_future()
        self.console_waiting[number] = future
        try:
            if not await self.send({"type": "console", "id": number, "line": line}):
                return None
            log(f"board ← console {line!r}")
            return await asyncio.wait_for(future, timeout)
        except asyncio.TimeoutError:
            log(f"board: no console answer within {timeout} s (firmware without the console over Wi-Fi?)")
            return None
        finally:
            self.console_waiting.pop(number, None)

    def on_console(self, number, output):
        future = self.console_waiting.get(number)
        if future is not None and not future.done():
            future.set_result(output)

    async def set_volume(self, message):
        """Sends a volume message and returns the volume the board reports back, or None after 2 s."""
        self.volume_changed.clear()
        if not await self.send({"type": "volume", **message}):
            return None
        log(f"board ← volume {json.dumps(message)}")
        try:
            await asyncio.wait_for(self.volume_changed.wait(), 2)
        except asyncio.TimeoutError:
            log("board: no volume reply within 2 s")
            return None
        return self.volume


class BoardSpeaker:
    """The board's speaker as voice.py's speaker: play_start, binary PCM, play_end, then the board says `played`.

    The board plays as the audio arrives, so a stretch of sound counts from the first piece sent until `played`, in
    frames of the board's microphone stream."""

    def __init__(self, link, mic, rate, gain):
        self.link = link
        self.mic = mic
        self.rate = rate
        self.gain = gain
        self.name = "Keryx over Wi-Fi"
        self.first_sound = None
        self.sounding = []  # [start, end] microphone frames; end is None while still playing
        self.underflows = 0  # the board does not report them
        self.started = None  # monotonic time of play_start, while an answer is open on the board
        self.sent = 0  # bytes of the open answer sent so far
        self.ends_at = 0.0  # when the board will have played everything sent, if it plays as audio arrives
        self.starved = []  # seconds the board had nothing to play in the middle of an answer
        self.played = asyncio.Event()
        self.played.set()

    def sounded(self, start, end, before, after):
        for s, e in list(self.sounding):
            if s - before <= end and (e is None or start <= e + after):
                return True
        return False

    async def feed(self, pcm):
        if self.started is None:
            if not await self.link.send({"type": "play_start", "rate": self.rate}):
                return
            log(f"board ← play_start {self.rate} Hz")
            self.started = self.first_sound = self.ends_at = time.monotonic()
            self.sent = 0
            self.played.clear()
            self.sounding = self.sounding[-50:] + [[self.mic.frames, None]]
        pcm = apply_gain(pcm, self.gain)
        now = time.monotonic()
        if self.sent and now > self.ends_at + 0.02:
            self.starved.append(now - self.ends_at)
            log(f"speaker: the board ran dry for {(now - self.ends_at) * 1000:.0f} ms before this piece")
        self.ends_at = max(now, self.ends_at) + len(pcm) / 2 / self.rate
        self.sent += len(pcm)
        await self.link.ws.send_bytes(pcm)

    async def end(self):
        if self.started is not None:
            await self.link.send({"type": "play_end"})
            log(f"board ← play_end after {self.sent / 2 / self.rate:.1f} s of audio")

    def queued(self):
        """Seconds sent but not played yet, assuming the board started playing at play_start."""
        if self.started is None:
            return 0.0
        return max(0.0, self.ends_at - time.monotonic())

    async def drain(self):
        if self.started is None:
            return
        try:
            await asyncio.wait_for(self.played.wait(), self.queued() + 5)
        except asyncio.TimeoutError:
            log("speaker: no `played` from the board in time")
            self.on_played()

    def clear(self):
        dropped = self.queued()
        if self.started is not None:
            asyncio.create_task(self.link.send({"type": "play_stop"}))
            log("board ← play_stop")
        return dropped

    def on_played(self):
        if self.sounding and self.sounding[-1][1] is None:
            self.sounding[-1][1] = self.mic.frames
        self.started = None
        self.played.set()


class Bridge:
    def __init__(self, args, session):
        self.args = args
        self.token = env("KERYX_BRIDGE_TOKEN")
        self.mic = BoardMic()
        self.link = Link()
        self.speaker = BoardSpeaker(self.link, self.mic, args.tts_rate, 10 ** (args.gain / 20))
        self.assistant = Assistant(args, self.mic, self.speaker, self.link, session)
        self.say_lock = asyncio.Lock()
        self.unmute_task = None
        self.saved_log_task = None  # a reference, so that the task is not collected while it runs
        self.wakelog = WakeLog(args.wakes) if args.wakes else None
        log(f"wake log: {self.wakelog.folder if self.wakelog else 'off'}")
        self.link.mute_for = self.mute
        self.music = Music(self.link, self.authorized)
        if self.music.command is not None:
            self.link.now_playing, self.link.music_line = self.music.now_playing, self.music.line
            self.link.music_control, self.link.music_queue = self.music.control, self.music.queue
        if self.wakelog is not None:
            self.link.label_wake = lambda label: asyncio.to_thread(self.wakelog.label, label, None)
        self.keyterms = [k.strip() for k in args.wake_keyterms.split(",") if k.strip()]
        self.wake_checks = set()  # running checks, so that the tasks are not collected
        self.wake_at = None  # (when, microphone frame) of the latest wake message: where its clip ends
        log(f"wake check: {'on, key terms ' + ', '.join(self.keyterms) if args.wake_check else 'off'}")

    def status(self):
        if self.link.ws is None:
            return "no board connected"
        return f"board {self.link.id} connected"

    async def handle(self, request):
        ws = web.WebSocketResponse(heartbeat=30, max_msg_size=1 << 20)
        await ws.prepare(request)
        sock = request.transport.get_extra_info("socket") if request.transport else None
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        peer = request.remote
        log(f"board: connection from {peer}")
        try:
            hello = await ws.receive(timeout=10)
        except asyncio.TimeoutError:
            log(f"board {peer}: no hello within 10 s, closing")
            await ws.close(code=4002, message=b"no hello")
            return ws
        if hello.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED):
            log(f"board {peer}: closed the connection before its hello")
            return ws
        try:
            hello = json.loads(hello.data) if hello.type == aiohttp.WSMsgType.TEXT else {}
        except json.JSONDecodeError:
            hello = {}
        if hello.get("type") != "hello" or not secrets.compare_digest(str(hello.get("token", "")), self.token):
            log(f"board {peer}: bad hello or token ({hello.get('type')!r}, id {hello.get('id')!r}), closing 4001")
            await ws.close(code=4001, message=b"bad token")
            return ws
        if self.link.ws is not None and not self.link.ws.closed:
            log(f"board {self.link.id}: replaced by a new connection")
            await self.link.ws.close(code=4000, message=b"replaced")
        self.link.ws, self.link.id = ws, hello.get("id", "?")
        self.link.firmware, self.link.volume = hello.get("firmware"), hello.get("volume")
        self.link.muted = hello.get("muted")
        self.link.music = bool(hello.get("music"))
        await ws.send_str(json.dumps({"type": "ready"}))
        log(f"board {self.link.id} ready: firmware {hello.get('firmware', '?')!r}, volume {self.link.volume}, "
            f"muted {self.link.muted}, from {peer}")
        self.resume_timed_mute()
        self.music.on_board()
        if hello.get("saved_log"):
            self.saved_log_task = asyncio.create_task(self.fetch_saved_log())
        try:
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.BINARY:
                    self.mic.append(msg.data)
                elif msg.type == aiohttp.WSMsgType.TEXT:
                    self.on_message(msg.data)
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    log(f"board {self.link.id}: socket error {ws.exception()!r}")
        finally:
            if self.link.ws is ws:
                self.link.ws = None
                conv = self.assistant.conversation
                log(f"board {self.link.id}: disconnected (code {ws.close_code})")
                self.speaker.on_played()
                if conv is not None and conv.state != "over" and getattr(conv, "task", None):
                    log("conversation dropped with the connection", conv)
                    conv.task.cancel()
        return ws

    # ------------------------------------------------------------ HTTP control, for Hermes and for tests

    def authorized(self, request):
        given = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        return secrets.compare_digest(given, self.token)

    async def http_status(self, request):
        if not self.authorized(request):
            return web.json_response({"error": "bad token"}, status=401)
        return web.json_response({"connected": self.link.ws is not None, "id": self.link.id,
                                  "firmware": self.link.firmware, "volume": self.link.volume,
                                  "muted": self.link.muted, "muted_until": self.link.muted_until,
                                  "conversation": not self.assistant.idle(),
                                  "music": self.music.sounding,
                                  "now_playing": await self.music.now_playing(),
                                  "hermes_session": self.assistant.session_id,
                                  "hermes_idle_s": round(time.time() - self.assistant.last_active)})

    async def http_volume(self, request):
        """POST {"value": 0..100} or {"delta": ±n}; answers with the volume the board then reports."""
        if not self.authorized(request):
            return web.json_response({"error": "bad token"}, status=401)
        try:
            body = await request.json()
        except json.JSONDecodeError:
            body = {}
        message = {k: int(body[k]) for k in ("value", "delta") if k in body}
        if len(message) != 1:
            return web.json_response({"error": 'send {"value": 0..100} or {"delta": n}'}, status=400)
        if self.link.ws is None:
            return web.json_response({"error": "no board connected"}, status=503)
        volume = await self.link.set_volume(message)
        if volume is None:
            return web.json_response({"error": "the board did not answer"}, status=504)
        return web.json_response({"volume": volume})

    async def http_mute(self, request):
        """POST {"value": true|false} and optionally {"for": seconds}: mute or unmute the microphone."""
        if not self.authorized(request):
            return web.json_response({"error": "bad token"}, status=401)
        try:
            body = await request.json()
        except json.JSONDecodeError:
            body = {}
        if not isinstance(body, dict) or not isinstance(body.get("value"), bool):
            return web.json_response({"error": 'send {"value": true|false} and optionally {"for": seconds}'},
                                     status=400)
        if self.link.ws is None:
            return web.json_response({"error": "no board connected"}, status=503)
        muted = await self.mute(body["value"], body.get("for"))
        if muted is None:
            return web.json_response({"error": "the board did not answer (firmware without mute?)"}, status=504)
        return web.json_response({"muted": muted, "muted_until": self.link.muted_until})

    async def mute(self, value, seconds=None):
        """Mutes or unmutes the microphone, for `seconds` when given (the bridge's timer); the state the board
        reports back, or None when it does not answer."""
        if self.unmute_task is not None:
            self.unmute_task.cancel()
            self.unmute_task, self.link.muted_until = None, None
        muted = await self.link.set_mute(value)
        if muted and isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and seconds > 0:
            self.link.muted_until = time.time() + seconds
            self.unmute_task = asyncio.create_task(self.unmute_after(seconds))
            log(f"microphone muted for {seconds:.0f} s, until "
                f"{time.strftime('%H:%M:%S', time.localtime(self.link.muted_until))}")
        return muted

    async def unmute_after(self, seconds):
        await asyncio.sleep(seconds)
        self.unmute_task = None
        log("timed mute over: unmuting")
        if await self.link.set_mute(False) is None:
            log("the board did not take the unmute: retrying when it connects again")
            return  # muted_until stays, resume_timed_mute picks it up
        self.link.muted_until = None

    def resume_timed_mute(self):
        """After the board connects: a timed mute still running or run out while it was away is finished here."""
        if not self.link.muted:
            if self.unmute_task is not None:
                self.unmute_task.cancel()
            self.unmute_task, self.link.muted_until = None, None  # unmuted some other way meanwhile
        elif self.link.muted_until is not None and self.unmute_task is None:
            self.unmute_task = asyncio.create_task(self.unmute_after(max(0.0, self.link.muted_until - time.time())))

    async def fetch_saved_log(self):
        """The journal the board saved while it could not reach the bridge: into our log, then off the board."""
        output = await self.link.console("log saved")
        if output is None:
            return
        for line in output.splitlines():
            if line and line != "ok":
                log(f"board saved log: {line}")
        await self.link.console("log saved clear")

    async def http_console(self, request):
        """POST {"line": "…"}: runs it on the board's console; answers with what it printed and whether it was ok."""
        if not self.authorized(request):
            return web.json_response({"error": "bad token"}, status=401)
        try:
            body = await request.json()
        except json.JSONDecodeError:
            body = {}
        line = str(body.get("line", "")).strip() if isinstance(body, dict) else ""
        if not line or len(line) > 120 or "\n" in line:
            return web.json_response({"error": 'send {"line": "…"}, one line up to 120 characters'}, status=400)
        if self.link.ws is None:
            return web.json_response({"error": "no board connected"}, status=503)
        output = await self.link.console(line, timeout=70 if line.startswith(("top", "ota")) else 15)
        if output is None:
            return web.json_response({"error": "the board did not answer (firmware without the console?)"},
                                     status=504)
        last = output.strip().splitlines()[-1] if output.strip() else ""
        return web.json_response({"output": output, "ok": not last.startswith("error") and
                                  not last.startswith("unknown command")})

    async def http_wake_clip(self, request):
        """POST from the board, the body the wake word's last 3 s of audio: kept in the wake log."""
        if not self.authorized(request):
            return web.json_response({"error": "bad token"}, status=401)
        received = time.monotonic()
        pcm = await request.read()
        if self.wakelog is None and not self.args.wake_check:
            return web.json_response({"error": "the wake log and the wake check are off"}, status=409)
        if not pcm or len(pcm) % 2 or len(pcm) > 10 * 2 * STT_RATE:
            return web.json_response({"error": "expected up to 10 s of 16 kHz PCM16"}, status=400)
        try:
            score = float(request.headers.get("X-Keryx-Score", ""))
        except ValueError:
            score = None
        wake_id = await asyncio.to_thread(self.wakelog.save, pcm, score) if self.wakelog is not None else None
        log(f"board → wake clip {wake_id or '(not kept)'}, score {score}, {len(pcm) / 2 / STT_RATE:.1f} s",
            None if self.assistant.idle() else self.assistant.conversation)
        # the conversation this wake started, fixed now: the running one if it began within 3 s; with none
        # running, the clip came before its wake message, and its conversation is the next one to start
        conv = None if self.assistant.idle() else self.assistant.conversation
        target = conv if conv is not None and received - conv.start < 3 else None
        following = self.assistant.conversations + 1 if conv is None else None
        if self.assistant.voiceid:
            self.spawn(self.voice_wake(pcm, received, target, following))
        if self.args.wake_check:
            self.spawn(self.check_wake(pcm, wake_id, received, target, following))
        return web.json_response({"id": wake_id})

    def spawn(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.wake_checks.add(task)
        task.add_done_callback(self.wake_checks.discard)

    def wake_conversation(self, received, target, following):
        """The conversation started by the wake whose clip came at `received`: target, or else the one numbered
        `following` if it began within 3 s of the clip."""
        if target is not None or following is None:
            return target
        latest = self.assistant.conversation
        if latest is not None and latest.number == following and abs(latest.start - received) < 3:
            return latest
        return None

    async def voice_wake(self, pcm, received, target, following):
        """Gives the wake clip to the conversation its wake started, when that one wants it (live mode: voice ID of
        the wake phrase). The clip can be here before the wake message: its conversation gets a second to start."""
        for _ in range(50):
            conv = self.wake_conversation(received, target, following)
            if conv is not None:
                if hasattr(conv, "hear_wake") and conv.state != "over":
                    conv.hear_wake(pcm)
                return
            await asyncio.sleep(0.02)

    async def check_wake(self, pcm, wake_id, received, target, following):
        """The second opinion (wakecheck.py): xAI transcribes the clip twice, as it is and with the microphone's
        moment after it, where the end of "Keryx" is. With the wake phrase in neither, the conversation this wake
        started (target, or else the one numbered `following` if it began within 3 s of the clip) ends as on a stop
        phrase. Never another one, and any failure leaves the conversation alone."""
        t0 = time.monotonic()
        alone = asyncio.create_task(self.wake_transcript(pcm))
        tail = await self.wake_tail(received)
        asked = [await alone] + ([await self.wake_transcript(pcm + tail)] if tail else [])
        texts = [text for text in asked if text is not None]
        # one of the two is enough: xAI loses the cut-off name in one, and the wake phrase behind speech in the other
        heard, text = next(((why, text) for text in texts if (why := stands(text))), (None, texts[-1] if texts else ""))
        if heard is None and len(texts) < len(asked):
            # each of the two finds what the other loses: with one missing there is not enough to end a conversation
            if texts:
                log(f"wake check: xAI heard {texts[0]!r} and one transcript did not come: the wake stands")
            return
        conv = self.wake_conversation(received, target, following)
        ours = conv is not None and conv.state != "over" and not getattr(conv, "wake_checked", False)
        both = f"{texts[0]!r} in the clip" + (f" and {texts[1]!r} with the {len(tail) / 2 / STT_RATE:.1f} s after it"
                                               if len(texts) > 1 else "")
        log(f"wake check: xAI heard {both}, in {(time.monotonic() - t0) * 1000:.0f} ms: "
            f"{heard or 'no wake phrase, a false wake'}", conv if ours else None)
        if wake_id is not None:
            try:
                await asyncio.to_thread(self.wakelog.annotate, wake_id, stt=text, guess="true" if heard else "false")
            except (OSError, ValueError) as e:
                log(f"wake check: cannot note it in {wake_id}: {e}")
        if ours:
            conv.wake_checked = True
            if not heard:
                conv.end(f"false wake: xAI heard {text!r} in its clip")

    async def wake_transcript(self, pcm):
        """xAI's transcript of a wake clip, or None when it does not come: then the wake stands."""
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(STT_RATE)
            w.writeframes(pcm)
        try:
            return await transcribe(self.assistant.session, self.assistant.xai, buf.getvalue(), self.keyterms,
                                    self.args.wake_check_timeout)
        except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError, ValueError) as e:
            log(f"wake check: no transcript ({e!r}), the wake stands")
            return None

    async def wake_tail(self, received):
        """The microphone's TAIL seconds right after the wake whose clip came at `received`: the clip ends when the
        wake word fires, before the end of "Keryx". Empty when that wake's message or its audio does not come within
        half a second (the clip can be here first)."""
        want = int(TAIL * self.mic.rate)
        for _ in range(25):
            at = self.wake_at
            if at is not None and abs(at[0] - received) < 3 and self.mic.frames >= at[1] + want:
                return self.mic.slice(at[1], at[1] + want).tobytes()
            await asyncio.sleep(0.02)
        return b""

    async def http_wakes(self, request):
        """GET ?count=N: the latest wakes in the wake log, newest first."""
        if not self.authorized(request):
            return web.json_response({"error": "bad token"}, status=401)
        if self.wakelog is None:
            return web.json_response({"error": "the wake log is off (--no-wakes)"}, status=409)
        try:
            count = max(1, min(100, int(request.query.get("count", "10"))))
        except ValueError:
            return web.json_response({"error": "count is a number"}, status=400)
        return web.json_response(await asyncio.to_thread(self.wakelog.recent, count))

    async def http_wake_label(self, request):
        """POST {"label": "false"|"true"|null, "id": …}: labels a wake in the wake log, the latest without an id."""
        if not self.authorized(request):
            return web.json_response({"error": "bad token"}, status=401)
        try:
            body = await request.json()
        except json.JSONDecodeError:
            body = None
        if not isinstance(body, dict) or body.get("label") not in LABELS or \
                not isinstance(body.get("id", ""), str):
            return web.json_response({"error": 'send {"label": "false"|"true"|null, "id": "…"}'}, status=400)
        if self.wakelog is None:
            return web.json_response({"error": "the wake log is off (--no-wakes)"}, status=409)
        wake = await asyncio.to_thread(self.wakelog.label, body["label"], body.get("id") or None)
        if wake is None:
            return web.json_response({"error": "no such wake"}, status=404)
        return web.json_response(wake)

    async def http_end(self, request):
        """POST, optionally {"now": true}: ends the conversation, once the answer in progress has been played or at
        once. Answers right away: Hermes calls it in the middle of the answer it waits for."""
        if not self.authorized(request):
            return web.json_response({"error": "bad token"}, status=401)
        try:
            body = await request.json() if request.can_read_body else {}
        except json.JSONDecodeError:
            body = None
        if not isinstance(body, dict) or not isinstance(body.get("now", False), bool):
            return web.json_response({"error": 'send nothing, or {"now": true|false}'}, status=400)
        when = self.assistant.end_conversation(now=body.get("now", False))
        log(f"end command: {when or 'no conversation'}")
        return web.json_response({"conversation": when is not None, "ends": when})

    async def http_say(self, request):
        """POST {"text": "…"}: says it on the board; answers once the board has played it."""
        if not self.authorized(request):
            return web.json_response({"error": "bad token"}, status=401)
        try:
            body = await request.json()
        except json.JSONDecodeError:
            body = {}
        text = str(body.get("text", "")).strip() if isinstance(body, dict) else ""
        volume = body.get("volume") if isinstance(body, dict) else None
        delta = body.get("volume_delta") if isinstance(body, dict) else None

        def number(v, low, high):
            return v is None or (isinstance(v, int) and not isinstance(v, bool) and low <= v <= high)

        if (not text or len(text) > 2000 or not number(volume, 0, 100) or not number(delta, -100, 100) or
                (volume is not None and delta is not None)):
            return web.json_response({"error": 'send {"text": "…"}, up to 2000 characters, and optionally '
                                      '{"volume": 0..100} or {"volume_delta": ±n}'}, status=400)
        if self.link.ws is None:
            return web.json_response({"error": "no board connected"}, status=503)
        if delta is not None and self.link.volume is not None:
            volume = max(0, min(100, self.link.volume + delta))
        try:
            seconds = await asyncio.wait_for(self.say(text, volume), 180)
        except (RuntimeError, aiohttp.ClientError, asyncio.TimeoutError) as e:
            log(f"say: failed: {e!r}")
            return web.json_response({"error": f"could not say it: {e}"}, status=502)
        return web.json_response({"said_s": round(seconds, 1)})

    async def say(self, text, volume=None, from_agent=False):
        """Speaks text on the board outside the conversation's own answers; returns seconds of speech.

        `volume` (0..100, the board's scale) says it at that volume instead of the board's: below the board's volume
        the bridge turns the speech down itself, so the board's volume and its ring stay as they are; above it the
        board's volume goes up for the phrase and back afterwards. `from_agent`: a message of the ntfy topic
        (announce.py), which Hermes is told is not the user's or its own."""
        async with self.say_lock:
            for _ in range(600):  # let an answer in progress finish first, up to 2 minutes
                conv = None if self.assistant.idle() else self.assistant.conversation
                if self.speaker.started is None and not (conv and conv.answering):
                    break
                await asyncio.sleep(0.2)
            conv = None if self.assistant.idle() else self.assistant.conversation
            if conv is not None:
                conv.keryx_said(untagged(text))  # so that the microphone hearing it is not taken for the user
            gain, restore = 1.0, None
            if volume is not None:
                current = self.link.volume
                if current is not None and volume <= current:
                    gain = 0.0 if volume == 0 else 10 ** ((volume - current) * 0.5 / 20)  # 0.5 dB a step
                elif await self.link.set_volume({"value": volume}) is not None:
                    restore = current
            log(f"say: {text!r}" + (f" at volume {volume}" if volume is not None else ""), conv)
            try:
                args = self.assistant.args
                url = (f"wss://api.x.ai/v1/tts?language=auto&voice={args.voice}&codec=pcm"
                       f"&sample_rate={self.speaker.rate}")
                audio = 0
                self.speaker.first_sound = None
                async with self.assistant.session.ws_connect(url, headers=self.assistant.xai) as tts:
                    await tts.send_str(json.dumps({"type": "text.delta", "delta": speakable(text)}))
                    await tts.send_str(json.dumps({"type": "text.done"}))
                    async for msg in tts:
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            raise RuntimeError(f"TTS socket ended ({msg.type.name})")
                        event = json.loads(msg.data)
                        if event["type"] == "audio.delta":
                            pcm = base64.b64decode(event["delta"])
                            audio += len(pcm)
                            await self.speaker.feed(apply_gain(pcm, gain))
                        elif event["type"] == "audio.done":
                            break
                        elif event["type"] == "error":
                            raise RuntimeError(f"TTS: {event.get('message')}")
                await self.speaker.end()
                await self.speaker.drain()
            finally:
                if restore is not None:
                    await self.link.set_volume({"value": restore})
            # Hermes hears about it with the next request: a follow-up like "what did you say?" then has its answer
            self.assistant.said_on_own(text, from_agent)
            log(f"say: done, {audio / 2 / self.speaker.rate:.1f} s", conv)
            return audio / 2 / self.speaker.rate

    def on_message(self, data):
        try:
            message = json.loads(data)
        except json.JSONDecodeError:
            log(f"board → not JSON: {data[:200]!r}")
            return
        kind = message.get("type")
        conv = None if self.assistant.idle() else self.assistant.conversation
        if kind == "wake":
            preroll = int(message.get("preroll_ms", 0))
            log(f"board → wake score {message.get('score')}, preroll {preroll} ms", conv)
            # the preroll frames follow this message: the wake itself is where they end
            frame = self.mic.frames + preroll * self.mic.rate // 1000
            self.wake_at = (time.monotonic(), frame)
            self.assistant.on_wake(message.get("score", "?"), frame)
        elif kind == "played":
            log("board → played", conv)
            self.speaker.on_played()
        elif kind == "volume":
            self.link.volume = message.get("value")
            self.link.volume_changed.set()
            log(f"board → volume {self.link.volume}", conv)
        elif kind == "mute":
            self.link.muted = bool(message.get("value"))
            self.link.mute_changed.set()
            log(f"board → mute {self.link.muted}", conv)
            if not self.link.muted and self.unmute_task is not None:
                self.unmute_task.cancel()  # unmuted some other way: the timer has nothing left to do
                self.unmute_task, self.link.muted_until = None, None
            if self.link.muted and conv is not None and getattr(conv, "task", None):
                log("microphone muted: conversation ended", conv)
                conv.task.cancel()
        elif kind == "console":
            output = str(message.get("output", ""))
            log(f"board → console: {output.strip().splitlines()[-1] if output.strip() else '(nothing)'}", conv)
            self.link.on_console(message.get("id"), output)
        elif kind == "music":
            self.music.on_report(message)
        elif kind == "stop":
            if conv is not None and getattr(conv, "task", None):
                log("board → stop button: conversation ended", conv)
                conv.ending = "the stop button"
                conv.task.cancel()
            else:
                log("board → stop button, no conversation")
        else:
            log(f"board → {json.dumps(message, ensure_ascii=False)[:200]}", conv)


def add_server_arguments(parser):
    parser.add_argument("--host", default=env("KERYX_BRIDGE_HOST", "0.0.0.0"),
                        help="address to listen on (default KERYX_BRIDGE_HOST, else 0.0.0.0)")
    parser.add_argument("--port", type=int, default=int(env("KERYX_BRIDGE_PORT", "8765")),
                        help="port (default KERYX_BRIDGE_PORT, else 8765)")
    parser.add_argument("--path", default="/keryx", help="WebSocket path (default /keryx)")
    parser.add_argument("--wakes", type=pathlib.Path,
                        default=pathlib.Path(env("KERYX_WAKES", "~/.local/share/keryx/wakes")).expanduser(),
                        help="where the board's clip of every wake word goes (16 kHz WAV and JSON, a folder a day), "
                             "for training it (default KERYX_WAKES, else ~/.local/share/keryx/wakes)")
    parser.add_argument("--no-wakes", dest="wakes", action="store_const", const=None, help="keep no wake clips")
    parser.add_argument("--no-wake-check", dest="wake_check", action="store_false",
                        default=env("KERYX_WAKE_CHECK", "on").lower() not in ("0", "off", "no", "false"),
                        help="do not have xAI transcribe each wake clip and end a conversation started without the "
                             "wake phrase in it (default KERYX_WAKE_CHECK, else on)")
    parser.add_argument("--wake-keyterms", default=env("KERYX_WAKE_KEYTERMS", DEFAULT_KEYTERMS),
                        help="the wake check's key terms for xAI, comma-separated "
                             f"(default KERYX_WAKE_KEYTERMS, else {DEFAULT_KEYTERMS})")
    parser.add_argument("--wake-check-timeout", type=float, default=2.0,
                        help="seconds the wake check waits for xAI; later, the wake stands (default 2)")
    parser.add_argument("--tts-rate", type=int, default=24000, choices=[16000, 24000],
                        help="sample rate of the answer sent to the board (default 24000, xAI's own)")


async def serve(args):
    async with aiohttp.ClientSession() as session:
        bridge = Bridge(args, session)
        await bridge.assistant.connect(wait=True)
        app = web.Application()
        app.router.add_get(args.path, bridge.handle)
        app.router.add_get(args.path + "/status", bridge.http_status)
        app.router.add_post(args.path + "/volume", bridge.http_volume)
        app.router.add_post(args.path + "/say", bridge.http_say)
        app.router.add_post(args.path + "/mute", bridge.http_mute)
        app.router.add_post(args.path + "/console", bridge.http_console)
        app.router.add_post(args.path + "/end", bridge.http_end)
        app.router.add_post(args.path + "/wake-clip", bridge.http_wake_clip)
        app.router.add_get(args.path + "/wakes", bridge.http_wakes)
        app.router.add_post(args.path + "/wake-label", bridge.http_wake_label)
        app.router.add_get(args.path + "/music", bridge.music.http_stream)
        app.router.add_get(args.path + "/music-settings", bridge.music.http_settings)
        app.router.add_post(args.path + "/music-settings", bridge.music.http_settings)
        app.router.add_post(args.path + "/music-control", bridge.music.http_control)
        app.router.add_get(args.path + "/music-queue", bridge.music.http_queue)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, args.host, args.port).start()
        log(f"ready: ws://{args.host}:{args.port}{args.path}, waiting for the board. Ctrl-C stops.")
        if args.live:
            servers.refresh(session)  # so that the log tells at once which of them answer
        announcer = asyncio.create_task(Announcer(bridge, session).run())
        music = asyncio.create_task(bridge.music.run())
        try:
            await bridge.assistant.heartbeat(bridge.status)
        finally:
            announcer.cancel()
            music.cancel()
            await runner.cleanup()
