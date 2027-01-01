"""A Keryx board on USB as a board of the bridge: protocol v1 over a WebSocket, with the board's USB sound card and
serial console standing in for its Wi-Fi link.

For bringing up a speaker with one cable, before its Wi-Fi and the bridge's host are set up. The wake word fires on
the board (a `wake score=…` line on its serial console; Enter with --enter), the ASR beam of its sound card goes to
the bridge at 16 kHz, and the answer plays through the board, so that the XVF3800 cancels it as echo (--speaker mac
plays it on the Mac instead). The bridge holds the conversation, as for a board on Wi-Fi; volume, mute, the board's
sounds and console lines go through the serial console.

    cd bridge && .venv/bin/keryx-bridge run --port 8799              a bridge on this computer, or anywhere
    cd tools && .venv/bin/python usb_board.py ws://127.0.0.1:8799/keryx

A bridge knows one board, the one that connected last: give the stand a bridge of its own, not the one a speaker on
Wi-Fi talks to. The token is the bridge's KERYX_BRIDGE_TOKEN, found where the bridge finds its settings ($KERYX_CONFIG,
~/.config/keryx/bridge.env, the checkout's .env).
"""

import argparse
import asyncio
import errno
import json
import pathlib
import re
import sys
import threading
import time

import aiohttp
import numpy as np
import serial
import sounddevice as sd

from listen import RATE, Ring, find_card, find_console

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "bridge"))
from keryx_bridge.voice import env  # noqa: E402

UP_RATE = 16000  # what the bridge hears
CHUNK = RATE // 50  # 20 ms of the 48 kHz card: one frame up
CHANNELS = {"l": 0, "r": 1}  # of the card: the processed beam, and the ASR beam the wake word listens to
PREROLL_MS = 500  # sent from before the wake, so that the start of the request is not lost to the detection
CLIP_S = 3  # a wake clip: what the wake word heard in its last 3 s
STREAM_MAX_S = 120  # a stream nobody stops ends here
PRIME_MS = 150  # queued before an answer starts playing
FADE = RATE // 100  # 10 ms, on play_stop
RETRY_S = 2  # between attempts to reach the bridge
SOUNDS = ("wake", "thinking", "stop", "end")
# The console lines the bridge may run: the firmware's own list for the console over Wi-Fi (REMOTE_COMMANDS in
# firmware/keryx/main/main.c), which leaves out what can lock the board out, brick it or break the echo cancellation
# (set, erase, reboot, bootloader, loop, xvf set, …), less `ota`: an update restarts the board under this tool.
REMOTE_COMMANDS = ("status", "config", "volume", "mute", "wake", "sound", "ring", "top", "log", "xvf get", "i2c scan",
                   "i2c read", "net check", "stt channel")
ANSI = re.compile(r"\x1b\[[0-9;]*m")
LOG_LINE = re.compile(r"[EWIDV] \(\d+\) ")  # the firmware's log and its 5 s report, between the lines of an answer
WAKE = re.compile(r"wake score=([0-9.]+)")
VOLUME = re.compile(r"^(?:ok volume |volume=)(\d+)\b", re.M)  # the answer to `volume`, or a line of `status`
MUTED = re.compile(r"^(?:ok |volume=\d+ )muted=([01])$", re.M)  # the answer to `mute`, or the same line of `status`


class Stop(Exception):
    """What this tool cannot go on after, with the reason for the user."""


def log(text):
    """One line per event, with the wall clock as the bridge's log has it: the two read side by side."""
    now = time.time()
    print(time.strftime("%H:%M:%S", time.localtime(now)) + f".{int(now % 1 * 1000):03d}  {text}", flush=True)


def dbfs(pcm):
    if len(pcm) == 0:
        return float("-inf")
    return 20 * np.log10(np.sqrt(np.mean(pcm.astype(np.float64) ** 2)) / 32768 + 1e-9)


class Decimator:
    """48 → 16 kHz: windowed-sinc low-pass at 7.2 kHz, then every third sample; keeps state between chunks."""

    def __init__(self, taps=96):
        n = np.arange(taps) - (taps - 1) / 2
        cutoff = 7200 / RATE
        h = 2 * cutoff * np.sinc(2 * cutoff * n) * np.kaiser(taps, 8.0)
        self.h = h / h.sum()
        self.history = np.zeros(taps - 1)

    def __call__(self, pcm):
        assert len(pcm) % 3 == 0
        x = np.concatenate([self.history, pcm.astype(np.float64)])
        self.history = x[-(len(self.h) - 1):]
        y = np.convolve(x, self.h, "valid")[::3]
        return np.clip(np.round(y), -32768, 32767).astype(np.int16)


class Upsampler:
    """16 or 24 kHz → 48 kHz, as the firmware brings an answer to the codec's rate (keryx_link.c): zeros between the
    samples, then a windowed-sinc low-pass just under the source's Nyquist; keeps state between chunks."""

    def __init__(self, rate, taps_per_phase=24):
        self.factor = RATE // rate
        taps = self.factor * taps_per_phase
        n = np.arange(taps) - (taps - 1) / 2
        cutoff = 0.45 / self.factor
        h = 2 * cutoff * np.sinc(2 * cutoff * n) * np.blackman(taps)
        self.h = h / h.sum() * self.factor
        self.history = np.zeros(taps - 1)

    def __call__(self, pcm):
        if len(pcm) == 0:
            return np.zeros(0, np.int16)
        x = np.zeros(len(self.history) + len(pcm) * self.factor)
        x[:len(self.history)] = self.history
        x[len(self.history)::self.factor] = pcm
        self.history = x[-(len(self.h) - 1):]
        return np.clip(np.round(np.convolve(x, self.h, "valid")), -32768, 32767).astype(np.int16)


class Player:
    """An answer on its way to the loudspeaker, played as the firmware plays it: 48 kHz mono PCM16 queued from
    asyncio and taken by the PortAudio callback, which starts once PRIME_MS are queued (or the answer has ended), as
    the pieces come in bursts, and waits for as much again after running dry in the middle of an answer."""

    def __init__(self):
        self.buffer = bytearray()
        self.lock = threading.Lock()
        self.open = False  # from play_start until the last of the answer has been taken
        self.ending = False  # play_end came: finish what is queued
        self.stopped = False  # play_stop came: only the fade is left
        self.active = False  # primed and playing
        self.done_at = None  # when the callback took the last of an answer: `played` is due one latency later
        self.latency = 0.0  # of the output stream, set by whoever opens it
        self.played = 0  # frames of the answer taken so far
        self.underruns = 0  # times an answer ran dry because the bridge's audio came late
        self.late = 0  # PortAudio callbacks that came too late: holes made on this computer

    def start(self):
        """play_start: a new answer, or more of the one that is open (a stop still fading goes on to its end)."""
        with self.lock:
            if not self.open:
                self.buffer.clear()
                self.played = self.underruns = self.late = 0
            self.open, self.ending = True, self.stopped

    def feed(self, pcm):
        with self.lock:
            if self.open and not self.stopped:  # not audio outside play_start .. play_end
                self.buffer += pcm

    def end(self):
        with self.lock:
            self.ending = self.open

    def stop(self):
        """play_stop, or the bridge went away: what is playing fades out over 10 ms and the rest is dropped, as a cut
        is a click the XVF3800 does not cancel. False when no answer was open."""
        with self.lock:
            if not self.open:
                return False
            last = np.frombuffer(bytes(self.buffer[:FADE * 2] if self.active else b""), np.int16)
            self.buffer[:] = (last * np.linspace(1, 0, len(last), endpoint=False)).astype(np.int16).tobytes()
            self.ending = self.stopped = True
            return True

    def fill(self, outdata, frames, status=None):
        """The output half of the PortAudio callback."""
        if status is not None and status.output_underflow:
            self.late += 1
        chunk = b""
        with self.lock:
            if self.open and not self.active and (len(self.buffer) >= PRIME_MS * RATE // 1000 * 2 or self.ending):
                self.active = True
            if self.active:
                chunk = bytes(self.buffer[:frames * 2])
                del self.buffer[:frames * 2]
                self.played += len(chunk) // 2
                if len(chunk) < frames * 2:
                    self.active = False
                    if self.ending:  # all played
                        self.open = self.ending = self.stopped = False
                        self.done_at = time.monotonic()
                    else:
                        self.underruns += 1
        n = len(chunk) // 2
        outdata[:n] = np.frombuffer(chunk, np.int16)[:, None]
        outdata[n:] = 0


def speaker_device(name):
    if name == "mac":
        return None
    for index, device in enumerate(sd.query_devices()):
        if name.lower() in device["name"].lower() and device["max_output_channels"] > 0:
            return index
    raise SystemExit(f"no output device matching {name!r}")


def open_audio(speaker, latency, ring, player):
    """Opens the sound devices, the only place that does: the board's card into `ring`, `player` into the speaker.
    Returns the running streams, which must be kept."""
    card = find_card()
    out = speaker_device(speaker)
    if out == card:
        # CoreAudio refuses a second stream on the same USB device (err -50), so the board's microphone and speaker
        # share one full-duplex stream
        def callback(indata, outdata, frames, time_info, status):
            ring.callback(indata, frames, time_info, status)
            player.fill(outdata, frames, status)

        streams = [sd.Stream(device=(card, card), samplerate=RATE, channels=2, dtype="int16", latency=latency,
                             callback=callback)]
        player.latency = streams[0].latency[1]
    else:
        channels = min(2, sd.query_devices(out, "output")["max_output_channels"])
        streams = [sd.InputStream(device=card, samplerate=RATE, channels=2, dtype="int16", latency="low",
                                  callback=ring.callback),
                   sd.OutputStream(device=out, samplerate=RATE, channels=channels, dtype="int16", latency=latency,
                                   callback=lambda outdata, frames, t, status: player.fill(outdata, frames, status))]
        player.latency = streams[1].latency
    for stream in streams:
        stream.start()
    log(f"mic: {sd.query_devices(card)['name']}, {RATE} Hz stereo (the processed beam, the ASR beam)")
    log(f"speaker: {sd.query_devices(out, 'output')['name']}, output latency {player.latency * 1000:.0f} ms"
        + (", one duplex stream with the mic" if out == card else ""))
    return streams


def open_console(port):
    """Opens the board's serial port, the only place that does. Exclusively (an advisory lock, as esptool takes):
    two processes on one port take each other's lines."""
    return serial.Serial(port, timeout=0.5, write_timeout=1, exclusive=True)


class Console:
    """The board's serial console. A thread reads it and hands every line to the event loop, with the sound card's
    frame count at that moment (where a wake is in the audio); commands are written one at a time, each waiting for
    the `ok` or `error` line that ends its answer."""

    def __init__(self, loop, clock, on_line, on_open, echo):
        self.loop = loop
        self.clock = clock
        self.on_line = on_line
        self.on_open = on_open
        self.echo = echo
        self.port = None
        self.lock = asyncio.Lock()
        self.answer = None  # (future, lines so far) of the command waiting for its answer

    def watch(self):
        """The serial thread: opens the port whenever the board is there, and reads it until it goes away."""
        said = None
        while True:
            name = find_console()
            try:
                if name is None:
                    raise serial.SerialException("no Keryx board's serial port on USB")
                port = open_console(name)
            except (serial.SerialException, OSError) as e:
                why = str(e)
                if e.errno == errno.EBUSY or "lock" in why:
                    why = (f"{name} is busy: only one process can hold the board's serial port (stop the monitor, a "
                           "flash in progress or another copy of this tool)")
                if why != said:  # once, not every second
                    said = why
                    log(f"console: {why}; waiting for it")
                time.sleep(1)
                continue
            said = None
            try:
                with port:
                    self.port = port
                    log(f"console: {name}")
                    self.loop.call_soon_threadsafe(self.on_open)
                    while True:
                        line = ANSI.sub("", port.readline().decode(errors="replace")).strip()
                        if line:
                            self.loop.call_soon_threadsafe(self.line, line, self.clock())
            except (serial.SerialException, OSError) as e:
                log(f"console gone ({e}), waiting for it")
            except RuntimeError:
                return  # the event loop is closed: the tool is stopping
            finally:
                self.port = None
            time.sleep(1)

    def line(self, line, frame):
        if self.echo:
            log(f"console: {line}")
        if self.answer is not None and not LOG_LINE.match(line):
            future, lines = self.answer
            lines.append(line)
            if line.split(" ", 1)[0] in ("ok", "error") or line.startswith("unknown command"):
                self.answer = None
                if not future.done():
                    future.set_result("\n".join(lines) + "\n")
        self.on_line(line, frame)

    async def command(self, line, timeout=3.0):
        """Runs a line on the console; returns what it printed, its `ok` or `error` line last, or None when there is
        no console or no answer."""
        async with self.lock:
            port, lines = self.port, []
            if port is None:
                log(f"console ← {line}: no console, not sent")
                return None
            future = self.loop.create_future()
            self.answer = (future, lines)
            try:
                port.write((line + "\n").encode())
                output = await asyncio.wait_for(future, timeout)
                log(f"console ← {line} → {lines[-1]}")
                return output
            except asyncio.TimeoutError:
                log(f"console ← {line}: no `ok` or `error` within {timeout:g} s")
                return "\n".join(lines) + "\n" if lines else None
            except (serial.SerialException, OSError) as e:
                log(f"console ← {line}: not sent ({e})")
                return None
            finally:
                self.answer = None


class Board:
    """Protocol v1 as the firmware speaks it (firmware/README.md, "Bridge protocol v1"; keryx_link.c), less the music
    channel: the bridge cannot tell this from a board on Wi-Fi."""

    def __init__(self, args, token, ring, player, session):
        self.args = args
        self.token = token
        self.ring = ring
        self.player = player
        self.session = session
        self.console = None  # set once there is a loop to make it in
        self.channel = CHANNELS[args.stt_channel]
        self.ws = None  # the bridge's WebSocket, from its `ready` until it goes away
        self.known = asyncio.Event()  # the console has told who the board is: the hello needs it
        self.id = self.firmware = self.volume = self.muted = None
        self.volume_lock = asyncio.Lock()  # a change by a step reads the volume and then sets it: one at a time
        self.told = {}  # what the bridge was last told of "volume" and "mute"
        self.streaming = False
        self.sent = 0  # frames of the card sent so far, or left behind
        self.stream_started = 0.0
        self.frames_up = 0
        self.decimate = None
        self.clip_busy = False
        self.upsample = None
        self.rate = 0
        self.carry = b""  # half a sample, when a piece of an answer ends in the middle of one
        self.received = 0  # samples of the answer in progress
        self.tasks = set()  # running, so that they are not collected

    def spawn(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def send(self, message):
        ws = self.ws
        if ws is None or ws.closed:
            return False
        try:
            await ws.send_str(json.dumps(message))
        except (ConnectionError, aiohttp.ClientError):
            return False
        return True

    def oldest(self):
        """The first frame of the card still in the ring."""
        return max(0, self.ring.frames - len(self.ring.data) + CHUNK)

    # ------------------------------------------------------------ the bridge

    async def link(self):
        """Keeps a connection to the bridge as the board does: hello, its messages until it goes away, and again."""
        await self.known.wait()
        said = None
        while True:
            try:
                async with self.session.ws_connect(self.args.url, heartbeat=10) as ws:
                    hello = {"type": "hello", "id": self.args.id or f"{self.id}-usb", "token": self.token,
                             "firmware": f"{self.firmware} over USB", "volume": self.volume, "muted": self.muted}
                    await ws.send_str(json.dumps(hello))
                    answer = await ws.receive(timeout=10)
                    if answer.type == aiohttp.WSMsgType.TEXT and json.loads(answer.data).get("type") == "ready":
                        self.ws, self.told, said = ws, {"volume": self.volume, "mute": self.muted}, None
                        log(f"bridge ready at {self.args.url}: hello as {hello['id']}, volume {self.volume}, "
                            f"muted {self.muted}")
                        try:
                            await self.receive(ws)
                        finally:
                            self.ws = None
                            self.streaming = False
                            self.player.stop()
                    code = ws.close_code
                if code == 4001:
                    raise Stop(f"the bridge at {self.args.url} rejected the token: KERYX_BRIDGE_TOKEN here must be "
                               "the bridge's")
                if code == 4000:
                    # not again: the two would take the bridge from each other every RETRY_S
                    raise Stop("another board took this bridge's place: a bridge knows one board. Give this stand a "
                               "bridge of its own (another --port)")
                log(f"bridge gone (code {code}), trying again every {RETRY_S} s")
            except (aiohttp.ClientError, OSError, asyncio.TimeoutError, json.JSONDecodeError) as e:
                why = str(e) or type(e).__name__
                if why != said:  # once for each way of being away
                    said = why
                    log(f"no bridge at {self.args.url} ({why}), trying every {RETRY_S} s")
            await asyncio.sleep(RETRY_S)

    async def receive(self, ws):
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.BINARY:
                self.play(msg.data)
            elif msg.type == aiohttp.WSMsgType.TEXT:
                try:
                    message = json.loads(msg.data)
                except json.JSONDecodeError:
                    message = None
                if isinstance(message, dict):
                    self.on_message(message)
                else:
                    log(f"bridge → something unexpected: {msg.data[:80]!r}")

    def on_message(self, message):
        kind = message.get("type")
        if kind == "listen_stop":
            if self.streaming:
                log(f"bridge → listen_stop: the stream ends after {self.frames_up} frames "
                    f"({self.frames_up / 50:.1f} s)")
            self.streaming = False
        elif kind == "sound":
            if message.get("name") in SOUNDS:
                self.spawn(self.console.command(f"sound {message['name']}"))
        elif kind == "play_start":
            self.play_start(message.get("rate"))
        elif kind == "play_end":
            log(f"bridge → play_end after {self.received / (self.rate or 1):.1f} s of audio")
            self.player.end()
        elif kind == "play_stop":
            if self.player.stop():
                log("bridge → play_stop: the answer is cut")
        elif kind == "volume":
            self.spawn(self.set_volume(message))
        elif kind == "mute":
            self.spawn(self.set_mute(message))
        elif kind == "console":
            self.spawn(self.run_console(message.get("id"), str(message.get("line", ""))))
        else:
            log(f"bridge → {kind}: not known to a board on USB")

    # ------------------------------------------------------------ the microphone

    def on_line(self, line, frame):
        """A line of the board's console, whether or not a command asked for it; `frame` is where the sound card
        was when it came."""
        if found := WAKE.match(line):
            # the wake word, or the console's `wake` standing in for it: that one comes without a clip
            self.spawn(self.wake(float(found[1]), frame, detected="(console)" not in line))
        elif line.startswith("button:"):
            # the knob's short press: the board ends a conversation it knows of, and otherwise wakes. Here only we
            # know of the conversation
            if self.streaming or self.player.open:
                self.spawn(self.stop())
            elif line == "button: wake":
                self.spawn(self.wake(1.0, frame, detected=False))
        elif line in ("microphone muted", "microphone on"):
            self.on_mute(line.endswith("muted"))  # any change, the knob's long press too

    def on_enter(self):
        self.spawn(self.console.command("wake"))  # the board's own stand-in, with its chime; comes back as a line

    async def wake(self, score, frame, detected):
        """The wake word fired at `frame` of the card: tells the bridge and starts the stream PREROLL_MS before it. A
        wake during a stream only tells. A detection also posts its clip."""
        if self.ws is None:
            log(f"wake score {score}: no bridge, not sent")
            return
        fresh = not self.streaming
        start = max(frame - PREROLL_MS * RATE // 1000, self.oldest())
        preroll = (frame - start) * 1000 // RATE if fresh else 0
        if not await self.send({"type": "wake", "score": score, "preroll_ms": preroll}):
            return
        log(f"bridge ← wake score {score}, preroll {preroll} ms")
        if fresh:
            self.decimate, self.sent = Decimator(), start
            self.stream_started, self.frames_up = time.monotonic(), 0
            self.streaming = True
        if detected and not self.clip_busy:
            self.spawn(self.post_clip(score, frame))
        # the knob's turns are not on the console: ask now, for the bridge to know the volume in this conversation
        self.heard(await self.console.command("volume"))

    async def post_clip(self, score, frame):
        """The last CLIP_S seconds the wake word heard (always the ASR beam), ending at the detection, as a POST
        beside the WebSocket: the bridge's wake log, wake check and voice ID start from it. One at a time."""
        self.clip_busy = True
        try:
            start = max(frame - CLIP_S * RATE, self.oldest())
            start += (frame - start) % 3
            if frame - start < RATE // 2:
                return  # this tool has only just started
            pcm = Decimator()(self.ring.slice(start, frame)[:, CHANNELS["r"]]).tobytes()
            headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/octet-stream",
                       "X-Keryx-Score": f"{score:.3f}"}
            async with self.session.post("http" + self.args.url[2:] + "/wake-clip", data=pcm, headers=headers,
                                         timeout=aiohttp.ClientTimeout(total=5)) as resp:
                log(f"bridge ← wake clip, {len(pcm) / 2 / UP_RATE:.1f} s: HTTP {resp.status}"
                    + ("" if resp.status == 200 else f" {(await resp.text())[:100]}"))
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            log(f"wake clip not sent: {type(e).__name__}: {e}")
        finally:
            self.clip_busy = False

    async def stop(self):
        if await self.send({"type": "stop"}):
            log("bridge ← stop (the knob's press)")

    async def send_frames(self):
        """The card's new audio to the bridge: the chosen beam at 16 kHz, 20 ms a frame."""
        behind = self.ring.frames - self.sent
        if behind > len(self.ring.data) - RATE:  # the ring is about to overwrite what is unsent: jump ahead
            skip = (behind - CHUNK) // CHUNK * CHUNK
            self.sent += skip
            log(f"stream fell behind, skipped {skip * 1000 // RATE} ms")
        while self.streaming and self.ring.frames - self.sent >= CHUNK:
            pcm = self.decimate(self.ring.slice(self.sent, self.sent + CHUNK)[:, self.channel])
            self.sent += CHUNK
            try:
                await self.ws.send_bytes(pcm.tobytes())
            except (AttributeError, ConnectionError, aiohttp.ClientError):  # the bridge went away, self.ws with it
                self.streaming = False
                return
            self.frames_up += 1

    async def audio(self):
        """Every 10 ms: the microphone's new frames to the bridge while it listens, and `played` once the last of an
        answer has left the loudspeaker."""
        seen, seen_at = self.ring.frames, time.monotonic()
        while True:
            await asyncio.sleep(0.01)
            now = time.monotonic()
            if self.ring.frames != seen:
                seen, seen_at = self.ring.frames, now
            elif now - seen_at > 2:
                raise Stop("the sound card gives no audio any more (the board unplugged or restarted?): start this "
                           "tool again")
            if self.streaming and now - self.stream_started > STREAM_MAX_S:
                self.streaming = False
                log(f"stream stopped after {STREAM_MAX_S} s without listen_stop")
            if self.streaming:
                await self.send_frames()
            done = self.player.done_at
            if done is not None and now >= done + self.player.latency:
                self.player.done_at = None
                holes = [f"{n} {what}" for n, what in ((self.player.underruns, "times dry waiting for the bridge"),
                                                       (self.player.late, "late callbacks on this computer")) if n]
                if await self.send({"type": "played"}):
                    log(f"bridge ← played, {self.player.played / RATE:.1f} s through the speaker"
                        + (f" ({', '.join(holes)})" if holes else ""))

    # ------------------------------------------------------------ the loudspeaker

    def play_start(self, rate):
        if rate not in (16000, 24000):
            log(f"bridge → play_start: rate {rate} not supported (16000, 24000)")
        elif self.player.open and rate != self.rate:
            log(f"bridge → play_start: rate {rate} while {self.rate} is still playing, ignored")
        else:
            if not self.player.open:
                self.upsample, self.rate, self.carry, self.received = Upsampler(rate), rate, b"", 0
            self.player.start()
            log(f"bridge → play_start {rate} Hz")

    def play(self, data):
        """A piece of the answer, PCM16 mono at the rate of play_start and of any size: to the card's 48 kHz."""
        if not self.player.open:
            return
        data = self.carry + data
        whole = len(data) // 2 * 2
        self.carry = data[whole:]
        pcm = np.frombuffer(data[:whole], np.int16)
        self.received += len(pcm)
        self.player.feed(self.upsample(pcm).tobytes())

    # ------------------------------------------------------------ the board's own controls

    def heard(self, output):
        """The volume and the mute state in what `status`, `volume` or `mute` printed."""
        if found := VOLUME.search(output or ""):
            self.on_volume(int(found[1]))
        if found := MUTED.search(output or ""):
            self.on_mute(found[1] == "1")

    def on_volume(self, value):
        """The board's volume as its console just showed it: the bridge hears of it unless it was told the same."""
        self.volume = value
        if self.ws is not None and self.told.get("volume") != value:
            self.told["volume"] = value
            log(f"bridge ← volume {value}")
            self.spawn(self.send({"type": "volume", "value": value}))

    def on_mute(self, muted):
        """The same for the microphone's mute, which also ends a running stream: muted, the card gives silence."""
        self.muted = muted
        if muted and self.streaming:
            self.streaming = False
            log("microphone muted: the stream ends")
        if self.ws is not None and self.told.get("mute") != muted:
            self.told["mute"] = muted
            log(f"bridge ← mute {muted}")
            self.spawn(self.send({"type": "mute", "value": muted}))

    async def set_volume(self, message):
        """{"type":"volume"} with a value, a delta or neither (a question): the console's answer goes back."""
        async with self.volume_lock:
            line = "volume"
            if "value" in message:
                line = f"volume {max(0, min(100, int(message['value'])))}"
            elif "delta" in message:
                # the console changes the volume only by 10 (`volume up`): ask first, as the knob may have turned it
                now = VOLUME.search(await self.console.command("volume") or "")
                if now is None:
                    return
                line = f"volume {max(0, min(100, int(now[1]) + int(message['delta'])))}"
            self.told.pop("volume", None)  # the bridge asked: it is answered even when nothing changed
            self.heard(await self.console.command(line))

    async def set_mute(self, message):
        """{"type":"mute"} with a value or without (a question)."""
        value = message.get("value")
        line = "mute" if not isinstance(value, bool) else "mute on" if value else "mute off"
        self.told.pop("mute", None)  # as for the volume
        self.heard(await self.console.command(line))

    async def run_console(self, number, line):
        """{"type":"console"}: runs the line if the firmware would run it over Wi-Fi, and sends back what it printed."""
        # the firmware takes a CR as the end of a line too: a second line would be a command nobody checked
        if "\r" in line or "\n" in line or \
                not any(line == allowed or line.startswith(allowed + " ") for allowed in REMOTE_COMMANDS):
            output = "error not allowed from the bridge (only on the serial port itself)\n"
            log(f"bridge → console {line!r}: not allowed")
        else:
            output = await self.console.command(line, timeout=65 if line.startswith("top") else 10)
            if output is None:
                output = "error no answer from the board's console\n"
            elif line.split()[0] in ("status", "volume", "mute"):
                self.heard(output)
        await self.send({"type": "console", "id": number, "output": output})

    def on_console(self):
        self.spawn(self.identify())

    async def identify(self):
        """After the console opens: who the board is, its volume and whether it is muted, from `status`."""
        while self.console.port is not None:
            output = await self.console.command("status")
            found = re.search(r"^id=(\S+) firmware=(\S+)", output or "", re.M)
            self.heard(output)
            if found and self.volume is not None and self.muted is not None:
                self.id, self.firmware = found.groups()
                log(f"board {self.id}, firmware {self.firmware}, volume {self.volume}, muted {self.muted}")
                if re.search(r"^bridge=wss?://", output, re.M):
                    log("the board is paired with a bridge over Wi-Fi as well: when that one is up, the board answers "
                        "a wake there too")
                self.known.set()
                return
            log("console: `status` did not tell the board's id, volume and mute (is it firmware/keryx?), asking again")
            await asyncio.sleep(1)


def watch_enter(loop, on_enter):
    for _ in sys.stdin:
        loop.call_soon_threadsafe(on_enter)


async def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("url", nargs="?", default=f"ws://127.0.0.1:{env('KERYX_BRIDGE_PORT', '8765')}/keryx",
                        help="the bridge (default ws://127.0.0.1:<KERYX_BRIDGE_PORT, else 8765>/keryx)")
    parser.add_argument("--speaker", default="keryx",
                        help="part of an output device name (default 'keryx': the board, whose XVF3800 cancels the "
                             "answer as echo), or 'mac' for the Mac's default output")
    parser.add_argument("--latency", type=float, default=0.06,
                        help="seconds of output buffering; less makes holes in the sound whenever Python is busy "
                             "(default 0.06)")
    parser.add_argument("--stt-channel", choices=sorted(CHANNELS), default="r",
                        help="which beam the bridge hears: r, the ASR beam the wake word listens to (default), or l, "
                             "the processed beam with the XVF3800's residual echo suppression, which the board on "
                             "Wi-Fi sends unless told otherwise (`stt channel`; here without its level matching)")
    parser.add_argument("--id", help="the id in the hello (default: the board's own with -usb after it)")
    parser.add_argument("--enter", action="store_true", help="Enter also counts as a wake word (the console's `wake`)")
    parser.add_argument("--console", action="store_true", help="also print every line of the board's console")
    args = parser.parse_args()
    if not args.url.startswith(("ws://", "wss://")):
        parser.error("the bridge's address starts with ws:// or wss://")
    token = env("KERYX_BRIDGE_TOKEN")

    ring, player = Ring(), Player()
    streams = open_audio(args.speaker, args.latency, ring, player)
    await asyncio.sleep(1.0)
    level = dbfs(ring.slice(max(0, ring.frames - RATE), ring.frames)[:, CHANNELS[args.stt_channel]])
    log(f"mic: {level:.0f} dBFS over the last second ({ring.frames} frames received)"
        + (": silence. Is the board muted, or this terminal without microphone access in macOS?" if level < -100
           else ""))

    loop = asyncio.get_running_loop()
    async with aiohttp.ClientSession() as session:
        board = Board(args, token, ring, player, session)
        board.console = Console(loop, lambda: ring.frames, board.on_line, board.on_console, args.console)
        threading.Thread(target=board.console.watch, daemon=True).start()
        if args.enter:
            threading.Thread(target=watch_enter, args=(loop, board.on_enter), daemon=True).start()
        log("say \"Hey Keryx\"" + (" or press Enter" if args.enter else "") + ". Ctrl-C stops.")
        try:
            await asyncio.gather(board.link(), board.audio())
        finally:
            for stream in streams:
                stream.stop()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Stop as e:
        sys.exit(str(e))
