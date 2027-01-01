"""Messages of an ntfy topic, said on the board: how agents anywhere speak through Keryx.

The bridge subscribes to the topic (KERYX_NTFY_URL, with a token that only needs to read it), so nothing of the bridge
is open to the internet; whoever may publish there is heard on the speaker. The subscription is ntfy's WebSocket one:
a proxy in front of ntfy may buffer the plain HTTP stream, not this.

A message is said once the conversation in progress is over, one after another, in the order they came. What was
published while the bridge was away is caught up on, but nothing older than KERYX_NTFY_MAX_AGE is said. ntfy's priority
sets the volume, and in the quiet hours (KERYX_NTFY_QUIET) only the highest one is said at all, and quietly.
"""

import asyncio
import json
import re
import time

import aiohttp

from .voice import duration, env, log, state_file

MAX_TEXT = 2000  # characters, as POST /keryx/say
VOLUME = {1: -20, 2: -20, 4: 10, 5: 10}  # ntfy priority -> steps from the board's volume (0.5 dB each)
QUIET_VOLUME = -20  # the same in the quiet hours, whatever the priority
URGENT = 5  # the priority that is said in the quiet hours too
RETRY_S = 5, 300  # the first and the longest pause before connecting again
CONVERSATION_S = 120  # how long a message waits for a conversation to end


def quiet_hours(text):
    """(start, end) in minutes of the day from "23:00-08:00", None for "off"."""
    if text.strip().lower() in ("", "off", "no", "none", "0"):
        return None
    match = re.fullmatch(r"(\d{1,2}):(\d\d)-(\d{1,2}):(\d\d)", text.replace(" ", ""))
    if match:
        h1, m1, h2, m2 = map(int, match.groups())
        if h1 < 24 and h2 < 24 and m1 < 60 and m2 < 60:
            return h1 * 60 + m1, h2 * 60 + m2
    raise ValueError(f"bad quiet hours {text!r}: use 23:00-08:00 or off")


def is_quiet(hours, now=None):
    if hours is None:
        return False
    t = time.localtime(now)
    minute, (start, end) = t.tm_hour * 60 + t.tm_min, hours
    return start <= minute < end if start <= end else minute >= start or minute < end


def settings():
    """(topic URL, headers); the URL is empty when announcements are off."""
    token = env("KERYX_NTFY_TOKEN", "")
    return env("KERYX_NTFY_URL", "").rstrip("/"), {"Authorization": f"Bearer {token}"} if token else {}


class Announcer:
    def __init__(self, bridge, session):
        self.bridge, self.session = bridge, session
        self.url, self.headers = settings()
        try:
            self.max_age = duration(env("KERYX_NTFY_MAX_AGE", "5m"))
            self.quiet = quiet_hours(env("KERYX_NTFY_QUIET", "23:00-08:00"))
        except ValueError as e:
            raise SystemExit(f"KERYX_NTFY_*: {e}") from None
        self.queue = asyncio.Queue()
        self.state = state_file().with_name("ntfy.json")
        self.last = self.load()  # id of the last message received: where to go on after a reconnection

    def load(self):
        """The last message dealt with before a restart, if it was one of this topic."""
        try:
            state = json.loads(self.state.read_text())
            return state["id"] if state["url"] == self.url else None
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def save(self, message_id):
        try:
            self.state.parent.mkdir(parents=True, exist_ok=True)
            self.state.write_text(json.dumps({"url": self.url, "id": message_id}) + "\n")
        except OSError as e:
            log(f"ntfy: cannot save {self.state}: {e}")

    async def run(self):
        if self.url:
            await asyncio.gather(self.listen(), self.speak())

    async def listen(self):
        pause = RETRY_S[0]
        while True:
            try:
                params = {"since": self.last} if self.last else {}
                async with self.session.ws_connect(self.url + "/ws", headers=self.headers, params=params,
                                                   heartbeat=30) as ws:
                    log(f"ntfy: subscribed to {self.url}")
                    pause = RETRY_S[0]
                    async for frame in ws:
                        if frame.type == aiohttp.WSMsgType.TEXT:
                            self.receive(frame.data)
                why = f"closed ({ws.close_code})"
            except aiohttp.WSServerHandshakeError as e:  # its repr has the request's headers, with the token
                why = f"HTTP {e.status}" + (": check KERYX_NTFY_TOKEN and its access" if e.status in (401, 403) else "")
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
                why = f"{type(e).__name__}: {e}"
            log(f"ntfy: {why}, again in {pause} s")
            await asyncio.sleep(pause)
            pause = min(pause * 2, RETRY_S[1])

    def receive(self, data):
        try:
            message = json.loads(data)
        except json.JSONDecodeError:
            return
        if isinstance(message, dict) and message.get("event") == "message" and message.get("id"):
            self.last = message["id"]
            self.queue.put_nowait(message)

    async def speak(self):
        while True:
            message = await self.queue.get()
            try:
                await self.announce(message)
            except Exception as e:  # noqa: BLE001 - one bad message must not silence the ones after it
                log(f"ntfy: {message['id']} failed: {type(e).__name__}: {e}")

    async def announce(self, message):
        priority = message.get("priority", 3)
        text = " ".join(str(message.get("message", "")).split())
        if title := " ".join(str(message.get("title", "")).split()):
            text = f"{title}{'' if title[-1] in '.!?…:' else '.'} {text}"
        assistant, link = self.bridge.assistant, self.bridge.link
        expires = message.get("time", 0) + self.max_age
        while link.ws is None and time.time() < expires:
            await asyncio.sleep(1)
        why = None
        if message.get("attachment"):
            why = "it is a file (ntfy makes one of a text over 4096 bytes)"
        elif not text:
            why = "it is empty"
        elif time.time() >= expires:
            why = "it is too old" if link.ws is not None else "no board connected"
        elif priority < URGENT and is_quiet(self.quiet):
            why = "quiet hours"
        self.save(message["id"])  # before saying it: a restart in the middle must not say it again
        if why:
            log(f"ntfy: {message['id']} not said: {why}")
            return
        deadline = time.monotonic() + CONVERSATION_S
        while not assistant.idle() and time.monotonic() < deadline:
            await asyncio.sleep(0.5)
        log(f"ntfy: saying {message['id']}, priority {priority}")
        delta = QUIET_VOLUME if is_quiet(self.quiet) else VOLUME.get(priority)
        volume = None if delta is None or link.volume is None else max(0, min(100, link.volume + delta))
        await asyncio.wait_for(self.bridge.say(text[:MAX_TEXT], volume, from_agent=True), 180)
