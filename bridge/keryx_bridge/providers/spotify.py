"""Spotify as a music provider: its Connect receiver on this machine plays, Spotify's Web API finds.

Everything that plays goes through the receiver (Soloist, a closed program of Spotify's, set up beside the bridge:
bridge/README.md, "Spotify"), over its local control, with no round trip through the Web API: `soloist ctl now
--json` for what it holds, `ctl queue <n> --json` for what comes next, and `ctl play [uri]`, `pause`, `next`,
`prev`, `seek <ms>`, `shuffle <on|off>`, `repeat <off|context|track>` and `add-to-queue <uri>` for the orders. It
has no MPRIS, so it is asked itself, also while nothing sounds, since it alone knows of a track that is paused.
`ctl` says nothing of what came of an order, so the receiver is asked before, for whether there is anything to do,
and after, for what it did.

The receiver tells of the account's playback wherever it is: on a phone too. Only while this speaker is Spotify's
active device ("active") is that the speaker's music, and only then do the orders go through; the exceptions are
"resume" and playing a URI, which make it the active device.

What there is to play is asked of the Web API by the bridge's own read-only client (spotify_web.py): search with
the app's keys alone, the playlists and saved tracks once the user has signed in. It answers with Spotify URIs,
which are this provider's ids and what the receiver takes.
"""

import json
import os
import shutil
import time

from .. import spotify_web
from . import LIBRARY, PAUSED, PLAY, QUEUE, REPEAT, SEARCH, SEEK, SHUFFLE, Provider, clock, named, output, settled

RECEIVER = "soloist"  # Spotify's Connect receiver, by its program's name: `soloist ctl now --json` tells what it holds
URI_KINDS = ("track", "album", "artist", "playlist", "episode", "show")
GOING = ("playing", "buffering")  # what Spotify's receiver calls a track that plays, or is about to
REPEATS = {"repeat_off": "off", "repeat_all": "context", "repeat_one": "track"}  # our orders, the receiver's modes
REPEAT_TOLD = {"off": "off", "context": "all", "track": "one"}  # and its modes as the answers name them
NO_RECEIVER = "there is no Spotify receiver on this speaker"


def receiver_program():
    """Spotify's receiver on this machine, or None: on the service's PATH, or where a user's own install puts it
    (~/.local/bin, or ~/.local/opt/soloist, where bridge/README.md unpacks it and its unit runs it from)."""
    homes = (os.path.expanduser(f"~/.local/bin/{RECEIVER}"), os.path.expanduser(f"~/.local/opt/{RECEIVER}/{RECEIVER}"))
    return shutil.which(RECEIVER) or next((home for home in homes if os.access(home, os.X_OK)), None)


def held(text, now=None):
    """What Spotify's receiver holds, from the JSON of `soloist ctl now --json` (a `playback_state`): {"status":
    "playing"|"paused", "active", "title", "artist", "album", "position_s", "duration_s", "uri", "context"}, each
    when it is there, and for the orders "can" (the actions it offers now), "shuffle", "repeat" (its own word for
    the mode: "off", "context", "track") and "context_uri"; None when it holds nothing or says something else."""
    try:
        state = json.loads(text)
        item = state["item"]
        name = lambda entity: ((entity.get("decorations") or {}).get("identity") or {}).get("name")  # noqa: E731
        about = item.get("decorations") or {}  # the item's name, and under it its album, artists and length
        artists = [name(c.get("entity") or {}) for c in about.get("creators") or [] if isinstance(c, dict)]
        length = (about.get("playback") or {}).get("duration_ms")
        position, context = state.get("position") or {}, state.get("context") or {}
        options = state.get("options") or {}
        at = position.get("position_ms")
        if isinstance(at, (int, float)) and state.get("status") == "playing" and position.get("timestamp_ms"):
            # the position is as of its timestamp: brought to now, at the speed it plays
            passed = (time.time() if now is None else now) * 1000 - position["timestamp_ms"]
            at += max(0, passed) * (position.get("speed") or 1)
        if isinstance(at, (int, float)) and isinstance(length, (int, float)) and length > 0:
            at = min(at, length)
        info = {"status": state.get("status"), "active": bool(state.get("is_active")), "title": name(item),
                "can": sorted(state.get("available_actions") or {}),
                "shuffle": bool(options.get("shuffle")), "repeat": options.get("repeat"),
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


def spotify_uri(text):
    """A Spotify URI from what was given, a URI or a link to open.spotify.com; None when it is neither."""
    text = str(text or "").strip()
    if text.startswith("https://open.spotify.com/"):
        parts = text[len("https://open.spotify.com/"):].split("?")[0].strip("/").split("/")
        parts = parts[1:] if parts and parts[0].startswith("intl-") else parts
        text = "spotify:" + ":".join(parts[:2])
    parts = text.split(":")
    good = len(parts) == 3 and parts[0] == "spotify" and parts[1] in URI_KINDS and parts[2].isalnum()
    return text if good else None


class Spotify(Provider):
    name = "spotify"
    label = "Spotify"
    player = "Spotify's receiver"
    ids = ("a Spotify URI such as spotify:track:<ID>, spotify:album:<ID>, spotify:artist:<ID> or "
           "spotify:playlist:<ID>")
    can = frozenset((SEARCH, LIBRARY, PLAY, QUEUE, PAUSED, SEEK, REPEAT, SHUFFLE))

    def __init__(self):
        self.receiver = receiver_program()  # asked for its track and given the orders; None where there is none
        if not self.receiver:
            self.can = frozenset((SEARCH, LIBRARY))  # the Web API alone: it finds, and nothing here plays it

    @classmethod
    def here(cls):
        return None if receiver_program() else NO_RECEIVER

    @classmethod
    def id_of(cls, text):
        return spotify_uri(text)

    async def owns(self, stream):
        return {} if self.receiver and stream.get("binary") == RECEIVER else None

    async def now(self, whose=None):
        """What Spotify's receiver holds (held()), or None."""
        return held(await output(self.receiver, "ctl", "now", "--json")) if self.receiver else None

    async def resumable(self, last=None):
        # also when it is not Spotify's device now: after a restart it is not, and resuming is what makes it so
        return {} if await self.now() else None

    async def queue(self, limit):
        """What Spotify's receiver plays after the current track (upcoming()), up to `limit` of them; None when it
        does not tell."""
        if not self.receiver:
            return None
        text = await output(self.receiver, "ctl", "queue", str(limit), "--json")
        return upcoming(text) if text else None

    async def play(self, id, when="now"):
        if not self.receiver:
            return {"error": NO_RECEIVER}
        return await self.order("queue" if when == "queue" else "play", id)

    async def control(self, action, value=None, whose=None):
        if not self.receiver:
            return {"error": NO_RECEIVER}
        return await self.order(action, value=value)

    async def order(self, action, uri=None, value=None):
        """An order to Spotify's receiver, over its local control. `soloist ctl` says nothing of what came of it, so
        the receiver is asked before, for whether there is anything to do, and after, for what it did."""
        before = await self.now() or {}
        can, status = before.get("can") or [], before.get("status")
        if action == "stop":
            action = "pause"  # Spotify has no stop, and neither has its receiver: the music module forgets the rest
        if action == "queue":
            if await output(self.receiver, "ctl", "add-to-queue", uri) is None:
                return {"error": "Spotify's receiver did not take it"}
            return {"status": "added to the queue"}
        if action == "play":
            if await output(self.receiver, "ctl", "play", uri) is None:
                return {"error": "Spotify's receiver did not take it"}
            was = before.get("uri"), before.get("context_uri")

            def asked_for(s):
                # an artist plays as a list of its own, with the artist's ID in its name
                return uri in (s.get("uri"), s.get("context_uri")) or uri.split(":")[2] in str(s.get("context_uri"))
            elsewhere = asked_for(before) and not before.get("active")  # it plays already, on another device

            def started(s):
                # what was asked for, or just: not what it was. On this speaker, where the account's playback on
                # another device could pass for it: the same music there before the order, or a change of track
                return s.get("status") in GOING and (
                    asked_for(s) and (s.get("active") or not elsewhere)
                    or s.get("active") and (s.get("uri"), s.get("context_uri")) != was)
            now = await settled(self.now, started)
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
            now = await settled(self.now, lambda s: s.get("status") == "paused") or {}
            return ({"status": "paused"} if now.get("status") == "paused"
                    else {"error": "Spotify did not pause it"}) | named(now or before)
        if action == "resume":
            if status in GOING and before.get("active"):
                return {"status": "already playing"} | named(before)
            await output(self.receiver, "ctl", "play")  # this also makes the speaker Spotify's active device again
            now = await settled(self.now, lambda s: s.get("status") in GOING and s.get("active")) or {}
            return ({"status": "playing"} if now.get("status") in GOING and now.get("active")
                    else {"error": "Spotify did not resume it on this speaker"}) | named(now or before)
        if action in ("next", "previous"):
            if action == "next" and "skip_next" not in can:
                return {"status": "there is no next track"} | named(before)
            await output(self.receiver, "ctl", "next" if action == "next" else "prev")
            now = await settled(self.now, lambda s: s.get("uri") != before.get("uri")) or {}
            if not now.get("uri"):  # it stopped answering, or tells of no track: not a change of track
                return {"error": "Spotify's receiver does not tell what plays now"}
            if now.get("uri") == before.get("uri"):
                # Spotify's "previous" goes back to the start of the track when there is none before it
                return {"status": "the same track, from its start" if action == "previous"
                        else "the track did not change"} | named(now)
            return {"status": "playing" if now.get("status") in GOING else now.get("status") or "changed"} \
                | named(now)
        if action in ("shuffle_on", "shuffle_off"):
            on = action == "shuffle_on"
            await output(self.receiver, "ctl", "shuffle", "on" if on else "off")
            now = await settled(self.now, lambda s: bool(s.get("shuffle")) == on) or {}
            return {"shuffle": bool(now.get("shuffle"))} if now else {"error": "Spotify's receiver does not answer"}
        if action in REPEATS:
            mode = REPEATS[action]
            if "set_repeat" not in can:
                return {"status": "what plays now cannot be repeated"} | named(before)
            await output(self.receiver, "ctl", "repeat", mode)
            now = await settled(self.now, lambda s: s.get("repeat") == mode) or {}
            # what the receiver says of it now, whatever was asked: the answer is what came of the order
            return {"repeat": REPEAT_TOLD.get(now.get("repeat"), now.get("repeat") or "unknown")} if now \
                else {"error": "Spotify's receiver does not answer"}
        if action == "seek":
            try:
                to = float(value)
            except (TypeError, ValueError):
                to = -1
            if not to >= 0:
                return {"error": "seek needs a position in seconds, 0 or more"}
            if "seek" not in can:
                return {"status": "the position cannot be changed in what plays now"} | named(before)
            length = before.get("duration_s")
            if length and to >= length:
                return {"status": f"the track is only {clock(length)} long"} | named(before)
            await output(self.receiver, "ctl", "seek", str(round(to * 1000)))
            # near where it was sent: a track that plays has gone on a little by the time it is asked
            now = await settled(self.now, lambda s: -2 <= s.get("position_s", -1e9) - to <= 5) or {}
            if "position_s" not in now:
                return {"error": "Spotify's receiver does not tell where the track is now"}
            return {"status": "playing" if now.get("status") in GOING else now.get("status") or "moved",
                    "position_s": now["position_s"]} | ({"duration_s": now["duration_s"]}
                                                       if now.get("duration_s") else {}) | named(now)
        return self.refusal(action)

    async def search(self, http, query, kinds=("track",), limit=3):
        return await spotify_web.search(http, query, kinds, limit)

    async def playlists(self, http, limit=20, offset=0):
        return await spotify_web.playlists(http, limit, offset)

    async def saved(self, http, limit=20, offset=0):
        return await spotify_web.saved_tracks(http, limit, offset)

    async def recent(self, http, limit=10, offset=0):
        return await spotify_web.recently_played(http, limit)  # Spotify keeps 50 and no more: nothing to skip

    async def top(self, http, kind="track", period="half_year", limit=10, offset=0):
        return await spotify_web.top(http, kind, period, limit, offset)

    async def items(self, http, id, limit=30, offset=0):
        return await spotify_web.playlist_items(http, id, limit, offset)
