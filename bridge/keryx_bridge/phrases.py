"""Phrases recorded in advance: what the speaker says when a conversation cannot start.

A conversation is held by xAI's realtime voice model (live.py), so when its session cannot start there is no voice
to say so: the bridge is not signed in and has no key, the limit is reached, xAI does not take the credential, xAI
does not answer, or it did not take the session's settings. Each of these kinds of failure has a short phrase that
says why. It is synthesized once with xAI text-to-speech, in the voice and at the rate of `say.sh`, and kept as a
WAV file beside the session file (~/.local/state/keryx/phrases); a wake then only reads a file, which works with
xAI away too. While a phrase is not recorded the board's own "end" sound is played instead.

The texts are in failure_phrases.txt, `kind: text` a line, in spoken Russian. KERYX_FAILURE_PHRASES_PATH
(--failure-phrases) names a file of one's own, for a household that speaks another language; a kind it leaves out
keeps the bundled text. A file's name carries a digest of its text, voice and rate, so a change of any of them
records the phrase anew and removes the old file. The bridge records what is missing in the background when it
starts, and again after a wake that found a phrase missing, never while a wake waits for it.

  keryx-bridge phrases [--refresh]   record what is missing (--refresh: all of them anew) and list them
"""

import argparse
import asyncio
import hashlib
import os
import pathlib
import sys
import wave

import aiohttp

from .voice import PACKAGE, config_path, env, log, spoken, state_file

DEFAULT = PACKAGE / "failure_phrases.txt"
# the kinds of failure: the reasons of xai.XaiError, and `failed` for a session that did not start for another one
KINDS = ("no-credentials", "limit", "refused", "unreachable", "failed")
RECORD_WAIT = 30.0  # s xAI has to speak one phrase


def read_texts(path):
    """{kind: text} of a phrases file: `kind: text` lines, # comments. Only the kinds known here."""
    texts = {}
    for line in pathlib.Path(path).read_text().splitlines():
        kind, colon, text = line.partition(":")
        if colon and not line.lstrip().startswith("#") and kind.strip() in KINDS and text.strip():
            texts[kind.strip()] = " ".join(text.split())
    return texts


class Phrases:
    """The recorded phrases of one voice and rate: where they are, what is recorded, and the recording."""

    def __init__(self, path, voice, rate, folder=None):
        self.path = pathlib.Path(path).expanduser()  # the texts: the bundled file, or one's own
        self.voice = voice
        self.rate = rate
        self.folder = pathlib.Path(folder) if folder else state_file().with_name("phrases")
        self.task = None  # the recording in the background
        self.warned = None  # the trouble with one's own file that was logged last

    def texts(self):
        """{kind: text}: the bundled texts, and over them those of one's own file. Read anew every time: the file
        may change while the bridge runs."""
        texts = read_texts(DEFAULT)
        if self.path != DEFAULT:
            try:
                texts.update(read_texts(self.path))
                self.warned = None
            except (OSError, ValueError) as e:
                if self.warned != str(e):
                    self.warned = str(e)
                    log(f"phrases: cannot read {self.path} ({e}): the bundled texts are used")
        return texts

    def file(self, kind, text):
        digest = hashlib.sha256(f"{text}\n{self.voice}\n{self.rate}".encode()).hexdigest()[:12]
        return self.folder / f"{kind}-{digest}.wav"

    def recorded(self, kind):
        """(text, PCM16 mono at the speaker's rate) of a kind of failure's phrase, or None while it is not recorded
        with the text and voice of now. A kind not known here is said as `failed`."""
        texts = self.texts()
        kind = kind if kind in texts else "failed"
        if kind not in texts:
            return None
        try:
            with wave.open(str(self.file(kind, texts[kind])), "rb") as w:
                if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (1, 2, self.rate):
                    return None
                pcm = w.readframes(w.getnframes())
        except (OSError, EOFError, wave.Error):
            return None
        return (texts[kind], pcm) if pcm else None

    async def record(self, session, headers, refresh=False):
        """Records the phrases that are missing, or all of them with `refresh`: [(kind, text, file, seconds or
        None, what came of it)]. After the first one xAI does not give the rest are not asked for: they would wait
        for the same answer."""
        report, trouble = [], None
        for kind, text in self.texts().items():
            path = self.file(kind, text)
            if not refresh and (kept := self.recorded(kind)):
                report.append((kind, text, path, len(kept[1]) / 2 / self.rate, "kept"))
                continue
            if trouble is None:
                try:
                    pcm = await asyncio.wait_for(self.speak(session, headers, text), RECORD_WAIT)
                    await asyncio.to_thread(self.keep, kind, path, pcm)
                    report.append((kind, text, path, len(pcm) / 2 / self.rate, "recorded"))
                    continue
                except asyncio.TimeoutError:
                    trouble = f"xAI text-to-speech gave nothing within {RECORD_WAIT:g} s"
                except aiohttp.WSServerHandshakeError as e:  # its repr has the request's headers, with the key
                    trouble = f"xAI text-to-speech: HTTP {e.status} {e.message}"
                except (aiohttp.ClientError, RuntimeError, OSError) as e:
                    trouble = f"{type(e).__name__}: {e}"
            report.append((kind, text, path, None, f"not recorded: {trouble}"))
        return report

    async def speak(self, session, headers, text):
        pcm = b""
        async for piece in spoken(session, headers, text, self.voice, self.rate):
            pcm += piece
        if not pcm:
            raise RuntimeError("xAI text-to-speech gave no audio")
        return pcm

    def keep(self, kind, path, pcm):
        """Whole or not at all: a wake may read the file at any moment. The recordings of the kind's earlier texts
        and voices go."""
        self.folder.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        try:
            with wave.open(str(temp), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(self.rate)
                w.writeframes(pcm)
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)
        for old in self.folder.glob(f"{kind}-*.wav"):
            if old != path:
                old.unlink(missing_ok=True)

    def start(self, session, headers):
        """Records what is missing, in the background; one recording at a time."""
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self.background(session, headers))

    async def background(self, session, headers):
        try:
            report = await self.record(session, headers)
        except Exception as e:  # noqa: BLE001 - the bridge runs without them: the board's end sound instead
            log(f"phrases: ERROR {type(e).__name__}: {e}")
            return
        new = [kind for kind, *_, what in report if what == "recorded"]
        missing = [(kind, what) for kind, *_, what in report if what not in ("kept", "recorded")]
        log(f"phrases: {len(report) - len(missing)} of {len(report)} recorded in {self.folder}, voice {self.voice}"
            + (f"; new: {', '.join(new)}" if new else "")
            + (f"; {', '.join(kind for kind, _ in missing)} {missing[0][1]}: the board's end sound is played for "
               "them until they are" if missing else ""))


def main(argv=None):
    """`keryx-bridge phrases [--refresh]`; the exit code: 0 when every phrase is recorded."""
    parser = argparse.ArgumentParser(
        prog="keryx-bridge phrases",
        description="The phrases the speaker says when a conversation cannot start: records what is missing with "
                    "xAI text-to-speech and lists them.")
    parser.add_argument("--refresh", action="store_true", help="record every phrase anew")
    parser.add_argument("--failure-phrases", type=config_path,
                        default=config_path(env("KERYX_FAILURE_PHRASES_PATH", str(DEFAULT))),
                        help="the texts (default KERYX_FAILURE_PHRASES_PATH, else the bundled failure_phrases.txt)")
    parser.add_argument("--voice", default=env("XAI_VOICE", "eve"),
                        help="the voice, as `keryx-bridge run` has it (default XAI_VOICE, else eve)")
    parser.add_argument("--tts-rate", type=int, default=24000, choices=[16000, 24000],
                        help="the sample rate, as `keryx-bridge run` has it (default 24000)")
    args = parser.parse_args(argv)
    phrases = Phrases(args.failure_phrases, args.voice, args.tts_rate)

    async def record():
        async with aiohttp.ClientSession() as session:
            return await phrases.record(session, {"Authorization": f"Bearer {env('XAI_API_KEY')}"}, args.refresh)

    try:
        report = asyncio.run(record())
    except KeyboardInterrupt:
        print("given up", file=sys.stderr)
        return 130
    print(f"{phrases.folder}: voice {phrases.voice}, {phrases.rate} Hz, texts from {phrases.path}")
    for kind, text, path, seconds, what in report:
        length = "     —" if seconds is None else f"{seconds:4.1f} s"
        print(f"  {kind:<15}{length}  {what}: «{text}»" + (f"\n{'':<25}{path.name}" if seconds is not None else ""))
    return 0 if all(seconds is not None for *_, seconds, _ in report) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
