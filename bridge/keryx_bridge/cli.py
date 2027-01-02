"""keryx-bridge: run the voice bridge, check its settings, or talk to a running one.

  keryx-bridge run [options]     the bridge itself (what the systemd service runs)
  keryx-bridge check             settings, the prompts, voice ID, which agent is on and whether it answers, xAI
                                 (a client secret for a conversation, by which credential; text-to-speech), the
                                 settings file (keryx.toml) with its MCP servers and the clients of the bridge's
                                 own, the music providers that are on and what each can do here, without a board
  keryx-bridge xai login|status|logout|secret   the bridge's own sign-in to the xAI subscription, which the
                                 conversations then run on; `secret` mints a client secret and says how
  keryx-bridge phrases [--refresh]   what the speaker says when a conversation cannot start: record the
                                 phrases that are missing (--refresh: all of them anew) and list them
  keryx-bridge pair [options]    give the board on USB the Wi-Fi, this bridge's address and its token
  keryx-bridge status            what a running bridge on this machine knows about the board
  keryx-bridge volume 60|+10|-10 set the board's volume through a running bridge
  keryx-bridge say [--volume N|+n|-n] TEXT   say something on the board through a running bridge (TEXT or
                                 stdin), optionally at volume N (0..100) or n from the board's, not changing it
  keryx-bridge mute [30m|2h]     stop the board listening (for a while: s, m or h; a bare number is minutes)
  keryx-bridge unmute            start it listening again
  keryx-bridge console LINE      run a line of the board's console through a running bridge (a safe set only)
  keryx-bridge end [--now]       end the conversation once the answer in progress has been played (--now: at once)
  keryx-bridge music [duck|attack|release|gain|fade VALUE]   the music's settings in a running bridge, or change
                                 one: times quieter during a conversation, ms down, ms back, dB against the
                                 answers, ms of fade in and out
  keryx-bridge music pause|resume|next|previous|shuffle_on|shuffle_off|repeat_off|repeat_all|repeat_one|mute|unmute
                                 an order to what plays, or the music's own mute (it goes on, unheard)
  keryx-bridge music stop        done with the music: stopped (paused, where that is all a player can do), no
                                 longer told of as paused, and its mute lifted; `resume` still brings it back
  keryx-bridge music seek SECONDS   move to a position in the track that plays (90, or 1:30)
  keryx-bridge music search WORDS… [--kinds track,album,artist,playlist] [--limit N] [--json]   what the music
                                 providers that are on find, each result with its id (tracks without --kinds)
  keryx-bridge music library playlists|saved|items ID [--limit N] [--offset N] [--json]   the user's own music:
                                 their playlists, their saved tracks, the tracks of one playlist
  keryx-bridge music library recent|top_tracks|top_artists [--period month|half_year|year] [--limit N] [--json]
                                 what they played last, and what they play most (over half a year without --period)
  keryx-bridge music play|queue ID   play what an id names on the speaker (any provider's, as search or the
                                 library gave it), or add a track to the queue
  keryx-bridge music now         what plays, as far as it is known: the track, the position, paused, muted
  keryx-bridge music queue       and every track queued after it (where the player has a queue)
  keryx-bridge services [--refresh]   the services the voice model is told the agent has, from the bridge's
                                 file of them; --refresh asks the agent for them anew
  keryx-bridge spotify login|status|logout|search|playlists|saved|items   the bridge's read-only use of
                                 Spotify's Web API, which the music provider "spotify" finds music with: the
                                 sign-in for the user's library, and what it answers without a bridge running
  keryx-bridge wakes [N]         the latest N (10) wakes in the wake log: id, time, score, label
  keryx-bridge wake-label false|true|none [ID]   label a wake in the wake log, the latest without an ID
"""

import argparse
import asyncio
import getpass
import json
import pathlib
import socket
import sys
import time
from urllib.parse import urlencode

import aiohttp

from . import __version__, agents, phrases, spotify_web, xai
from .announce import settings as ntfy_settings
from .mcp import servers
from .server import add_server_arguments, serve
from .settings import EXAMPLE, as_toml, old_mcp_config, settings
from .voice import CONFIG, PACKAGE, TTS, add_arguments, duration, env, finish_arguments
from .voice import config_path as setting_path
from .voiceid import VoiceID


def run(argv):
    parser = argparse.ArgumentParser(prog="keryx-bridge run", description="Run the voice bridge.")
    add_arguments(parser, "recordings/bridge")
    add_server_arguments(parser)
    args = finish_arguments(parser.parse_args(argv))
    try:
        asyncio.run(serve(args))
    except KeyboardInterrupt:
        pass


async def agent_services(argv):
    """What the voice model's prompt says of the agent's services, from what the agent keeps of them; the agent is
    asked first when nothing is kept yet, or with --refresh. The exit code: 0 unless the asking failed."""
    parser = argparse.ArgumentParser(prog="keryx-bridge services",
                                     description="The services the voice model is told the agent has.")
    agents.add_arguments(parser)
    parser.add_argument("--refresh", action="store_true", help="ask the agent for its services anew")
    args = parser.parse_args(argv)
    async with aiohttp.ClientSession() as session:
        agent = agents.chosen(args, session)
        if agent is None:
            print("\nno agent is on: the voice model is told of no agent's services")
            return 0
        came = await agent.collect(again=args.refresh)
        lines = agent.services()
    print(f"\nThe services of {agent.label}, as the voice model is told of them" + (f" ({kept})" if (
        kept := agent.services_file()) else "") + ":")
    print("\n".join(f"- {line}" for line in lines) or "none")
    if came is not None:
        print(f"\n{came[1]}")
    return 0 if came is None or came[0] else 1


async def check_services():
    ok = True

    def report(good, what, detail=""):
        nonlocal ok
        ok &= good
        print(f"  {'ok ' if good else 'BAD'}  {what}{': ' + detail if detail else ''}")

    print(f"config: {CONFIG or 'none (the environment only)'}")
    for name in ("XAI_API_KEY", "KERYX_BRIDGE_TOKEN"):
        try:
            report(bool(env(name)), name, "set")
        except SystemExit:
            report(False, name, "missing")
    path = setting_path(env("KERYX_LIVE_PROMPT_PATH", str(PACKAGE / "prompts" / "live.md")))
    try:
        report(True, "the voice model's prompt", f"{path}, {len(path.read_text().strip())} chars")
    except (OSError, ValueError) as e:
        report(False, "the voice model's prompt", f"KERYX_LIVE_PROMPT_PATH: {e}")
    folder = pathlib.Path(env("KERYX_VOICEID", "~/.local/share/keryx/voiceid")).expanduser()
    if why := VoiceID.available(folder):
        print(f"  --   voice ID off: {why} (voiceid/README.md)")
    else:
        try:
            voiceid = VoiceID(folder)
            report(True, "voice ID", f"{', '.join(voiceid.names[:-1])} from {folder}")
        except Exception as e:  # noqa: BLE001 - a broken bundle is a finding, not a crash
            report(False, "voice ID", f"{folder}: {e!r}")
    async with aiohttp.ClientSession() as session:
        await check_agent(session, report)
        # the conversation's session: whether the bridge is signed in, and a real client secret, as a wake asks
        signed = xai.status()
        print("  --   xAI subscription: " + ("signed in" if signed["signed_in"] else xai.gone(xai.load()))
              + f"; the order is {', then '.join(xai.NAMES[by] for by in signed['auth'])} (KERYX_XAI_AUTH)")
        try:
            t0 = time.monotonic()
            secret = await xai.client_secret(session)
            report(True, "xAI client secret for a conversation",
                   f"by {secret['how']}, in {(time.monotonic() - t0) * 1000:.0f} ms, model {secret['model']}")
        except xai.XaiError as e:
            report(False, "xAI client secret for a conversation", f"{e.reason}: {e}")
        try:
            t0 = time.monotonic()
            url = f"{TTS}?language=ru&voice={env('XAI_VOICE', 'eve')}&codec=pcm&sample_rate=24000"
            async with session.ws_connect(url, headers={"Authorization": f"Bearer {env('XAI_API_KEY', '')}"}) as ws:
                await ws.send_str(json.dumps({"type": "text.delta", "delta": "Проверка."}))
                await ws.send_str(json.dumps({"type": "text.done"}))
                event = json.loads((await ws.receive(timeout=10)).data)
                good = event.get("type") == "audio.delta"
                report(good, "xAI text-to-speech",
                       f"voice {env('XAI_VOICE', 'eve')}, first audio in {(time.monotonic() - t0) * 1000:.0f} ms"
                       if good else str(event)[:200])
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            report(False, "xAI text-to-speech", f"{type(e).__name__}: {e}")  # not its repr: that has the key
        said = phrases.Phrases(setting_path(env("KERYX_FAILURE_PHRASES_PATH", str(phrases.DEFAULT))),
                               env("XAI_VOICE", "eve"), 24000)
        texts = said.texts()
        recorded = [kind for kind in texts if said.recorded(kind)]
        print(f"  --   recorded phrases for a conversation that cannot start: {len(recorded)} of {len(texts)} in "
              f"{said.folder}" + ("" if len(recorded) == len(texts) else
                                  " (the bridge records the rest when it starts, or `keryx-bridge phrases`)"))
        await servers.refresh(session)  # reads the settings file, and asks the MCP servers it names
        check_settings(report)
        await check_music(report, session)
        url, headers = ntfy_settings()
        if not url:
            print("  --   ntfy announcements off: no KERYX_NTFY_URL")
        else:
            try:
                async with session.get(f"{url}/json", params={"poll": "1", "since": "1s"}, headers=headers,
                                       timeout=aiohttp.ClientTimeout(total=10)) as resp:
                    report(resp.status == 200, "ntfy announcements", f"{url}, HTTP {resp.status}")
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                report(False, "ntfy announcements", f"{url}: {type(e).__name__}: {e}")
    return ok


async def check_agent(session, report):
    """Which agent is on and why that one, its own settings, and whether it answers. One of three things is said: no
    agent is on, and the speaker works without one; the agent answers; or it is on and away, which fails nothing,
    since the bridge serves the board without it and goes on trying. What does fail is a setting that is wrong: a
    kind that is no agent, a key the agent does not take, an address that is something else."""
    kind, why, wrong = agents.kind()
    if wrong:
        report(False, "agent", wrong)
    if kind == agents.NONE:
        print(f"  --   no agent is on ({why}): the speaker works without one, the voice model alone with its own "
              "tools. To join one, see bridge/README.md, \"The agent\"")
        return
    parser = argparse.ArgumentParser()
    agents.add_arguments(parser)
    try:
        agent = agents.chosen(parser.parse_args([]), session, quiet=True)
    except SystemExit as e:
        report(False, f"agent {kind}", str(e))
        return
    print(f"  --   the agent is {agent.label} ({why})")
    for state, what, detail in agent.check():
        if state is None:
            print(f"  --   {what}: {detail}")
        else:
            report(state, what, detail)
    away = await agent.reach()
    if away is None:
        report(True, "agent", agent.described())
    elif agent.wrong:
        report(False, "agent", away)
    else:
        print(f"  --   agent: {agent.label} is on and away. {away} The speaker works without it meanwhile: a request "
              "for it is answered with a spoken failure, and the bridge goes on trying")


def check_settings(report):
    """The settings file (settings.py) and what it joins to the bridge: the MCP servers for the voice model, as they
    answered just now, and the clients of the bridge's own MCP server, by name."""
    if settings.error:
        report(False, "settings file", f"{settings.path}: {settings.error}")
    elif settings.stamp[1] is None:
        print(f"  --   no settings file {settings.path}: copy {EXAMPLE} there to join MCP servers and agents")
    else:
        report(not settings.problems, "settings file", "; ".join([str(settings.path)] + settings.problems))
    if not settings.mcp:
        print("  --   no MCP servers for the voice model: no [mcp.<name>] in the settings file")
    made = {server.name: server for server in servers.servers}
    for name in settings.mcp:
        server = made.get(name)
        if server is None:
            report(False, f"MCP {name}", "its table needs a url with http:// or https://, and lists of tool names")
        else:
            report(server.error is None and bool(server.tools), f"MCP {name}", server.error or
                   f"{server.url}, tools: {', '.join(t['name'] for t in server.tools) or 'none is allowed'}")
    if old := old_mcp_config():
        if settings.mcp:
            print(f"  --   {old} is no longer read and can be deleted: the settings file has the MCP servers")
        else:
            try:
                tables = as_toml(json.loads(old.read_text()))
            except (OSError, ValueError, AttributeError) as e:
                tables = f"# (it could not be read: {e})"
            report(False, "MCP servers", f"{old} is no longer read. Put its servers into {settings.path} as below, "
                                         f"then delete it:\n\n{tables}\n")
    if not settings.clients:
        print("  --   the bridge's own MCP server is off: no [clients.<name>] in the settings file")
    for name, client in settings.clients.items():
        why = client.shut_out(env("KERYX_BRIDGE_TOKEN", ""))
        report(why is None, f"client {name} of the bridge's MCP server", why or f"token in {client.token_env}")


async def check_music(report, session):
    """The music (music.py): whether this machine has a channel for it to the board, the providers that are on, as
    the settings file says or by default, what each can do here, and for Spotify whether its Web API takes the app's
    keys (search) and the user is signed in (the library)."""
    from .music import chosen
    from .music import settings as channel
    from .providers import SEARCH

    command, sink, off = channel()
    print("  --   music to the board: " + (f"what plays into the PipeWire sink {sink!r} here" if command else
                                           f"none from this machine ({off}); its providers still find music"))
    listed, remarks = settings.music.get("providers"), []
    providers = chosen(listed, say=remarks.append)
    can = "; ".join(f"{p.name}: " + ("finds music, " if SEARCH in p.can else "")
                    + (f"cannot play here ({why})" if (why := p.here()) else "plays") for p in providers)
    wrong = [remark for remark in remarks if "though" not in remark]  # a provider that cannot play here is said above
    report(not wrong, "music providers", ("as the settings file says" if listed is not None else
                                          "every one that can work here") + f": {can or 'none'}"
           + "".join(f"; {remark}" for remark in wrong))
    if any(p.name == "spotify" for p in providers):
        known = spotify_web.status()
        try:
            await spotify_web.app_token(session)
            report(True, "Spotify's Web API", "it takes the app's keys: search works")
        except spotify_web.SpotifyError as e:
            if known["keys"] and (e.status is None or e.status == 429 or e.status >= 500):
                # Spotify away for a moment is not a fault of the settings: it must not fail the check, which
                # install.sh runs before it restarts the service
                print(f"  --   Spotify's Web API: no answer to tell whether search works: {e}")
            else:
                report(False, "Spotify's Web API", f"search does not work: {e}")
        print("  --   Spotify sign-in, for the user's playlists and saved tracks: " + (
            f"kept in {known['store']}" if known["signed_in"] else
            f"{'has ended' if known['lapsed'] else 'none'}: run `{spotify_web.LOGIN_COMMAND}`"))
        if known["signed_in"] and known["missing"]:
            print("  --   Spotify sign-in: made before the speaker could read what was played last and what is played "
                  f"most: run `{spotify_web.LOGIN_COMMAND}` again for those")


async def control(method, path, body=None, timeout=10):
    port = int(env("KERYX_BRIDGE_PORT", "8765"))
    url = f"http://127.0.0.1:{port}/keryx/{path}"
    headers = {"Authorization": f"Bearer {env('KERYX_BRIDGE_TOKEN')}"}
    async with aiohttp.ClientSession() as session:
        try:
            async with session.request(method, url, json=body, headers=headers,
                                       timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
                return resp.status, await resp.json()
        except aiohttp.ClientError as e:
            raise SystemExit(f"no bridge at {url}: {type(e).__name__}: {e}")


BOARD_USB = (0x303A, 0x8000)  # the Keryx firmware's USB VID:PID


def local_ip():
    """This machine's address on the network the default route goes to (no packet is sent)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("192.0.2.1", 9))
        return s.getsockname()[0]


class BoardConsole:
    """The board's USB serial console: commands answered by a final `ok …` or `error …` line."""

    def __init__(self, device):
        import serial

        self.port = serial.Serial(device, timeout=0.2)
        self.port.reset_input_buffer()

    def command(self, line, timeout=5.0, show=True):
        self.port.write((line + "\n").encode())
        deadline, lines = time.monotonic() + timeout, []
        while time.monotonic() < deadline:
            text = self.port.readline().decode(errors="replace").strip()
            if not text or text.startswith("wake "):
                continue
            if text == "ok" or text.startswith("ok "):
                return True, lines
            if text.startswith("error"):
                return False, lines + [text]
            if show:
                lines.append(text)
        return False, lines + ["(no answer)"]

    def wait_for(self, prefix, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            text = self.port.readline().decode(errors="replace").strip()
            if text.startswith(prefix):
                return text
        return None


def pair(argv):
    parser = argparse.ArgumentParser(prog="keryx-bridge pair",
                                     description="Configure the board connected by USB to use this bridge.")
    parser.add_argument("--device", help="the board's serial port (default: found by its USB id)")
    parser.add_argument("--ssid", help="Wi-Fi network (asked when not given)")
    parser.add_argument("--keep-wifi", action="store_true", help="leave the board's Wi-Fi settings as they are")
    parser.add_argument("--url", help="bridge URL for the board (default ws://<this machine>:<port>/keryx)")
    args = parser.parse_args(argv)
    from serial.tools import list_ports

    device = args.device or next((p.device for p in list_ports.comports()
                                  if (p.vid, p.pid) == BOARD_USB), None)
    if device is None:
        sys.exit("no Keryx board on USB (connect it, or name the port with --device)")
    url = args.url or f"ws://{local_ip()}:{int(env('KERYX_BRIDGE_PORT', '8765'))}/keryx"
    token = env("KERYX_BRIDGE_TOKEN")
    board = BoardConsole(device)
    print(f"board on {device}")
    good, lines = board.command("status")
    for line in lines:
        print(f"  {line}")
    if not good:
        sys.exit("the board does not answer `status`: is it running the keryx firmware?")
    if any("xvf=no_answer" in line or "i2s=no_clock" in line for line in lines):
        print("warning: the XVF3800 does not run its I2S firmware, so the board hears nothing and plays nothing;\n"
              "         flash respeaker_flex_i2s_c48k2ch onto the reSpeaker Flex first (see docs/flashing.md, step 1)")

    def setting(name, value, shown):
        good, lines = board.command(f"set {name} {value}", show=False)
        print(f"  set {name} {shown}: {'ok' if good else ' '.join(lines)}")
        if not good:
            sys.exit(1)

    if not args.keep_wifi:
        ssid = args.ssid or input("Wi-Fi network (SSID): ").strip()
        password = getpass.getpass(f"password for {ssid}: ")
        setting("ssid", ssid, ssid)
    setting("bridge", url, url)
    setting("token", token, "(the bridge's KERYX_BRIDGE_TOKEN)")
    if not args.keep_wifi:
        setting("password", password, "(hidden)")
        print("waiting for the board to join Wi-Fi…")
        joined = board.wait_for("wifi connected", 30)
        print(f"  {joined or 'not joined within 30 s: check the network name and password, then pair again'}")
        if not joined:
            sys.exit(1)
    host, port = url.split("//", 1)[1].split("/", 1)[0].rsplit(":", 1)
    good, lines = board.command(f"net check {host} {port}", timeout=10)
    for line in lines:
        print(f"  {line}")
    print(f"  the board {'reaches' if good else 'cannot reach'} {host}:{port}")
    if good:
        print("paired: the board connects to the bridge within a few seconds (keryx-bridge status shows it)")
    else:
        print("is the bridge running here, and does a firewall let the board in on that port?")
        sys.exit(1)


def music(rest):
    """`keryx-bridge music …`: the music of the bridge running on this machine; what to exit with."""
    def answered(status, answer):
        print(json.dumps(answer, ensure_ascii=False))
        return 0 if status == 200 else 1

    if rest[:1] in (["search"], ["library"]):
        parser = argparse.ArgumentParser(prog=f"keryx-bridge music {rest[0]}")
        if rest[0] == "search":
            parser.add_argument("words", nargs="+", help="what to look for")
            parser.add_argument("--kinds", default="track", help="track,album,artist,playlist (%(default)s)")
            parser.add_argument("--limit", type=int, default=3, help="of each kind (%(default)s)")
        else:
            parser.add_argument("what",
                                choices=["playlists", "saved", "items", "recent", "top_tracks", "top_artists"])
            parser.add_argument("id", nargs="?", help="with items: the playlist's id")
            parser.add_argument("--period", choices=["month", "half_year", "year"],
                                help="with top_tracks and top_artists: over how long (half_year)")
            parser.add_argument("--limit", type=int, help="how many (as many as the provider gives by itself)")
            parser.add_argument("--offset", type=int, default=0, help="how many to skip (%(default)s)")
        parser.add_argument("--json", action="store_true", help="the answer as the bridge gives it")
        args = parser.parse_args(rest[1:])
        asked = {"q": " ".join(args.words), "kinds": args.kinds, "limit": args.limit} if rest[0] == "search" else \
            {key: value for key in ("what", "id", "limit", "offset", "period")
             if (value := getattr(args, key)) is not None}
        status, answer = asyncio.run(control("GET", f"music-{rest[0]}?{urlencode(asked)}", timeout=30))
        if args.json or "results" not in answer:
            return answered(status, answer)
        for item in answer["results"]:  # a line a result: its id first, which `music play` takes
            by = item.get("artist") or item.get("owner") or item.get("show")
            more = [f"album {item['album']!r}" if item.get("album") else "", str(item.get("year", "")),
                    f"{item['tracks']} tracks" if "tracks" in item else ""]
            print(f"{item.get('id')}  {item.get('provider')} {item.get('kind')}: {item.get('title')!r}"
                  + (f" by {by}" if by else "") + "".join(f", {word}" for word in more if word))
        for name, total in (answer.get("total") or {}).items():
            print(f"({name}: {total} in all)")
        for name, why in (answer.get("failed") or {}).items():  # a provider's own trouble, in its words
            print(f"{name}: {why}", file=sys.stderr)
        if not answer["results"] and not answer.get("failed"):
            print("(nothing found)")
        return 0 if status == 200 else 1
    if rest == ["now"]:
        status, answer = asyncio.run(control("GET", "status"))
        return answered(status, answer.get("now_playing") if status == 200 else answer)
    if rest == ["queue"]:
        return answered(*asyncio.run(control("GET", "music-queue")))
    if len(rest) == 2 and rest[0] in ("play", "queue"):
        return answered(*asyncio.run(control("POST", "music-control", {"action": rest[0], "id": rest[1]})))
    if len(rest) == 2 and rest[0] == "seek":
        try:
            seconds = 0.0
            for part in rest[1].split(":"):  # 90, or 1:30
                seconds = seconds * 60 + float(part)
        except ValueError:
            sys.exit("keryx-bridge music seek SECONDS (90, or 1:30)")
        return answered(*asyncio.run(control("POST", "music-control", {"action": "seek", "value": seconds})))
    if len(rest) == 1:
        return answered(*asyncio.run(control("POST", "music-control", {"action": rest[0]})))
    if len(rest) in (0, 2):
        try:
            body = {rest[0]: float(rest[1])} if rest else None
        except ValueError:
            sys.exit("keryx-bridge music duck|attack|release|gain|fade NUMBER")
        return answered(*asyncio.run(control("POST" if rest else "GET", "music-settings", body)))
    sys.exit(f"unknown command music {' '.join(rest)!r}\n\n{__doc__.strip()}")


def main():
    argv = sys.argv[1:]
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__.strip())
        return
    command, rest = argv[0], argv[1:]
    if command == "--version":
        print(__version__)
    elif command == "run":
        run(rest)
    elif command == "pair":
        pair(rest)
    elif command == "check":
        sys.exit(0 if asyncio.run(check_services()) else 1)
    elif command == "xai":
        sys.exit(xai.main(rest))
    elif command == "spotify":
        sys.exit(spotify_web.main(rest))
    elif command == "phrases":
        sys.exit(phrases.main(rest))
    elif command == "services":
        sys.exit(asyncio.run(agent_services(rest)))
    elif command == "status":
        status, body = asyncio.run(control("GET", "status"))
        print(json.dumps(body, ensure_ascii=False, indent=1))
        sys.exit(0 if status == 200 else 1)
    elif command == "volume" and len(rest) == 1:
        value = rest[0]
        body = {"delta": int(value)} if value[0] in "+-" else {"value": int(value)}
        status, answer = asyncio.run(control("POST", "volume", body))
        print(json.dumps(answer, ensure_ascii=False))
        sys.exit(0 if status == 200 else 1)
    elif command in ("mute", "unmute") and len(rest) <= (1 if command == "mute" else 0):
        body = {"value": command == "mute"}
        if rest:
            try:
                body["for"] = duration(rest[0])
            except ValueError as e:
                sys.exit(str(e))
        status, answer = asyncio.run(control("POST", "mute", body))
        print(json.dumps(answer, ensure_ascii=False))
        sys.exit(0 if status == 200 else 1)
    elif command == "say":
        body = {}
        if rest[:1] in (["--volume"], ["-v"]):
            value = rest[1] if len(rest) > 1 else ""
            if not value.lstrip("+-").isdigit() or int(value) > 100 or int(value) < -100:
                sys.exit("keryx-bridge say --volume 0..100|+n|-n TEXT")
            body["volume_delta" if value[0] in "+-" else "volume"], rest = int(value), rest[2:]
        body["text"] = " ".join(rest).strip() or sys.stdin.read().strip()
        if not body["text"]:
            sys.exit("nothing to say: keryx-bridge say [--volume N] TEXT, or the text on stdin")
        status, answer = asyncio.run(control("POST", "say", body, timeout=200))
        print(json.dumps(answer, ensure_ascii=False))
        sys.exit(0 if status == 200 else 1)
    elif command == "console" and rest:
        status, answer = asyncio.run(control("POST", "console", {"line": " ".join(rest)}, timeout=80))
        if status == 200:
            print(answer["output"], end="")
            sys.exit(0 if answer["ok"] else 1)
        sys.exit(json.dumps(answer, ensure_ascii=False))
    elif command == "end" and rest in ([], ["--now"]):
        status, answer = asyncio.run(control("POST", "end", {"now": bool(rest)}))
        print(json.dumps(answer, ensure_ascii=False))
        sys.exit(0 if status == 200 else 1)
    elif command == "music":
        sys.exit(music(rest))
    elif command == "wakes" and len(rest) <= 1 and all(x.isdigit() for x in rest):
        status, answer = asyncio.run(control("GET", f"wakes?count={rest[0] if rest else 10}"))
        if status != 200:
            sys.exit(json.dumps(answer, ensure_ascii=False))
        for wake in answer:
            print(f"{wake['id']}  {wake.get('time', '?')}  score {wake.get('score')}  label {wake.get('label')}")
    elif command == "wake-label" and 1 <= len(rest) <= 2 and rest[0] in ("false", "true", "none"):
        body = {"label": None if rest[0] == "none" else rest[0]}
        if len(rest) == 2:
            body["id"] = rest[1]
        status, answer = asyncio.run(control("POST", "wake-label", body))
        print(json.dumps(answer, ensure_ascii=False))
        sys.exit(0 if status == 200 else 1)
    else:
        sys.exit(f"unknown command {' '.join(argv)!r}\n\n{__doc__.strip()}")


if __name__ == "__main__":
    main()
