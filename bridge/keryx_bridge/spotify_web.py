"""The bridge's own client of Spotify's Web API, read-only: it finds music and reads the user's library.

Nothing here plays. Play, pause, skip, seek and the queue go to the receiver on the speaker (music.py) and never
through the Web API; this module only answers "what is there to play", with Spotify URIs, which the receiver takes.

Two tokens, both of the developer app the settings name (SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET):
- the user's, from a sign-in in a browser (authorization code flow; `login` below), for the playlists and the saved
  tracks. It is kept with its refresh token in spotify.json beside the bridge's session file, mode 600, and read
  again whenever that file changes, so a running bridge takes a sign-in made from the command line. Spotify ends a
  sign-in 180 days after it was made, however often it was refreshed: then `login` again;
- the app's own (client credentials), kept in memory: with it search goes on working when nobody is signed in, and
  only the library calls fail, saying to sign in.

SPOTIFY_REDIRECT_URI (http://127.0.0.1:8888/callback) must be one of the app's Redirect URIs in Spotify's dashboard,
character for character. Only read scopes are asked for (SCOPES). SPOTIFY_MARKET, a country's two letters, is for
search without a sign-in: Spotify then leaves out what cannot be played there (signed in, it goes by the user's
country by itself).

The calls are `search`, `playlists`, `playlist_items` and `saved_tracks`. Each takes an aiohttp session and answers
with a short list of plain dicts for a voice model to read and the music module to play:

    {"id": "spotify:track:<ID>", "kind": "track", "title": …, "artist": …, "album": …}
    {"id": "spotify:album:<ID>", "kind": "album", "title": …, "artist": …, "year": …}
    {"id": "spotify:artist:<ID>", "kind": "artist", "title": …}
    {"id": "spotify:playlist:<ID>", "kind": "playlist", "title": …, "owner": …, "tracks": how many}

Whatever goes wrong is a SpotifyError with a sentence a person can act on, never Spotify's raw answer.

From the command line (keryx-bridge spotify …, or python -m keryx_bridge.spotify_web …):

    login                 sign in: prints the address to open, then takes Spotify's redirect, or the address the
                          browser was sent to, pasted here (a machine reached over ssh)
    status                whether the app's keys are set and work, and whether the user is signed in
    logout                forget the sign-in
    search WORDS…         [--kinds track,album,artist,playlist] [--limit N]
    playlists | saved     the user's playlists, their saved tracks [--limit N] [--offset N]
    items PLAYLIST        a playlist's tracks [--limit N] [--offset N]
"""

import argparse
import asyncio
import base64
import json
import os
import re
import secrets
import sys
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import aiohttp
from aiohttp import web

from .voice import CONFIG, env, log, state_file

ACCOUNTS = "https://accounts.spotify.com"
API = "https://api.spotify.com/v1"
REDIRECT_URI = "http://127.0.0.1:8888/callback"  # what the app was registered with (bridge/README.md, "Spotify")
SCOPES = ("playlist-read-private", "playlist-read-collaborative", "user-library-read",
          "user-read-recently-played", "user-top-read")  # the last two: what was played last, and what is played most
PERIODS = {"month": "short_term", "half_year": "medium_term", "year": "long_term"}  # Spotify's own three
LISTENED = 10  # of what was played last or most, when nobody says how many: a model told to play them queues each
KINDS = ("track", "album", "artist", "playlist")
TIMEOUT = 10.0  # s for an answer
EARLY = 60  # s before its end that a token is renewed
SEARCH_LIMIT = 10  # results of one kind that Spotify gives at most (50 until February 2026)
PAGE_LIMIT = 50  # playlists, a playlist's items, saved tracks, what was played last, what is played most
LOGIN_WAIT = 300  # s `login` waits for the redirect or the pasted address
SIGN_IN_DAYS = 180  # Spotify's limit on a refresh token, counted from the sign-in
LOGIN_COMMAND = "keryx-bridge spotify login"


class SpotifyError(Exception):
    """What went wrong, as a sentence to act on.

    `sign_in`: the user signing in would mend it; `retry_after`: seconds to wait, when Spotify limits the requests
    (nothing is asked of it until then); `status`: Spotify's HTTP status, if it answered; `reason`: its own word
    for the error, if it gave one.
    """

    def __init__(self, message, *, status=None, retry_after=None, sign_in=False, reason=None):
        super().__init__(message)
        self.status, self.retry_after, self.sign_in, self.reason = status, retry_after, sign_in, reason


class Page(list):
    """What a call found, with `total`: how many there are in all, of which this is a part."""

    total = None


def clip(text, limit=200):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit] + " …"


def store_path():
    return state_file().with_name("spotify.json")


def redirect_uri():
    return env("SPOTIFY_REDIRECT_URI", REDIRECT_URI)


def keys():
    """(client id, client secret) of the developer app."""
    found = env("SPOTIFY_CLIENT_ID", ""), env("SPOTIFY_CLIENT_SECRET", "")
    if not all(found):
        raise SpotifyError("SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET are not set: put the keys of the Spotify "
                           f"developer app into {CONFIG or '~/.config/keryx/bridge.env'}")
    return found


class Tokens:
    """The user's sign-in as the file has it, and the app's own token."""

    def __init__(self):
        self.lock = asyncio.Lock()  # one request for a token at a time, whoever wants it
        self.stamp = None  # of the file `user` was read from
        self.user = {}  # access_token, refresh_token, expires_at, scope, signed_in_at; or lapsed
        self.app = None  # (token, when it ends)
        self.limited_until = 0.0  # monotonic: Spotify said to wait till then

    def read(self):
        """The file's content, read again when another process has written it."""
        path = store_path()
        try:
            stamp = (path, path.stat().st_mtime_ns)
        except OSError:
            stamp = None
        if stamp != self.stamp:
            self.stamp, self.user = stamp, {}
            if stamp is not None:
                try:
                    kept = json.loads(path.read_text())
                    self.user = kept if isinstance(kept, dict) else {}
                except (OSError, ValueError) as e:
                    log(f"Spotify: {path} is not used: {e}")
        return self.user

    def write(self, kept):
        """Atomically, and never readable by others: a refresh token is the user's library for six months."""
        path = store_path()
        temporary = path.with_name(path.name + ".tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as file:
                os.fchmod(fd, 0o600)  # also when the file was left there with another mode
                file.write(json.dumps(kept, indent=1) + "\n")
            os.replace(temporary, path)
            self.stamp, self.user = (path, path.stat().st_mtime_ns), kept
        except OSError as e:
            self.user = kept  # good for this process, at least
            log(f"Spotify: the sign-in was not saved to {path} ({e!r}): it lasts until this program ends")

    def forget(self):
        store_path().unlink(missing_ok=True)
        self.stamp, self.user = None, {}


tokens = Tokens()


def waiting(seconds):
    return f"{seconds} s" + (f" ({seconds / 3600:.1f} h)" if seconds >= 3600 else "")


def limited(retry_after, answer):
    """The error for a 429, with how long Spotify says to wait. A burst of requests is forgiven in seconds; the
    quota, which all the apps of one developer account share, can take hours."""
    error = answer.get("error") if isinstance(answer, dict) else None
    reason = error.get("reason") if isinstance(error, dict) else None
    what = ("the Spotify developer account's quota of requests is used up" if reason == "QUOTA_EXCEEDED" else
            "Spotify limits the requests")
    try:
        seconds = max(1, int(float(retry_after)))
    except ValueError:
        return SpotifyError(f"{what}: try again later", status=429, reason=reason)
    tokens.limited_until = time.monotonic() + seconds
    return SpotifyError(f"{what}: try again in {waiting(seconds)}", status=429, retry_after=seconds, reason=reason)


async def token_request(http, form):
    """An answer of Spotify's token endpoint with an access token in it."""
    client_id, client_secret = keys()
    try:
        basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
        async with http.post(f"{ACCOUNTS}/api/token", data=form, headers={"Authorization": f"Basic {basic}"},
                             timeout=aiohttp.ClientTimeout(total=TIMEOUT)) as resp:
            status, retry_after = resp.status, resp.headers.get("Retry-After", "")
            try:
                answer = json.loads(await resp.text())
            except ValueError:
                answer = None
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
        raise SpotifyError(f"Spotify's sign-in does not answer ({clip(e) or type(e).__name__})") from None
    if status == 429:
        raise limited(retry_after, answer)
    if status == 200 and isinstance(answer, dict) and answer.get("access_token"):
        return answer
    # only Spotify's own words for the error: the rest of an answer may hold a token
    reason = str(answer.get("error") or "") if isinstance(answer, dict) else ""
    said = clip(answer.get("error_description") or reason) if isinstance(answer, dict) else ""
    if reason == "invalid_client":
        raise SpotifyError("Spotify does not know the app's keys: check SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET",
                           status=status, reason=reason)
    if status >= 500:
        raise SpotifyError(f"Spotify's sign-in has trouble of its own (HTTP {status})", status=status)
    raise SpotifyError(f"Spotify refused the sign-in: {said or f'HTTP {status}'}", status=status, reason=reason)


def ends(answer):
    return time.time() + float(answer.get("expires_in") or 3600)


def not_signed_in(kept):
    lapsed = "the sign-in to Spotify has ended" if kept.get("lapsed") else "nobody is signed in to Spotify"
    return SpotifyError(f"{lapsed}, so the user's library cannot be read: run `{LOGIN_COMMAND}` on the bridge's "
                        "machine", sign_in=True)


async def user_token(http, rejected=None):
    """The user's access token: renewed when it has run out, or when it is `rejected`, the one Spotify refused."""
    async with tokens.lock:
        for again in (True, False):
            kept = tokens.read()
            token = kept.get("access_token")
            # a refusal that comes late, for a token that has been replaced since, costs nothing
            if token and token != rejected and time.time() < float(kept.get("expires_at") or 0) - EARLY:
                return token
            if not kept.get("refresh_token"):
                raise not_signed_in(kept)
            try:
                answer = await token_request(http, {"grant_type": "refresh_token",
                                                    "refresh_token": kept["refresh_token"]})
            except SpotifyError as e:
                if e.reason != "invalid_grant":
                    raise
                # the refresh token is no good: unless another process has just replaced it, the sign-in is over
                if again and tokens.read().get("refresh_token") not in (None, kept["refresh_token"]):
                    continue
                log(f"Spotify: the sign-in has ended ({e}): search goes on, the user's library needs "
                    f"`{LOGIN_COMMAND}`")
                tokens.write({"lapsed": time.time()})
                raise not_signed_in(tokens.user) from None
            if tokens.read().get("refresh_token") != kept["refresh_token"]:
                # signed out, or in anew, by `keryx-bridge spotify …` while Spotify answered: that is not undone
                log("Spotify: the sign-in changed while its token was being renewed: the renewal is dropped")
                if again:
                    continue
                raise not_signed_in(tokens.read())
            if answer.get("refresh_token") and answer["refresh_token"] != kept["refresh_token"]:
                log("Spotify: a new refresh token came with the access token, and is kept")
            tokens.write(kept | {"access_token": answer["access_token"], "expires_at": ends(answer),
                                 "refresh_token": answer.get("refresh_token") or kept["refresh_token"],
                                 "scope": answer.get("scope") or kept.get("scope") or ""})
            return answer["access_token"]


async def app_token(http, rejected=None):
    """The app's own access token, which sees Spotify's catalogue and nobody's library."""
    async with tokens.lock:
        if tokens.app and tokens.app[0] != rejected and time.time() < tokens.app[1] - EARLY:
            return tokens.app[0]
        answer = await token_request(http, {"grant_type": "client_credentials"})
        tokens.app = (answer["access_token"], ends(answer))
        return tokens.app[0]


async def get(http, path, params, user):
    """Spotify's answer to one request, as the user when `user`; else as the user if signed in, so that Spotify
    leaves out what their country cannot play, and as the app if not."""
    if (wait := tokens.limited_until - time.monotonic()) > 0:
        seconds = int(wait) + 1
        raise SpotifyError(f"Spotify limits the requests: try again in {waiting(seconds)}", status=429,
                           retry_after=seconds)
    rejected = None
    for again in (True, False):
        as_user = True
        try:
            token = await user_token(http, rejected)
        except SpotifyError as e:
            if user or e.status == 429:  # told to wait: the app's token is no way round that
                raise
            as_user, token = False, await app_token(http, rejected)
        try:
            async with http.get(API + path, params=params, headers={"Authorization": f"Bearer {token}"},
                                timeout=aiohttp.ClientTimeout(total=TIMEOUT)) as resp:
                status, retry_after = resp.status, resp.headers.get("Retry-After", "")
                try:
                    answer = json.loads(await resp.text())
                except ValueError:
                    answer = None
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            raise SpotifyError(f"Spotify does not answer ({clip(e) or type(e).__name__})") from None
        if status == 429:
            raise limited(retry_after, answer)
        if status == 401 and again:  # the token ended sooner than it said, or was withdrawn: one more try
            rejected = token
            continue
        break
    if status == 200 and isinstance(answer, dict):
        return answer
    error = answer.get("error") if isinstance(answer, dict) else None
    said = clip((error.get("message") if isinstance(error, dict) else error) or "")
    if status == 401:
        if as_user:
            raise SpotifyError(f"Spotify does not take the user's sign-in ({said or 'HTTP 401'}): run "
                               f"`{LOGIN_COMMAND}` again", status=status, sign_in=True)
        raise SpotifyError(f"Spotify does not take the app's token ({said or 'HTTP 401'})", status=status)
    if status == 403:
        raise SpotifyError(f"Spotify does not allow it: {said or 'HTTP 403'}", status=status,
                           sign_in=as_user and "scope" in said.lower())
    if status == 404:
        raise SpotifyError(f"Spotify has no such thing ({said or 'HTTP 404'})", status=status)
    if status >= 500:
        raise SpotifyError(f"Spotify has trouble of its own (HTTP {status})", status=status)
    raise SpotifyError(f"Spotify refused the request: {said or f'HTTP {status}'}", status=status)


def names(people):
    return ", ".join(person["name"] for person in people or [] if isinstance(person, dict) and person.get("name"))


def compact(item):
    """One of Spotify's objects as the few words worth reading, or None for what the receiver cannot play (a track
    that is gone, a file of the user's own computer)."""
    if not isinstance(item, dict) or item.get("is_local") or not str(item.get("uri") or "").startswith("spotify:"):
        return None
    kind = item.get("type") or item["uri"].split(":")[1]
    more = {}
    if kind == "track":
        more = {"artist": names(item.get("artists")), "album": (item.get("album") or {}).get("name")}
    elif kind == "album":
        more = {"artist": names(item.get("artists")), "year": str(item.get("release_date") or "")[:4]}
    elif kind == "playlist":
        # `items` since February 2026, `tracks` before
        count = (item.get("items") or item.get("tracks") or {}).get("total")
        more = {"owner": (item.get("owner") or {}).get("display_name"), "tracks": count}
    elif kind == "episode":
        more = {"show": (item.get("show") or {}).get("name")}
    return {"id": item["uri"], "kind": kind, "title": item.get("name") or "",
            **{key: value for key, value in more.items() if value not in (None, "")}}


def within(value, low, high):
    try:
        return min(max(int(value), low), high)
    except (TypeError, ValueError):
        return low


def page(data, entries):
    found = Page(item for entry in entries if (item := compact(entry)))
    found.total = data.get("total") if isinstance(data.get("total"), int) else None
    return found


async def search(http, query, kinds=("track",), limit=3):
    """Up to `limit` (1–10) of every kind asked for, in the order of `kinds`. The query goes to Spotify as it is, so
    its own filters work: `artist:`, `album:`, `track:`, `year:1990-1999`, `genre:`. Needs no sign-in."""
    query = " ".join(str(query or "").split())
    kinds = [kind.strip() for kind in (kinds.split(",") if isinstance(kinds, str) else kinds) if kind.strip()]
    if not query:
        raise SpotifyError("nothing to search for: the query is empty")
    if not kinds or any(kind not in KINDS for kind in kinds):
        raise SpotifyError(f"search finds these kinds: {', '.join(KINDS)}; not {', '.join(kinds) or 'nothing'}")
    params = {"q": query, "type": ",".join(kinds), "limit": within(limit, 1, SEARCH_LIMIT)}
    if market := env("SPOTIFY_MARKET", ""):
        params["market"] = market
    data = await get(http, "/search", params, user=False)
    return [item for kind in dict.fromkeys(kinds) for found in (data.get(f"{kind}s") or {}).get("items") or []
            if (item := compact(found))]


async def playlists(http, limit=20, offset=0):
    """The user's playlists, their own and those they follow."""
    data = await get(http, "/me/playlists", {"limit": within(limit, 1, PAGE_LIMIT),
                                             "offset": within(offset, 0, 100000)}, user=True)
    return page(data, data.get("items") or [])


async def playlist_items(http, playlist_id, limit=30, offset=0):
    """The tracks of a playlist, given as its id here (`spotify:playlist:<ID>`), its bare ID or its address.

    Since February 2026 Spotify tells the tracks only of the user's own playlists (and refuses its editorial ones
    altogether); any playlist can still be played whole, by its id."""
    match = re.fullmatch(r"(?:spotify:playlist:|https://open\.spotify\.com/(?:[\w-]+/)*playlist/)?([A-Za-z0-9]+)"
                         r"(?:\?.*)?", str(playlist_id or "").strip())
    if not match:
        raise SpotifyError(f"not a playlist: {clip(playlist_id, 80)!r}; its id looks like spotify:playlist:<ID>")
    try:
        data = await get(http, f"/playlists/{match[1]}/items",
                         {"limit": within(limit, 1, PAGE_LIMIT), "offset": within(offset, 0, 100000)}, user=True)
    except SpotifyError as e:
        if e.status in (403, 404) and not e.sign_in:
            raise SpotifyError("Spotify does not tell this playlist's tracks: it does so only for the user's own "
                               f"playlists. The playlist can still be played whole ({e})", status=e.status) from None
        raise
    # `item` since February 2026, `track` before
    return page(data, [(entry or {}).get("item") or (entry or {}).get("track") for entry in data.get("items") or []])


async def saved_tracks(http, limit=20, offset=0):
    """The user's saved ("liked") tracks, the latest first."""
    data = await get(http, "/me/tracks", {"limit": within(limit, 1, PAGE_LIMIT),
                                          "offset": within(offset, 0, 100000)}, user=True)
    return page(data, [(entry or {}).get("track") for entry in data.get("items") or []])


def covered(scope, what):
    """Raises when the sign-in as it stands was made before `scope` was asked for: Spotify would refuse the request,
    and only a new sign-in mends it."""
    kept = tokens.read()
    had = str(kept.get("scope") or "").split()
    if kept.get("refresh_token") and had and scope not in had:
        raise SpotifyError(f"the sign-in to Spotify was made before the speaker could read {what}: run "
                           f"`{LOGIN_COMMAND}` again on the bridge's machine", sign_in=True)


async def recently_played(http, limit=LISTENED):
    """The tracks the user played last, the latest first and each once. Spotify keeps the last 50 plays, of every
    device of the account, not of this speaker alone, and no podcasts; it has no more to page through."""
    covered("user-read-recently-played", "what was played last")
    data = await get(http, "/me/player/recently-played", {"limit": PAGE_LIMIT}, user=True)
    seen, tracks = set(), []
    for entry in data.get("items") or []:
        track = (entry or {}).get("track")
        if isinstance(track, dict) and track.get("uri") not in seen:
            seen.add(track.get("uri"))
            tracks.append(track)
    return page({}, tracks[:within(limit, 1, PAGE_LIMIT)])


async def top(http, kind="track", period="half_year", limit=LISTENED, offset=0):
    """What the user plays most, the most played first: tracks or artists (`kind`), over about the last four weeks
    ("month"), six months ("half_year") or year ("year"), by Spotify's own count."""
    if kind not in ("track", "artist"):
        raise SpotifyError(f"Spotify tells the tracks and the artists played most; not {clip(kind, 40)!r}")
    if period not in PERIODS:
        raise SpotifyError(f"period is one of {', '.join(PERIODS)}; not {clip(period, 40)!r}")
    covered("user-top-read", "what is played most")
    data = await get(http, f"/me/top/{kind}s", {"time_range": PERIODS[period], "limit": within(limit, 1, PAGE_LIMIT),
                                                "offset": within(offset, 0, 100000)}, user=True)
    return page(data, data.get("items") or [])


def status():
    """What there is to work with, without asking Spotify and with no secret in it."""
    kept = tokens.read()
    since = kept.get("signed_in_at")
    return {"keys": bool(env("SPOTIFY_CLIENT_ID", "") and env("SPOTIFY_CLIENT_SECRET", "")),
            "redirect_uri": redirect_uri(), "store": str(store_path()),
            "signed_in": bool(kept.get("refresh_token")), "lapsed": bool(kept.get("lapsed")),
            "scopes": str(kept.get("scope") or "").split(),
            # asked for now and not part of a sign-in made earlier (one that names its scopes at all)
            "missing": [scope for scope in SCOPES if kept.get("scope") and scope not in str(kept["scope"]).split()],
            "signed_in_at": since, "until": since + SIGN_IN_DAYS * 86400 if since else None}


def authorize_url(state):
    """Where the user signs in and lets the app read their library."""
    return f"{ACCOUNTS}/authorize?" + urlencode({"client_id": keys()[0], "response_type": "code",
                                                 "redirect_uri": redirect_uri(), "scope": " ".join(SCOPES),
                                                 "state": state})


def redirected(text, state):
    """The code out of the address Spotify sent the browser to, or out of that address's query alone."""
    text = str(text).strip()
    query = parse_qs(urlsplit(text).query if re.match(r"\w+://", text) else text.partition("?")[2] or text)
    error = query.get("error")
    if not error and not query.get("code"):
        raise SpotifyError("there is no code in that: paste the whole address the browser was sent to, "
                           f"{redirect_uri()}?code=…")
    if query.get("state", [""])[0] != state:  # before a refusal too: one that is not this sign-in's does not end it
        raise SpotifyError("that address belongs to another sign-in: open the address printed above again")
    if error:
        raise SpotifyError(f"Spotify did not sign in: {clip(error[0], 80)}", reason="denied")
    return query["code"][0]


async def sign_in(http, code):
    """Trades the code of a redirect for the user's tokens, and keeps them."""
    answer = await token_request(http, {"grant_type": "authorization_code", "code": code,
                                        "redirect_uri": redirect_uri()})
    if not answer.get("refresh_token"):
        raise SpotifyError("Spotify gave no refresh token with the sign-in")
    async with tokens.lock:
        tokens.write({"access_token": answer["access_token"], "expires_at": ends(answer),
                      "refresh_token": answer["refresh_token"], "scope": answer.get("scope") or "",
                      "signed_in_at": time.time()})


async def login(http, wait=LOGIN_WAIT):
    """The sign-in from a terminal: prints the address to open and waits for Spotify's redirect.

    The redirect goes to SPOTIFY_REDIRECT_URI, a port of the machine the browser runs on. When that is this machine
    (or the port is forwarded here: ssh -L), the listener below takes it. When it is not, the browser shows that
    it cannot open the page, with the code in its address bar: that address, pasted here, does the same.
    """
    state = secrets.token_urlsafe(24)
    url = authorize_url(state)
    loop, landed = asyncio.get_running_loop(), asyncio.Queue()  # (whether pasted, the address or its query)
    target, runner, listening = urlsplit(redirect_uri()), None, False
    if target.scheme == "http" and target.hostname in ("127.0.0.1", "::1", "localhost") and target.port:
        async def callback(request):
            if request.path != (target.path or "/"):
                return web.Response(status=404, text="not the sign-in's address\n")
            try:
                redirected(request.query_string, state)
            except SpotifyError as e:
                if e.reason != "denied":  # not ours: the sign-in goes on waiting
                    return web.Response(status=400, text=f"Keryx: {e}\n")
                text = f"Keryx: {e}. This tab can be closed.\n"
            else:
                text = "Keryx has Spotify's answer: the terminal says how it went. This tab can be closed.\n"
            landed.put_nowait((False, request.query_string))
            return web.Response(text=text)

        runner = web.ServerRunner(web.Server(callback))
        await runner.setup()
        try:
            await web.TCPSite(runner, target.hostname, target.port).start()
            listening = True
        except OSError as e:
            print(f"(cannot listen on {target.netloc}: {e.strerror or e}; paste the address instead)")

    def pasted():
        try:
            for line in sys.stdin:
                if line.strip():
                    loop.call_soon_threadsafe(landed.put_nowait, (True, line))
        except (OSError, ValueError, RuntimeError):  # stdin is closed, or the sign-in is over
            pass

    print(f"Open this address in a browser and sign in to Spotify as the speaker's owner:\n\n{url}\n")
    print(f"Spotify then sends the browser to {redirect_uri()}?code=…")
    if listening:
        print(f"- a browser on this machine (or with that port forwarded: ssh -L {target.port}:{target.netloc} "
              "<this machine>): the sign-in finishes by itself;")
        print("- a browser elsewhere: it cannot open that page. Copy the address from its address bar, paste it "
              "here and press Enter.")
    else:
        print("The browser cannot open that page: copy the address from its address bar, paste it here and press "
              "Enter.")
    sys.stdout.flush()  # over ssh without a terminal, stdout is a pipe: the address must not wait in a buffer
    threading.Thread(target=pasted, daemon=True).start()  # a daemon: a read of stdin cannot be cancelled
    deadline = time.monotonic() + wait
    try:
        while True:
            try:
                by_hand, text = await asyncio.wait_for(landed.get(), max(deadline - time.monotonic(), 0))
            except asyncio.TimeoutError:
                raise SpotifyError(f"nobody signed in within {wait / 60:.2g} minutes: run it again") from None
            try:
                code = redirected(text, state)
                break
            except SpotifyError as e:
                if not by_hand or e.reason == "denied":
                    raise
                print(e, flush=True)
    finally:
        if runner is not None:
            await runner.cleanup()
    await sign_in(http, code)


def described(item):
    """A found thing as a line of text."""
    by = item.get("artist") or item.get("owner") or item.get("show")
    more = [f"album {item['album']!r}" if item.get("album") else "", item.get("year", ""),
            f"{item['tracks']} tracks" if "tracks" in item else ""]
    return (f"{item['id']}  {item['kind']}: {item['title']!r}" + (f" by {by}" if by else "")
            + "".join(f", {word}" for word in more if word))


def day(moment):
    return time.strftime("%Y-%m-%d", time.localtime(moment))


async def command(args):
    """One command of the command line; what the process exits with."""
    async with aiohttp.ClientSession() as http:
        if args.command == "login":
            await login(http, args.wait)
            print(f"signed in: the playlists and saved tracks can be read until about {day(status()['until'])} "
                  f"(Spotify ends a sign-in after {SIGN_IN_DAYS} days). A running bridge takes it by itself.")
        elif args.command == "logout":
            tokens.forget()
            print(f"signed out: {store_path()} is gone. Search still works. To withdraw the app's access at Spotify "
                  "too: spotify.com/account/apps")
        elif args.command == "status":
            known, fine = status(), True
            print(f"settings: {CONFIG or 'none found'}")
            print(f"redirect URI: {known['redirect_uri']} (must be among the app's Redirect URIs at Spotify)")
            try:
                await app_token(http)
                print("app keys: set, and Spotify takes them: search works")
            except SpotifyError as e:
                print(f"app keys: {'set, but ' if known['keys'] else ''}{e}")
                fine = False
            if known["signed_in"]:
                until = f", until about {day(known['until'])}" if known["until"] else ""
                print(f"sign-in: kept in {known['store']}{until}; scopes: {' '.join(known['scopes']) or 'unknown'}")
                if known["missing"]:
                    print(f"sign-in: made before the speaker asked for {', '.join(known['missing'])}: run "
                          f"`{LOGIN_COMMAND}` again for what was played last and what is played most")
                try:
                    print(f"library: Spotify answers, {(await playlists(http, limit=1)).total} playlists")
                except SpotifyError as e:
                    print(f"library: {e}")
                    fine = False
            else:
                print(f"sign-in: {'has ended' if known['lapsed'] else 'none'}: the playlists and saved tracks "
                      f"need `{LOGIN_COMMAND}`")
                fine = False
            return 0 if fine else 1
        else:
            if args.command == "search":
                found = await search(http, " ".join(args.words), args.kinds, args.limit)
            elif args.command == "playlists":
                found = await playlists(http, args.limit, args.offset)
            elif args.command == "saved":
                found = await saved_tracks(http, args.limit, args.offset)
            else:
                found = await playlist_items(http, args.playlist, args.limit, args.offset)
            if args.json:
                print(json.dumps(found, ensure_ascii=False, indent=1))
            else:
                for item in found:
                    print(described(item))
                if getattr(found, "total", None) is not None:
                    print(f"({len(found)} from {args.offset + 1} on, of {found.total})" if found else
                          f"(nothing from {args.offset + 1} on, of {found.total})")
                elif not found:
                    print("(nothing found)")
    return 0


def main(argv, prog="keryx-bridge spotify"):
    """The command line; returns what to exit with."""
    parser = argparse.ArgumentParser(prog=prog, description="The bridge's read-only use of Spotify's Web API: the "
                                     "sign-in for the user's library, and what search and the library answer.")
    commands = parser.add_subparsers(dest="command", required=True, metavar="login|status|logout|search|playlists|"
                                     "saved|items")
    sub = commands.add_parser("login", help="sign in as the user, for their playlists and saved tracks")
    sub.add_argument("--wait", type=float, default=LOGIN_WAIT, help="s to wait for the sign-in (%(default)s)")
    commands.add_parser("status", help="whether the app's keys work and the user is signed in (exits 0 if both)")
    commands.add_parser("logout", help="forget the sign-in")
    lists = {"search": "search Spotify (no sign-in needed)", "playlists": "the user's playlists",
             "saved": "the user's saved tracks", "items": "a playlist's tracks"}
    for name, text in lists.items():
        sub = commands.add_parser(name, help=text)
        if name == "search":
            sub.add_argument("words", nargs="+", help="the query; Spotify's filters work: artist:, album:, year:")
            sub.add_argument("--kinds", default="track", help=f"{','.join(KINDS)} (%(default)s)")
            sub.add_argument("--limit", type=int, default=3, help=f"of each kind, up to {SEARCH_LIMIT} (%(default)s)")
            sub.set_defaults(offset=0)
        else:
            if name == "items":
                sub.add_argument("playlist", help="spotify:playlist:<ID>, the bare ID or the playlist's address")
            sub.add_argument("--limit", type=int, default=30 if name == "items" else 20,
                             help=f"up to {PAGE_LIMIT} (%(default)s)")
            sub.add_argument("--offset", type=int, default=0, help="how many to skip (%(default)s)")
        sub.add_argument("--json", action="store_true", help="as the calls return it")
    args = parser.parse_args(argv)
    try:
        return asyncio.run(command(args))
    except SpotifyError as e:
        print(f"Spotify: {e}" if not str(e).startswith(("Spotify", "SPOTIFY")) else str(e), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], prog="python -m keryx_bridge.spotify_web"))
