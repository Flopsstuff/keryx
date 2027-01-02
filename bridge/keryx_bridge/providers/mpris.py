"""MPRIS players as a music provider: any player on this machine's session bus that speaks MPRIS.

It is asked and ordered with `busctl`: what it plays (title, artist, album, position, length) and pause, resume,
next, previous. That is all a plain player is taken to do here: no search, no library, no queue, nothing played by
an id.

There can be several players on the bus, and not all of them play into the speaker's sink. A player is the stream's
when it is the same process; a stream that says nothing of itself gets the only player that is playing, as a guess.
While nothing sounds a paused player is not told of as "paused on the speaker" (a media session on this machine's
desktop is not what the speaker was playing), but it can be resumed: the one that sounded here last, or the only
one that is paused.
"""

import asyncio
import json

from . import Provider, named, output, settled

MPRIS = "org.mpris.MediaPlayer2"
CALLS = {"pause": "Pause", "resume": "Play", "stop": "Stop", "next": "Next", "previous": "Previous"}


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
    """The MPRIS players on the session bus: [{"pid", "bus", "status", "title", "artist", "album", "position_s",
    "duration_s", "player"}], each with what it gave; "status" is "playing", "paused" or "stopped"."""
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
        player = {"pid": pid, "bus": name, "status": status.lower() if isinstance(status, str) else status,
                  "title": tags.get("xesam:title"),
                  "artist": ", ".join(map(str, artist)) if isinstance(artist, list) else artist,
                  "album": tags.get("xesam:album"),
                  "position_s": round(at / 1e6) if isinstance(at, (int, float)) else None,
                  "duration_s": round(length / 1e6) if isinstance(length, (int, float)) and length > 0 else None,
                  "player": who or name[len(MPRIS) + 1:]}
        return {k: v for k, v in player.items() if v not in (None, "")}

    return [p for p in await asyncio.gather(*(one(name, pid) for name, pid in names)) if p]


def player_of(stream, known):
    """The MPRIS player whose stream it is; or, for a stream that says nothing of itself, the only one that plays,
    marked as a guess (a player elsewhere on this machine must not lend its title to somebody else's stream)."""
    player = next((p for p in known if p.get("pid") and p.get("pid") == stream.get("pid")), None)
    going = [p for p in known if p.get("status") == "playing"]
    if player is None and len(going) == 1 and not stream.get("title") and not stream.get("file"):
        player = going[0] | {"guess": True}
    return player


class Mpris(Provider):
    name = "mpris"
    label = "an MPRIS player"
    player = "this player"

    async def owns(self, stream):
        return player_of(stream, await players())

    async def resumable(self, last=None):
        paused = [p for p in await players() if p.get("status") == "paused"]
        if last is not None:
            # the player that sounded here last, if it is the one paused
            return next((p for p in paused if p["bus"] == last.get("bus")), None)
        # else the one player that happens to be paused, as a guess: it may be a media session on this machine's
        # desktop and not what the speaker was playing; of several, nobody can tell which was meant
        return paused[0] | {"guess": True} if len(paused) == 1 else None

    async def control(self, action, value=None, whose=None):
        """An order to an MPRIS player: pause, resume, next, previous."""
        bus = (whose or {}).get("bus")
        if action not in CALLS or not bus:
            return self.refusal(action)
        if await output("busctl", "--user", "call", bus, "/org/mpris/MediaPlayer2", MPRIS + ".Player",
                        CALLS[action]) is None:
            return {"error": "the player did not take it"}
        wanted = {"pause": ("paused", "stopped"), "stop": ("stopped", "paused"), "resume": ("playing",)}.get(action)

        async def look():
            return next((p for p in await players() if p.get("bus") == bus), None)

        now = await settled(look, lambda p: wanted is None or p.get("status") in wanted) or {}
        return {"status": str(now.get("status") or "done").lower()} | named(now)
