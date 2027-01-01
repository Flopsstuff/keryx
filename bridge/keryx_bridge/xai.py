"""The bridge's own access to xAI for the live voice session: a sign-in to the xAI subscription, and the API key.

A live conversation (live.py) opens its WebSocket to xAI's Voice Agent API with a short-lived client secret, and
`client_secret()` here mints it, on one of two credentials:

- the xAI subscription (SuperGrok / X Premium+) the bridge is signed in to. The sign-in is OAuth's device-code flow
  (RFC 8628) at auth.x.ai: `keryx-bridge xai login` prints an address and a code, the owner approves it in a browser
  on any device, and the tokens are kept in a file of the bridge's own, `xai.json` beside its session file, for the
  owner only (0600). xAI registers no clients for others, so this is the public client of xAI's own Grok CLI, which
  has no secret: its id and scope are the defaults of two settings, should xAI change them;
- the API key `XAI_API_KEY`, billed by the minute: when there is no sign-in, or xAI does not take it (the
  subscription's limit, a sign-in it has ended, its servers away).

That is the order (`KERYX_XAI_AUTH=auto`); `subscription` or `api-key` there leaves one of them only. When neither
gives a secret, `XaiError` says what was tried and why each failed, in words for the log and the owner, with a
short `reason` for the bridge to pick what the speaker says.

Both credentials mint at the same place, `POST https://api.x.ai/v1/realtime/client_secrets`, as a plain bearer
token, and the session is `wss://api.x.ai/v1/realtime?model=…` with the subprotocol `xai-client-secret.<secret>`.
The subscription's chat completions go through the Grok CLI's proxy (cli-chat-proxy.grok.com, which wants that
CLI's headers), but the realtime API is not behind it: Hermes, which the bridge took its secrets from before, mints
on api.x.ai with the sign-in's token and no such header, and so does this. Nothing of Hermes is used here.

The access token is short-lived (Hermes has seen from a quarter of an hour to six hours) and the refresh token
replaces it: two minutes before it runs out, and once more when xAI refuses a token that looks good here (one it
has revoked, or one whose end the store does not know). Hermes renews an hour ahead, for users that go on working
with a token; here a token is used for one request, at once, and renewing a quarter-hour token an hour ahead would
be renewing it every time. xAI gives a new refresh token with a renewal and the old one is spent, so whatever the
token endpoint answers is stored before anything else, and one renewal runs at a time. The store is read anew for
every secret: a sign-in made by the command is seen by a running bridge at once, and a renewal by another process
is not lost.

Settings (bridge.env), all optional but the key for its own path:
  XAI_API_KEY          the API key
  KERYX_XAI_AUTH       auto | subscription | api-key
  KERYX_LIVE_MODEL     the realtime model, grok-voice-latest
  KERYX_XAI_CLIENT_ID, KERYX_XAI_SCOPE, KERYX_XAI_ISSUER   the sign-in's OAuth client, its scope, and the issuer
  KERYX_XAI_API        where secrets are minted and sessions held, https://api.x.ai/v1

  python -m keryx_bridge.xai login    sign in: prints the address and the code, waits for the approval
  python -m keryx_bridge.xai status   whether signed in, until when the access token lasts, whether a key is set
  python -m keryx_bridge.xai logout   forget the sign-in
  python -m keryx_bridge.xai secret [--auth auto|subscription|api-key]   mint a secret: says how, and how fast
"""

import argparse
import asyncio
import base64
import json
import os
import sys
import time
import urllib.parse

import aiohttp

from .voice import env, log, state_file

ISSUER = "https://auth.x.ai"
CLIENT_ID = "b1a00492-073a-47ea-816f-4c329264a828"  # xAI's Grok CLI, a public client: there is no secret to it
SCOPE = "openid profile email offline_access grok-cli:access api:access"  # offline_access is the refresh token
API = "https://api.x.ai/v1"
MODEL = "grok-voice-latest"
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
TIMEOUT = 10.0  # s for one answer of xAI; a secret is at worst a renewal, two mints and the key's mint
SECRET_SECONDS = 300  # the client secret only has to outlive the handshake
SKEW = 120  # s before its expiry that the access token is renewed
POLL = 5  # s between two questions of a sign-in under way unless xAI names another, and what `slow_down` adds
CODE_LASTS = 600  # s a sign-in's code is good for, unless xAI says
# how the mint may answer a token it no longer takes. Hermes renews on 401 and 403; a bearer xAI does not know at
# all gets 400 "Incorrect API key provided", and nothing else in the mint's request can be wrong, so 400 counts too
STALE = (400, 401, 403)
LOGIN = "run `keryx-bridge xai login`"
AUTHS = {"auto": ("subscription", "api-key"), "subscription": ("subscription",), "api-key": ("api-key",)}
NAMES = {"subscription": "the subscription", "api-key": "the API key"}
JSON = {"Accept": "application/json"}

RENEWING = asyncio.Lock()  # two conversations must not spend the same refresh token


class XaiError(Exception):
    """xAI gave no client secret, or no sign-in. str() is for the log and the owner; `reason` is for the program:
    `no-credentials` (nothing to ask with: not signed in, no key), `limit` (the subscription's or the key's limit
    is reached), `refused` (xAI does not take the credential) or `unreachable` (no answer, or xAI's own failure).
    From `client_secret()` it is the reason of the last credential that was asked with, and `tried` lists every
    one as (`subscription` or `api-key`, its reason, its words). `status` is xAI's HTTP status where there was one.
    """

    def __init__(self, reason, words, tried=(), status=None):
        super().__init__(words)
        self.reason = reason
        self.tried = list(tried)
        self.status = status


def clip(text, limit=200):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit] + " …"


def clock(when):
    return time.strftime("%Y-%m-%d %H:%M" if abs(when - time.time()) > 43200 else "%H:%M", time.localtime(when))


def issuer():
    return env("KERYX_XAI_ISSUER", ISSUER).strip().rstrip("/")


def api():
    return env("KERYX_XAI_API", API).strip().rstrip("/")


def auth_order(auth=None):
    """The credentials to ask with, in order: `auth`, else KERYX_XAI_AUTH. A word that is none of the three is
    taken as auto: a typo in a setting should not silence the speaker."""
    return AUTHS.get(str(auth or env("KERYX_XAI_AUTH", "auto")).strip().lower().replace("_", "-"), AUTHS["auto"])


def realtime_url(model):
    scheme, _, rest = api().partition("://")
    return f"{'ws' if scheme == 'http' else 'wss'}://{rest}/realtime?model={urllib.parse.quote(model, safe='')}"


def same_origin(url, other):
    try:
        one, two = urllib.parse.urlsplit(url), urllib.parse.urlsplit(other)
        return (one.scheme, one.hostname, one.port) == (two.scheme, two.hostname, two.port) and "@" not in one.netloc
    except (ValueError, AttributeError, TypeError):
        return False


async def ask(http, method, url, **how):
    """(status, the answer as JSON or None, the answer as text) of one request to xAI. Redirects are not followed:
    a token goes to the address it was meant for or nowhere."""
    try:
        async with http.request(method, url, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=TIMEOUT),
                                **how) as resp:
            text = await resp.text(errors="replace")
            try:
                return resp.status, json.loads(text), text
            except ValueError:
                return resp.status, None, text
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
        host = urllib.parse.urlsplit(url).hostname
        raise XaiError("unreachable", f"no answer from {host} ({clip(e) or type(e).__name__})") from e


def said(code, answer, text):
    """xAI's own words in an answer that is an error, behind the status: OAuth's `error` and `error_description`,
    the API's `error` (a sentence, or an object with a `message`), else the answer as it came."""
    parts = []
    for key in ("error", "error_description", "detail", "message"):
        part = answer.get(key) if isinstance(answer, dict) else None
        part = part.get("message") if isinstance(part, dict) else part
        if isinstance(part, str) and part.strip() and part.strip() not in parts:
            parts.append(part.strip())
    words = clip(": ".join(parts[:2]) or text)
    return f"HTTP {code}" + (f": {words}" if words else "")


def away(code):
    """Whether an HTTP status is xAI's own trouble and not its answer to what was asked."""
    return code >= 500 or code == 408


# --- the store ---

def store_file():
    return state_file().with_name("xai.json")


def load():
    """The store as the file has it now, or {}."""
    try:
        store = json.loads(store_file().read_text())
    except (OSError, ValueError):
        return {}
    return store if isinstance(store, dict) else {}


def save(store):
    """Whole or not at all, for the owner only: a half-written file would lose a refresh token xAI gives once."""
    path = store_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        with open(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as file:
            os.fchmod(file.fileno(), 0o600)  # a leftover of the same name may have been anyone's to read
            json.dump(store, file, indent=1)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def forget():
    """Removes the store; whether there was one."""
    try:
        store_file().unlink()
    except FileNotFoundError:
        return False
    return True


def expiry(answer):
    """When the access token of a token endpoint's answer runs out, wall clock: by `expires_in`, else by the token
    itself when it is a JWT, else None, and then only xAI's refusal tells."""
    lasts = answer.get("expires_in")
    if isinstance(lasts, (int, float)) and lasts > 0:
        return time.time() + lasts
    try:
        claims = answer["access_token"].split(".")[1]
        expires = json.loads(base64.urlsafe_b64decode(claims + "=" * (-len(claims) % 4))).get("exp")
    except (IndexError, ValueError, AttributeError):
        return None
    return float(expires) if isinstance(expires, (int, float)) else None


def signed_in(answer, endpoint, before):
    """The store for a token endpoint's answer. Only a sign-in is sure to bring a refresh token; a renewal that
    brings none leaves the one it was made with."""
    now = time.time()
    return {"access_token": answer["access_token"].strip(),
            "refresh_token": str(answer.get("refresh_token") or before.get("refresh_token") or "").strip(),
            "expires_at": expiry(answer), "token_endpoint": endpoint, "issuer": issuer(),
            "signed_in_at": before.get("signed_in_at") or now, "renewed_at": now}


def has_tokens(answer):
    return isinstance(answer, dict) and isinstance(answer.get("access_token"), str) and answer["access_token"].strip()


# --- the sign-in ---

async def discover(http):
    """The issuer's device and token endpoints, from its OpenID configuration. They must be the issuer's own: a
    token endpoint is kept in the store and gets every refresh token from then on."""
    where = issuer()
    code, answer, text = await ask(http, "GET", f"{where}/.well-known/openid-configuration", headers=JSON)
    if code != 200 or not isinstance(answer, dict):
        raise XaiError("unreachable" if away(code) or code == 200 else "refused",
                       f"{where} did not say where to sign in ({said(code, None, text)})", status=code)
    found = {key: answer.get(key) for key in ("device_authorization_endpoint", "token_endpoint")}
    for key, url in found.items():
        if not isinstance(url, str) or not same_origin(url, where):
            raise XaiError("refused", f"{where} names a {key} that is not its own: it is not used")
    return found


async def renew(http, store):
    """Trades the refresh token for new tokens and stores them; the new store."""
    endpoint = store.get("token_endpoint")
    if not isinstance(endpoint, str) or not same_origin(endpoint, issuer()):  # the file can be edited by hand
        endpoint = (await discover(http))["token_endpoint"]
    sent = store.get("refresh_token")
    if not sent:
        raise XaiError("refused", f"the sign-in has no refresh token: {LOGIN} again")
    code, answer, text = await ask(http, "POST", endpoint, headers=JSON, data={
        "grant_type": "refresh_token", "client_id": env("KERYX_XAI_CLIENT_ID", CLIENT_ID), "refresh_token": sent})
    if code == 200 and has_tokens(answer):
        now = load()
        if not store_file().exists() or now.get("refresh_token") not in (None, "", sent):
            # signed out, or in anew, by `keryx-bridge xai …` while xAI answered: that is not undone. A store
            # another process marked as ended is not such a change: its refresh token was the one spent here
            log("xAI: the sign-in changed while it was being renewed: the renewal is dropped")
            if now.get("access_token"):
                return now
            raise XaiError("no-credentials", gone(now))
        store = signed_in(answer, endpoint, store)
        save(store)
        log("xAI: the sign-in is renewed"
            + (f", its access token lasts until {clock(store['expires_at'])}" if store["expires_at"] else ""))
        return store
    now = load()
    if now.get("access_token") and now.get("refresh_token") not in (None, sent):
        return now  # another process of the bridge renewed it meanwhile, and spent the refresh token we sent
    why = said(code, answer, text)
    if away(code) or code == 429:
        raise XaiError("unreachable", f"xAI did not renew the sign-in ({why})", status=code)
    if isinstance(answer, dict) and answer.get("error") == "invalid_grant":
        # the refresh token is spent or revoked: no later try can do better, so the next wake does not ask
        save({"ended": why, "ended_at": time.time(), "signed_in_at": store.get("signed_in_at")})
        log(f"xAI: the sign-in has ended ({why}): {LOGIN} again")
        raise XaiError("refused", f"xAI has ended the sign-in ({why}): {LOGIN} again", status=code)
    raise XaiError("refused", f"xAI did not renew the sign-in ({why})", status=code)


def gone(store):
    """Why a store without tokens has none, and what to do about it."""
    if ended := store.get("ended"):
        return f"the sign-in ended at {clock(store.get('ended_at') or 0)} ({ended}): {LOGIN} again"
    return f"not signed in: {LOGIN}"


async def access_token(http, rejected=None):
    """The sign-in's access token: renewed first when it is about to run out, or when it is the one xAI has just
    `rejected`. One caller at a time, so that the second finds the first one's renewal in the store."""
    async with RENEWING:
        store = load()
        if not store.get("access_token"):
            raise XaiError("no-credentials", gone(store))
        expires = store.get("expires_at")
        if store["access_token"] == rejected or isinstance(expires, (int, float)) and expires - time.time() < SKEW:
            store = await renew(http, store)
        return store["access_token"]


async def login(http, show=print):
    """Signs in by the device-code flow: shows the address and the code, asks the token endpoint until the owner
    has approved, stores the tokens; the new store."""
    found = await discover(http)
    code, answer, text = await ask(http, "POST", found["device_authorization_endpoint"], headers=JSON, data={
        "client_id": env("KERYX_XAI_CLIENT_ID", CLIENT_ID), "scope": env("KERYX_XAI_SCOPE", SCOPE)})
    if code != 200 or not isinstance(answer, dict) or not all(
            isinstance(answer.get(key), str) for key in ("device_code", "user_code", "verification_uri")):
        raise XaiError("unreachable" if away(code) else "refused",
                       f"xAI gave no code to sign in with ({said(code, answer, text)})", status=code)
    lasts, wait = (value if isinstance(value, (int, float)) and value > 0 else default
                   for value, default in ((answer.get("expires_in"), CODE_LASTS), (answer.get("interval"), POLL)))
    show("To sign the bridge in to your xAI subscription, open this address in a browser, on any device:\n\n"
         f"  {answer.get('verification_uri_complete') or answer['verification_uri']}\n\n"
         f"and approve the code {answer['user_code']}. Waiting for that, for up to {lasts / 60:.0f} min…")
    deadline = time.monotonic() + lasts
    while True:
        await asyncio.sleep(wait)  # before the first question too: nobody has approved yet
        if time.monotonic() > deadline:
            raise XaiError("refused", f"the code ran out before it was approved: {LOGIN} again")
        try:
            code, tokens, text = await ask(http, "POST", found["token_endpoint"], headers=JSON, data={
                "grant_type": DEVICE_GRANT, "client_id": env("KERYX_XAI_CLIENT_ID", CLIENT_ID),
                "device_code": answer["device_code"]})
        except XaiError:
            continue  # a lost answer does not end a sign-in the owner may be approving right now
        error = tokens.get("error") if isinstance(tokens, dict) else None
        if code == 200:
            if not has_tokens(tokens) or not tokens.get("refresh_token"):
                raise XaiError("refused", "xAI signed in without a refresh token: the sign-in would not last, so it "
                               "is not kept (does KERYX_XAI_SCOPE have offline_access?)", status=code)
            store = signed_in(tokens, found["token_endpoint"], {})
            save(store)
            return store
        if error == "slow_down":
            wait += POLL
        elif error == "access_denied":
            raise XaiError("refused", "the sign-in was declined in the browser", status=code)
        elif error == "expired_token":
            raise XaiError("refused", f"the code ran out before it was approved: {LOGIN} again", status=code)
        elif error != "authorization_pending" and not away(code) and code != 429:
            raise XaiError("refused", f"xAI did not sign in ({said(code, tokens, text)})", status=code)


# --- the client secret ---

async def mint(http, bearer):
    """(client secret, when it runs out) for a credential, from the realtime API."""
    code, answer, text = await ask(http, "POST", f"{api()}/realtime/client_secrets",
                                   headers={**JSON, "Authorization": f"Bearer {bearer}"},
                                   json={"expires_after": {"seconds": SECRET_SECONDS}})
    if code == 200 and isinstance(answer, dict):
        inner = answer.get("client_secret") if isinstance(answer.get("client_secret"), dict) else {}
        token = answer.get("value") or inner.get("value")
        if isinstance(token, str) and token.strip():
            return token.strip(), answer.get("expires_at") or inner.get("expires_at")
    if code == 200:
        raise XaiError("refused", "xAI answered without a client secret", status=code)
    why = said(code, answer, text)
    if code == 429:  # how a plan answers a spent voice allowance
        raise XaiError("limit", f"the limit is reached ({why})", status=code)
    if away(code):
        raise XaiError("unreachable", f"xAI failed ({why})", status=code)
    raise XaiError("refused", f"xAI refused it ({why})", status=code)


async def by_subscription(http):
    token = await access_token(http)
    try:
        return await mint(http, token)
    except XaiError as e:
        if e.status not in STALE:
            raise
    # a token xAI revoked before its time looks good here: only a renewal replaces it, and that is tried once
    return await mint(http, await access_token(http, rejected=token))


async def by_api_key(http):
    key = env("XAI_API_KEY", "").strip()
    if not key:
        raise XaiError("no-credentials", "XAI_API_KEY is not set")
    return await mint(http, key)


MINTS = {"subscription": by_subscription, "api-key": by_api_key}


async def client_secret(http, auth=None):
    """A client secret for one realtime session: {"token", "url" (the WebSocket to open with the subprotocol
    `xai-client-secret.<token>`), "by" ("subscription" or "api-key"), "model", "expires_at", "tried" (the
    credentials asked with before, as in XaiError), "how" (all of that as words for the log)}. `auth` takes
    KERYX_XAI_AUTH's place. Raises XaiError when no credential gives one."""
    tried = []
    for by in auth_order(auth):
        try:
            token, expires_at = await MINTS[by](http)
        except XaiError as e:
            tried.append((by, e.reason, str(e)))
            continue
        model = env("KERYX_LIVE_MODEL", MODEL).strip()
        return {"token": token, "url": realtime_url(model), "by": by, "model": model, "expires_at": expires_at,
                "tried": tried, "how": NAMES[by] + "".join(f", since {NAMES[b]}: {words}" for b, _, words in tried)}
    asked = [reason for _, reason, _ in tried if reason != "no-credentials"]
    raise XaiError(asked[-1] if asked else "no-credentials",
                   "; ".join(f"{NAMES[by]}: {words}" for by, _, words in tried), tried)


def status():
    """What is known without asking xAI, and nothing secret: {"signed_in", "expires_at", "signed_in_at",
    "renewed_at", "ended" (why a sign-in is gone), "api_key" (whether one is set), "auth" (the order), "model",
    "store"}."""
    store = load()
    return {"signed_in": bool(store.get("access_token") and store.get("refresh_token")),
            **{key: store.get(key) for key in ("expires_at", "signed_in_at", "renewed_at", "ended", "ended_at")},
            "api_key": bool(env("XAI_API_KEY", "").strip()), "auth": list(auth_order()),
            "model": env("KERYX_LIVE_MODEL", MODEL).strip(), "store": str(store_file())}


# --- the command ---

def say_status():
    """Prints the status; whether the order has a credential at all."""
    now = status()
    if now["signed_in"]:
        expires = now["expires_at"]
        lasts = "has no known end" if not expires else \
            f"{'ran out at' if expires < time.time() else 'lasts until'} {clock(expires)}"
        print(f"Subscription: signed in since {clock(now['signed_in_at'] or 0)}; the access token {lasts} and is "
              "renewed when a conversation needs it.")
    else:
        print(f"Subscription: {gone(load())}.")
    print(f"API key: XAI_API_KEY is {'set' if now['api_key'] else 'not set'}.")
    print(f"Order (KERYX_XAI_AUTH): {', then '.join(NAMES[by] for by in now['auth'])}.")
    print(f"Model: {now['model']}. Store: {now['store']}.")
    return any(now["signed_in"] if by == "subscription" else now["api_key"] for by in now["auth"])


async def command(args):
    if args.command == "status":
        return 0 if say_status() else 1
    if args.command == "logout":
        print(f"Signed out: {store_file()} is removed." if forget() else "There was no sign-in to forget.")
        return 0
    async with aiohttp.ClientSession() as http:
        if args.command == "login":
            store = await login(http, lambda text: print(text, flush=True))
            print(f"Signed in: the tokens are in {store_file()}"
                  + (f", the access token lasts until {clock(store['expires_at'])}" if store["expires_at"] else "")
                  + " and is renewed by the bridge itself.")
            return 0
        started = time.monotonic()
        secret = await client_secret(http, args.auth)
        expires = secret["expires_at"]
        print(f"A client secret by {secret['how']}, in {(time.monotonic() - started) * 1000:.0f} ms, for "
              f"{secret['model']}" + (f"; it lasts until {clock(expires)}" if isinstance(expires, (int, float))
                                      else "") + ".")
        return 0


def main(argv=None):
    """`keryx-bridge xai login | status | logout | secret`; the exit code. No token is ever printed."""
    parser = argparse.ArgumentParser(prog="keryx-bridge xai", description="The bridge's own access to xAI for the "
                                     "live voice session: the sign-in to the subscription, and the API key.")
    commands = parser.add_subparsers(dest="command", required=True, metavar="login|status|logout|secret")
    commands.add_parser("login", help="sign in to the xAI subscription: prints an address and a code, then waits")
    commands.add_parser("status", help="whether signed in, until when the access token lasts, whether a key is set")
    commands.add_parser("logout", help="forget the sign-in")
    secret = commands.add_parser("secret", help="mint a client secret: says by which credential and how fast")
    secret.add_argument("--auth", choices=list(AUTHS), help="in place of KERYX_XAI_AUTH")
    args = parser.parse_args(argv)
    try:
        return asyncio.run(command(args))
    except XaiError as e:
        print(f"xAI ({e.reason}): {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("given up", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
