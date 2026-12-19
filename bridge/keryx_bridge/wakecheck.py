"""A second opinion on every wake: the board's clip of what the wake word heard goes to xAI speech-to-text.

The wake word model on the board sometimes fires on room noise (a creak, a whistle). Its clip (the last 3 s it heard,
server.py, /keryx/wake-clip) goes to xAI's batch speech-to-text with the wake phrase as key terms (`keyterm`), which
pull an unclear "Hey Kerix" towards the right spelling: without them xAI wrote "Hey kids", "Take care", "Hey, Gary"
for real wakes; with them all 36 of an evening's wakes came back as "Hey Keryx" or "Хэй Керикс", while a whistle, a
squeak, a hiss and clicks came back empty, in 0.3-0.5 s. A transcript with neither Keryx in any of its spellings nor
the "hey" in front of it means a false wake: the bridge ends the conversation it started (server.py,
Bridge.check_wake).

The check is there to catch noise, and must not turn away the user: of an evening's 15 wakes 10 were ended as false,
and at least 5 of those were real ("Hey", "Hey Kex", "Hey, Керрикс"). Two things were behind it. The clip ends the
moment the wake word fires, which is before the end of "Keryx", so the name is the part xAI loses: the bridge also
has the clip transcribed with the TAIL seconds that follow, from the board's microphone stream. That brought the
name back in three of those clips, but lost the whole phrase in a fourth, where the user went straight on talking:
so both are transcribed, and the wake phrase in either is enough. And a transcript that has the "hey" but not the
name is still someone calling: the wake stands (`stands`).

The key terms pull towards Keryx also what only sounds a bit like it ("Hey, Eric"): this catches noise, not words.
"""

import aiohttp

from .voice import KERYX, LATIN, words

URL = "https://api.x.ai/v1/stt"
DEFAULT_KEYTERMS = "Hey Keryx,Хэй Керикс,Керикс,Keryx"
TAIL = 0.3  # s after the wake word fired that are heard with its clip: the end of "Keryx"
HEY = {"hey", "hej", "хей", "хэй", "эй"}  # narrower than voice.GREETINGS: only what the wake phrase starts with


def says_keryx(text):
    """Whether a transcript has a word that is Keryx in one of its spellings (Kerix, Kirex, Керикс, …)."""
    return any(KERYX.fullmatch("".join(LATIN.get(c, c) for c in word)) for word in words(text))


def stands(text):
    """Why the wake behind a clip's transcript stands, or None for a false wake: the name, or the "hey" in front of
    it when the name was lost. Noise comes back empty, and other words are someone talking, not calling."""
    if says_keryx(text):
        return "the wake phrase"
    if HEY & set(words(text)):
        return "the \"hey\" of the wake phrase, its name lost"
    return None


async def transcribe(session, headers, wav, keyterms, timeout):
    """xAI's transcript of a WAV clip with the key terms; raises on an HTTP error or after timeout seconds."""
    form = aiohttp.FormData()
    for term in keyterms:
        form.add_field("keyterm", term)
    form.add_field("file", wav, filename="wake.wav", content_type="audio/wav")
    async with session.post(URL, data=form, headers=headers, timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
        body = await resp.json(content_type=None)
        if resp.status != 200:
            raise RuntimeError(f"HTTP {resp.status}: {str(body)[:200]}")
        return str(body.get("text", ""))
