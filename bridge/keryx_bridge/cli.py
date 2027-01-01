"""keryx-bridge: run the voice bridge, check its settings, or talk to a running one.

  keryx-bridge run [options]     the bridge itself (what the systemd service runs)
  keryx-bridge check             settings, the prompts, voice ID, Hermes and xAI (a client secret for a
                                 conversation, by which credential; text-to-speech), the settings file (keryx.toml)
                                 with its MCP servers and the clients of the bridge's own, without a board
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
  keryx-bridge music pause|resume|next|previous|shuffle_on|shuffle_off|mute|unmute   an order to what plays, or
                                 the music's own mute (it goes on, unheard)
  keryx-bridge music play|queue URI   play a Spotify URI on the speaker, or add a track to the queue
  keryx-bridge music now         what plays, as far as it is known: the track, the position, paused, muted
  keryx-bridge music queue       and every track queued after it (Spotify on the speaker)
  keryx-bridge services [--refresh]   the services the voice model is told Hermes has (its MCP servers),
                                 from the bridge's file of them; --refresh asks every server anew
  keryx-bridge spotify login|status|logout|search|playlists|saved|items   the bridge's read-only use of
                                 Spotify's Web API: the sign-in for the user's library, and what it answers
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

import aiohttp

from . import __version__, phrases, spotify_web, xai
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


async def live_services(argv):
    """What the voice model's prompt says of Hermes' services; collects them first when that is due or asked for."""
    from .live import services

    parser = argparse.ArgumentParser(prog="keryx-bridge services",
                                     description="The services the voice model is told Hermes has.")
    add_arguments(parser, "recordings/bridge")
    parser.add_argument("--refresh", action="store_true", help="ask every MCP server that is on anew")
    args = finish_arguments(parser.parse_args(argv))
    async with aiohttp.ClientSession() as session:
        hermes = {"Authorization": f"Bearer {env('HERMES_API_KEY')}"}
        async with session.get(f"{args.hermes}/models", headers=hermes, timeout=aiohttp.ClientTimeout(total=10)) as r:
            model = (await r.json())["data"][0]["id"]
        app = argparse.Namespace(args=args, session=session, hermes=hermes, model=model)
        lines = services.lines(app)
        if args.refresh:
            if services.task is not None:
                await services.task
            await services.collect(app, again=True)
        elif services.task is not None:
            await services.task
        lines = [services.line(s) for s in services.servers if s.get("enabled")]
    print(f"\n{services.path()}\n" + ("\n".join(f"- {line}" for line in lines) or "no service is on"))


async def check_services():
    ok = True

    def report(good, what, detail=""):
        nonlocal ok
        ok &= good
        print(f"  {'ok ' if good else 'BAD'}  {what}{': ' + detail if detail else ''}")

    print(f"config: {CONFIG or 'none (the environment only)'}")
    for name in ("XAI_API_KEY", "HERMES_API_KEY", "KERYX_BRIDGE_TOKEN"):
        try:
            report(bool(env(name)), name, "set")
        except SystemExit:
            report(False, name, "missing")
    for what, setting, bundled in (("the voice model's prompt", "KERYX_LIVE_PROMPT_PATH", "live.md"),
                                   ("Hermes' prompt", "KERYX_LIVE_AGENT_PROMPT_PATH", "live-agent.md")):
        path = setting_path(env(setting, str(PACKAGE / "prompts" / bundled)))
        try:
            report(True, what, f"{path}, {len(path.read_text().strip())} chars")
        except (OSError, ValueError) as e:
            report(False, what, f"{setting}: {e}")
    folder = pathlib.Path(env("KERYX_VOICEID", "~/.local/share/keryx/voiceid")).expanduser()
    if why := VoiceID.available(folder):
        print(f"  --   voice ID off: {why} (voiceid/README.md)")
    else:
        try:
            voiceid = VoiceID(folder)
            report(True, "voice ID", f"{', '.join(voiceid.names[:-1])} from {folder}")
        except Exception as e:  # noqa: BLE001 - a broken bundle is a finding, not a crash
            report(False, "voice ID", f"{folder}: {e!r}")
    hermes = env("HERMES_URL", "http://127.0.0.1:8642/v1")
    async with aiohttp.ClientSession() as session:
        try:
            t0 = time.monotonic()
            headers = {"Authorization": f"Bearer {env('HERMES_API_KEY', '')}"}
            async with session.get(f"{hermes}/models", headers=headers,
                                   timeout=aiohttp.ClientTimeout(total=10)) as resp:
                body = await resp.text()
                detail = f"{hermes}, HTTP {resp.status}, {(time.monotonic() - t0) * 1000:.0f} ms"
                if resp.status == 200:
                    detail += f", model {json.loads(body)['data'][0]['id']!r}"
                report(resp.status == 200, "Hermes", detail)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            report(False, "Hermes", f"{hermes}: {e!r}")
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
        url, headers = ntfy_settings()
        if not url:
            print("  --   ntfy announcements off: no KERYX_NTFY_URL")
        else:
            try:
                async with session.get(f"{url}/json", params={"poll": "1", "since": "1s"}, headers=headers,
                                       timeout=aiohttp.ClientTimeout(total=10)) as resp:
                    report(resp.status == 200, "ntfy announcements", f"{url}, HTTP {resp.status}")
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                report(False, "ntfy announcements", f"{url}: {e!r}")
    return ok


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
    for what, table in (("agent", settings.agent), ("music", settings.music)):
        if table:
            print(f"  --   [{what}] of the settings file, kept and not acted on yet: "
                  f"{json.dumps(table, ensure_ascii=False)}")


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
            raise SystemExit(f"no bridge at {url}: {e!r}")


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
        asyncio.run(live_services(rest))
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
    elif command == "music" and rest == ["now"]:
        status, answer = asyncio.run(control("GET", "status"))
        print(json.dumps(answer.get("now_playing") if status == 200 else answer, ensure_ascii=False))
        sys.exit(0 if status == 200 else 1)
    elif command == "music" and rest == ["queue"]:
        status, answer = asyncio.run(control("GET", "music-queue"))
        print(json.dumps(answer, ensure_ascii=False))
        sys.exit(0 if status == 200 else 1)
    elif command == "music" and (len(rest) == 1 or len(rest) == 2 and rest[0] in ("play", "queue")):
        body = {"action": rest[0]} | ({"uri": rest[1]} if len(rest) == 2 else {})
        status, answer = asyncio.run(control("POST", "music-control", body))
        print(json.dumps(answer, ensure_ascii=False))
        sys.exit(0 if status == 200 else 1)
    elif command == "music" and len(rest) in (0, 2):
        try:
            body = {rest[0]: float(rest[1])} if rest else None
        except ValueError:
            sys.exit("keryx-bridge music duck|attack|release|gain|fade NUMBER")
        status, answer = asyncio.run(control("POST" if rest else "GET", "music-settings", body))
        print(json.dumps(answer, ensure_ascii=False))
        sys.exit(0 if status == 200 else 1)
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
