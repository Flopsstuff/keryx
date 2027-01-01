"""A board that is not there: speaks protocol v1 to a bridge and plays a scripted user, to try the bridge end to end.

The "user" is xAI text-to-speech. The "loudspeaker" only counts what it is given and answers `played` when it would
have been heard, so interruptions, `play_stop` and what the bridge thinks was heard can be checked without a room.
The board answers volume and mute messages the way the firmware does. Everything that matters in a conversation
happens between the bridge and xAI (bridge/README.md, "The conversation"), and this shows it from the board's side.

Run it against a bridge on a spare port, next to the one the real board talks to, with the bridge's own Python:

    cd bridge && XDG_STATE_HOME=/tmp/keryx-test .venv/bin/python -m keryx_bridge.cli run --port 8799 \
        --no-wakes --no-wake-check --no-voiceid
    bridge/.venv/bin/python tools/fake_board.py ws://127.0.0.1:8799/keryx

It takes XAI_API_KEY and KERYX_BRIDGE_TOKEN from the bridge's settings. With Hermes as its agent the bridge under
test talks to the real Hermes, in a session of its own: Hermes may use its tools on the real speaker, so keep what is
asked of it harmless.

The script is three lines of the user's: at the wake word (the volume: the model's own tool), after the first thing
Keryx says (a question it is told to hand to the agent), and once Keryx has been quiet for four seconds after its
second, not counting the time the agent works, which the board's thinking sound tells (a goodbye). --say replaces
them, in order: a bridge without an agent has nobody to hand the second line to, and its model says so.
"""

import argparse
import asyncio
import base64
import json
import pathlib
import sys
import time
import wave

import aiohttp
import numpy as np

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "bridge"))
from keryx_bridge.voice import env  # noqa: E402

MIC_RATE, PLAY_RATE = 16000, 24000
SCRIPT = [  # (seconds after the event, the event, what the user says)
    (0.3, "wake", "Привет! Сделай, пожалуйста, потише."),
    (1.5, "played1", "Спроси у агента, сколько будет два плюс два."),
    (0.0, "quiet", "Спасибо, это всё."),
]
T0 = time.monotonic()


def log(text):
    print(f"{time.monotonic() - T0:7.2f}  board: {text}", flush=True)


async def tts(session, text):
    """The user's line as 16 kHz PCM."""
    url = f"wss://api.x.ai/v1/tts?language=ru&voice=eve&codec=pcm&sample_rate={MIC_RATE}"
    pcm = b""
    async with session.ws_connect(url, headers={"Authorization": f"Bearer {env('XAI_API_KEY')}"}) as ws:
        await ws.send_str(json.dumps({"type": "text.delta", "delta": text}))
        await ws.send_str(json.dumps({"type": "text.done"}))
        async for msg in ws:
            event = json.loads(msg.data)
            if event["type"] == "audio.delta":
                pcm += base64.b64decode(event["delta"])
            elif event["type"] in ("audio.done", "error"):
                break
    return np.frombuffer(pcm, np.int16)


class Board:
    def __init__(self, args, session, ws, lines):
        self.args = args
        self.session = session
        self.ws = ws
        self.lines = lines
        self.streaming = False
        self.say = np.zeros(0, np.int16)  # what the user is saying, not yet sent
        self.play_open = False
        self.play_ending = False
        self.buffer = np.zeros(0, np.int16)  # playback not yet "heard"
        self.echo = np.zeros(MIC_RATE // 10, np.int16)  # playback on its way back into the microphone
        self.started = None
        self.plays = 0
        self.thinking = False  # the board's thinking sound is on: the agent works, and Keryx has more to say
        self.volume = 50
        self.stopping = None
        self.last_played = None
        self.events = asyncio.Queue()
        self.over = asyncio.Event()

    async def mic(self):
        """20 ms of microphone every 20 ms while streaming; the loudspeaker plays on the same clock."""
        up, down = MIC_RATE // 50, PLAY_RATE // 50
        next_at = time.monotonic()
        while True:
            next_at += 0.02
            await asyncio.sleep(max(0.0, next_at - time.monotonic()))
            played, self.buffer = self.buffer[:down], self.buffer[down:]
            if self.plays >= 2 and not self.play_open and not self.thinking and self.last_played and \
                    time.monotonic() - self.last_played > 4:
                self.last_played = None
                self.events.put_nowait("quiet")  # Keryx has said its piece: the user wraps up
            if self.play_open and self.started is None and (len(played) or self.play_ending):
                self.started = time.monotonic()
            if self.play_open and self.play_ending and len(self.buffer) == 0 and self.started is not None:
                await self.finish("all played")
            frame = np.zeros(up, np.int32)
            if self.args.noise is not None:  # the room: white noise at that level
                frame += (np.random.default_rng().standard_normal(up) * 32768 * 10 ** (self.args.noise / 20)
                          ).astype(np.int32)
            said, self.say = self.say[:up], self.say[up:]
            frame[:len(said)] += said
            if self.args.echo is not None:
                heard = np.zeros(down, np.int16)
                heard[:len(played)] = played
                self.echo = np.concatenate([self.echo, heard[::3][:up // 2].repeat(2)])  # 24 → 16 kHz, roughly
                back, self.echo = self.echo[:up], self.echo[up:]
                frame[:len(back)] += (back * 10 ** (self.args.echo / 20)).astype(np.int32)
            if self.streaming:
                await self.ws.send_bytes(np.clip(frame, -32768, 32767).astype(np.int16).tobytes())

    async def finish(self, why):
        log(f"played ({why})")
        self.play_open = self.play_ending = False
        self.buffer = np.zeros(0, np.int16)
        self.started = None
        self.plays += 1
        self.last_played = time.monotonic()
        await self.ws.send_str(json.dumps({"type": "played"}))
        self.events.put_nowait(f"played{self.plays}")

    async def receive(self):
        async for msg in self.ws:
            if msg.type == aiohttp.WSMsgType.BINARY:
                if self.play_open:
                    first = len(self.buffer) == 0 and self.started is None
                    self.buffer = np.concatenate([self.buffer, np.frombuffer(msg.data, np.int16)])
                    if first:
                        self.events.put_nowait("playing")
                continue
            message = json.loads(msg.data)
            kind = message["type"]
            if kind == "play_start":
                log(f"play_start {message['rate']}")
                self.play_open, self.play_ending = True, False
                self.thinking = False  # anything louder stops the thinking sound, on the real board too
                if self.args.stop_after is not None and not self.stopping:
                    self.stopping = asyncio.create_task(self.stop())
            elif kind == "play_end":
                log(f"play_end, {len(self.buffer) / PLAY_RATE:.1f} s still to play")
                self.play_ending = True
            elif kind == "play_stop":
                log(f"play_stop, {len(self.buffer) / PLAY_RATE:.1f} s dropped")
                if self.play_open:
                    await self.finish("stopped")
            elif kind == "volume":
                self.volume = max(0, min(100, message["value"] if "value" in message
                                         else self.volume + message.get("delta", 0)))
                log(f"volume {json.dumps(message)} → {self.volume}")
                await self.ws.send_str(json.dumps({"type": "volume", "value": self.volume}))
            elif kind == "mute":
                log(f"mute {message.get('value')}")
                await self.ws.send_str(json.dumps({"type": "mute", "value": bool(message.get("value"))}))
            elif kind == "listen_stop":
                log("listen_stop")
                self.streaming = False
                self.over.set()
            elif kind == "sound":
                log(json.dumps(message, ensure_ascii=False))
                self.thinking = message.get("name") == "thinking"
            else:
                log(json.dumps(message, ensure_ascii=False))

    async def stop(self):
        await asyncio.sleep(self.args.stop_after)
        log("the stop button")
        await self.ws.send_str(json.dumps({"type": "stop"}))

    async def post_clip(self):
        await asyncio.sleep(0.5)  # the board's clip comes about this long after its wake message
        if self.args.clip == "silence":
            pcm = bytes(3 * MIC_RATE * 2)
        else:
            with wave.open(self.args.clip) as w:
                pcm = w.readframes(w.getnframes())
        url = self.args.url.replace("ws://", "http://") + "/wake-clip"
        headers = {"Authorization": f"Bearer {env('KERYX_BRIDGE_TOKEN')}", "X-Keryx-Score": "0.99"}
        async with self.session.post(url, data=pcm, headers=headers) as resp:
            log(f"wake clip posted: HTTP {resp.status}")

    async def user(self, script):
        for delay, event, _ in script:
            if event == "wake":
                await asyncio.sleep(delay)
                await self.ws.send_str(json.dumps({"type": "wake", "score": 0.99, "preroll_ms": 0}))
                self.streaming = True
                log("wake")
                if self.args.clip:
                    asyncio.create_task(self.post_clip())
            else:
                while await self.events.get() != event:
                    pass
                await asyncio.sleep(delay)
            self.say = self.lines.pop(0)
            log(f"the user starts talking ({len(self.say) / MIC_RATE:.1f} s)")


async def run(args):
    script = [(delay, event, (args.say or [])[i] if i < len(args.say or []) else text)
              for i, (delay, event, text) in enumerate(SCRIPT)]
    if args.over is not None:
        script[1] = (args.over, "playing", script[1][2])
    async with aiohttp.ClientSession() as session:
        lines = [await tts(session, text) for _, _, text in script]
        if args.level is not None:
            lines = [np.clip(line * (32768 * 10 ** (args.level / 20) / max(1.0, np.sqrt(np.mean(np.square(
                line.astype(np.float64)))))), -32768, 32767).astype(np.int16) for line in lines]
        log("the user's lines are synthesized")
        async with session.ws_connect(args.url) as ws:
            await ws.send_str(json.dumps({"type": "hello", "id": "keryx-fake", "token": env("KERYX_BRIDGE_TOKEN"),
                                          "firmware": "fake", "volume": 50, "muted": False}))
            log(f"hello → {(await ws.receive()).data}")
            board = Board(args, session, ws, lines)
            tasks = [asyncio.create_task(c) for c in (board.mic(), board.receive(), board.user(script))]
            try:
                await asyncio.wait_for(board.over.wait(), args.timeout)
            except asyncio.TimeoutError:
                log(f"no listen_stop within {args.timeout:g} s")
            for task in tasks:
                task.cancel()


def main():
    parser = argparse.ArgumentParser(description="A stand-in for the board: protocol v1 and a scripted user.")
    parser.add_argument("url", help="the bridge under test, e.g. ws://127.0.0.1:8799/keryx")
    parser.add_argument("--say", action="append", help="the user's lines instead of the script's (up to three)")
    parser.add_argument("--over", type=float,
                        help="say the second line this many seconds into the first thing Keryx says, not after it")
    parser.add_argument("--stop-after", type=float,
                        help="press the stop button this many seconds after Keryx first starts to speak")
    parser.add_argument("--clip", help="a WAV posted as the wake clip (16 kHz mono), or `silence`, for the wake check")
    parser.add_argument("--level", type=float,
                        help="how loud the user talks: dBFS over each line (default: as xAI's TTS gives it, about "
                             "-20); the real board gives about -33 for ordinary speech across a room")
    parser.add_argument("--noise", type=float, help="white noise in the microphone, dBFS (a quiet room: about -65)")
    parser.add_argument("--echo", type=float,
                        help="dB of the playback mixed back into the microphone, 100 ms late: a crude stand-in for "
                             "the echo left after the XVF3800")
    parser.add_argument("--timeout", type=float, default=120.0,
                        help="seconds to wait for the conversation to end (default 120)")
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
