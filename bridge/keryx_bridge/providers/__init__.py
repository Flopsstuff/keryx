"""Music providers: whatever can play music on this machine, each behind the same few questions and orders.

The music module (music.py) owns the channel to the board and knows nothing of any one player. What plays, what can
be found to play and the orders to it go through the providers that are on (`providers` in the [music] table of the
settings file, keryx.toml, in order of preference), each an object of a class here:

    spotify.py   Spotify: its Connect receiver on this machine for everything that plays, Spotify's Web API
                 (spotify_web.py, read-only) for search and the user's library
    mpris.py     any MPRIS player on the session bus: what it plays, pause, resume, next, previous

A provider has a `name`, which is also the prefix of its ids (`spotify:track:…`; an mpd track would be `mpd:…`), so
an id alone says whom to ask to play it. It says what it can do (`can`, of the words below): not every provider can
search, has a library or a queue, or can seek, repeat or shuffle. The least it does is tell what it plays when the
stream that sounds is its own, and pause, resume and skip it.

What a provider holds (`now()`, and what `owns()` and `resumable()` answer) is a plain dict, each key only when it
is known:

    {"status": "playing"|"paused"|…, "title", "artist", "album", "position_s", "duration_s", "player", "uri",
     "context"}

and beside them keys that are the provider's own business and never told on (PRIVATE): "active" is False when what
it tells of is not this speaker's to play (Spotify tells of the account's playback, which may be on a phone; a
provider with no such notion leaves it out), "guess" is True when it is not sure the stream is its own. The music
module hands such a dict back as `whose` with the order that follows, which is how a provider of several players
(MPRIS) knows which of them was meant.

What is found (`search()`, the library) are lists of plain dicts as spotify_web.py returns them: {"id", "kind",
"title", …}, with "kind" one of KINDS where it can be; the id starts with the provider's name. A list may carry
`total`, how many there are in all. These calls take the aiohttp session of the music module, may take as long as
the provider's `timeout` and raise with a sentence a person can act on; the music module asks every provider at once
and names the ones that failed.

Orders (`control()`, `play()`) never raise for what the player does: they answer in a few words a model can pass
on, {"status": "paused", "title": …} or {"error": …}, and an order the provider cannot carry out is answered in words
too (`refusal()`).

To add a provider: a module here with a subclass of Provider, listed in KNOWN at the end of this file. What such a
provider decides for itself: what its ids are after the prefix (`id_of()`: a file's path, a URI), how it knows its
own stream among those PipeWire shows (the program's name, a process id), which kinds its search has, what "saved"
and "playlists" mean where there is no account, and whether it has anything like "active" at all (without it, what
it holds is this speaker's).
"""

import asyncio
import time

INFO_TIMEOUT_S = 1.5  # for a program that is asked (pw-dump, busctl, a player's control) to answer
SETTLE_S = 2.5  # how long an order to a player may take to show in what it says of itself

# what a provider can do beyond the least (tell what its own stream plays; pause, resume, next, previous): `can`
SEARCH = "search"  # find music by words: search()
LIBRARY = "library"  # the user's own music: playlists(), saved(), items(); what they listen to: recent(), top()
# what the music module tells of a library: "items" of a playlist, by its id; "recent", what was played last; the
# two "top_…", what is played most, as a kind of top()
LIBRARY_PARTS = ("playlists", "saved", "items", "recent", "top_tracks", "top_artists")
TOP = {"top_tracks": "track", "top_artists": "artist"}
PERIODS = ("month", "half_year", "year")  # over how long top() counts; the middle one when nobody says
PLAY = "play"  # play what an id names, now or after what plays: play()
QUEUE = "queue"  # tell what comes after the current track: queue()
PAUSED = "paused"  # knows, while nothing sounds, of a track it holds paused for this speaker: now() with no stream
SEEK = "seek"  # move within the track
REPEAT = "repeat"  # repeat the track, or the album or playlist
SHUFFLE = "shuffle"
ABILITIES = (SEARCH, LIBRARY, PLAY, QUEUE, PAUSED, SEEK, REPEAT, SHUFFLE)
# what control() takes from every provider. "stop" is the user being done with the music: a provider that can
# only pause pauses, and the music module then no longer tells of what is held paused (Music.stop)
ORDERS = ("pause", "resume", "stop", "next", "previous")
# and the orders only some take, with the ability each needs; "seek" comes with a value, the position in seconds
NEEDS = {"shuffle_on": SHUFFLE, "shuffle_off": SHUFFLE, "repeat_off": REPEAT, "repeat_all": REPEAT,
         "repeat_one": REPEAT, "seek": SEEK}
KINDS = ("track", "album", "artist", "playlist")  # what can be searched for, where a provider has it
# of what a provider holds: its own business, not for now_playing
PRIVATE = ("pid", "bus", "status", "active", "can", "shuffle", "repeat", "context_uri", "guess")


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


async def settled(look, done):
    """Asks `look` until `done` holds of its answer, for SETTLE_S; the last answer either way."""
    until = time.monotonic() + SETTLE_S
    while True:
        state = await look()
        if (state is not None and done(state)) or time.monotonic() > until:
            return state
        await asyncio.sleep(0.15)


def named(player):
    """The track a player holds, for the answer to an order: its title, artist and album."""
    return {k: player[k] for k in ("title", "artist", "album") if player and player.get(k)}


def clock(seconds):
    """A position or a length in a track, as it is said: 1:23, 1:02:03."""
    return f"{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}" if seconds >= 3600 \
        else f"{seconds // 60}:{seconds % 60:02d}"


class Provider:
    """What the music module needs of anything that can play here. A subclass fills in what it can do; whatever it
    leaves as it is here is answered as "cannot"."""

    name = ""  # also the prefix of its ids: "spotify" for spotify:track:…
    label = ""  # its name for people: the "app" of a track it holds paused, and in the answers' sentences
    player = "this player"  # what takes its orders, for the words of an answer: "<player> cannot seek from here"
    ids = ""  # what its ids look like, for the error that says so: "a Spotify URI such as spotify:track:<ID>"
    can = frozenset()  # of ABILITIES
    timeout = 6.0  # s that search() and the library calls may take before the music module goes on without them

    @classmethod
    def here(cls):
        """None when it can work on this machine, else why not, in words for an answer. By default the providers
        that are on are the ones that can."""
        return None

    @classmethod
    def id_of(cls, text):
        """The provider's id from what was given (an id, or whatever else names a thing of its own, such as a
        link), or None when it is not one of its ids."""
        text = str(text or "").strip()
        return text if cls.name and text.startswith(cls.name + ":") and len(text) > len(cls.name) + 1 else None

    def refusal(self, action):
        """The answer to an order it cannot carry out."""
        return {"error": f"{self.player} cannot {action.replace('_', ' ')} from here"}

    async def owns(self, stream):
        """Whether a stream PipeWire shows playing into the sink is this provider's own (`stream` is what
        music.linked() says of it: "app", "pid", "binary", "title", …): None when it is not, else a dict, empty
        or with what it holds, which comes back as `whose` to now() and control(). {"guess": True} in it when it
        is not sure: then a provider that is sure comes first."""
        return None

    async def now(self, whose=None):
        """What it holds now (the dict this module describes), or None. `whose`: what owns() answered, when the
        question is about the stream that sounds; without it, what it holds while nothing sounds (PAUSED)."""
        return whose or None

    async def resumable(self, last=None):
        """Nothing sounds: whether a "resume" (or any order) is for this provider, None or a dict as owns()
        answers, with {"guess": True} when the music may not be the speaker's. `last`: what owns() answered when
        its stream was the last to sound here, and then the question is whether that same music is what waits to
        be resumed."""
        return None

    async def queue(self, limit):
        """What it plays after the current track, in order, up to `limit`: [{"title", "artist", "uri", "from"}],
        or None when it does not tell (QUEUE)."""
        return None

    async def control(self, action, value=None, whose=None):
        """Carries out one of ORDERS or of NEEDS (`value`: the position in seconds, for "seek") and tells what
        came of it. `whose`: what owns() or resumable() answered just before."""
        return self.refusal(action)

    async def play(self, id, when="now"):
        """Plays what the id names, in place of what plays (`when` "now") or after it ("queue"), and tells what
        came of it (PLAY)."""
        return self.refusal("queue" if when == "queue" else "play")

    async def search(self, http, query, kinds=("track",), limit=3):
        """Up to `limit` of every kind asked for (SEARCH)."""
        raise NotImplementedError(f"{self.label or self.name} has no search")

    async def playlists(self, http, limit=20, offset=0):
        """The user's playlists (LIBRARY)."""
        raise NotImplementedError(f"{self.label or self.name} has no playlists")

    async def saved(self, http, limit=20, offset=0):
        """The user's saved tracks (LIBRARY)."""
        raise NotImplementedError(f"{self.label or self.name} has no saved tracks")

    async def recent(self, http, limit=10, offset=0):
        """The tracks the user played last, the latest first (LIBRARY). A provider that keeps no such list says so
        by not having this. Ten when nobody says how many, here and in top(): a voice model told to play them
        queues them one call each."""
        raise NotImplementedError(f"{self.label or self.name} does not tell what was played last")

    async def top(self, http, kind="track", period="half_year", limit=10, offset=0):
        """What the user plays most, the most played first: tracks or artists (`kind`), over one of PERIODS
        (LIBRARY)."""
        raise NotImplementedError(f"{self.label or self.name} does not tell what is played most")

    async def items(self, http, id, limit=30, offset=0):
        """The tracks of a playlist, by its id (LIBRARY)."""
        raise NotImplementedError(f"{self.label or self.name} does not tell what is in a playlist")


# the providers there are, by name, in the order they are preferred when the settings file does not say; at the
# end, since their modules take what is above from this one
from .mpris import Mpris  # noqa: E402
from .spotify import Spotify  # noqa: E402

KNOWN = {cls.name: cls for cls in (Spotify, Mpris)}
