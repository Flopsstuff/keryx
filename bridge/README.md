# Keryx bridge

The service between the Keryx board and an agent, which today is
[Hermes](https://github.com/NousResearch/hermes-agent). The board keeps a
WebSocket to the bridge; after "Hey Keryx" it streams the microphone there. The bridge gives the conversation to
xAI's realtime voice model: it hears the room and answers in its own voice, hands what needs an action or the user's
data to the agent (Hermes, through its API server), and says the agent's answer; the bridge streams its speech back
to the board. A conversation goes on without the wake word until a few seconds of silence, and talking over Keryx
stops it; the board's stop button (a press on its knob) ends the conversation at once.

The agent is an extension ([The agent](#the-agent)): without one the speaker still talks, looks things up, works its
own controls, the MCP servers you give it and the music. The bridge runs anywhere on the board's network: next to
Hermes (a Raspberry Pi, say) or on another machine; the two only speak over the network.

## What you need

- The board with the `keryx` firmware (see [../docs/flashing.md](../docs/flashing.md)).
- An [xAI API key](https://console.x.ai). Conversations run on it, billed by the minute, unless the bridge is
  signed in to an xAI subscription (SuperGrok or X Premium+, see [Signing in to xAI](#signing-in-to-xai)): then the
  key is what they fall back on. What Keryx says outside a conversation and the wake check always use the key.
- For a speaker with an agent: Hermes with its API server on, `API_SERVER_ENABLED=true` and an `API_SERVER_KEY` in
  `~/.hermes/.env`, and `API_SERVER_HOST=0.0.0.0` if the bridge runs on another machine. It has to be a Hermes
  whose API server has the runs API, which the bridge hands its requests to. Without Hermes, leave `HERMES_API_KEY`
  and `HERMES_URL` unset: the speaker works without an agent. [The agent](#the-agent) has both, and how to talk to
  another Hermes profile than the default one.
- Python 3.11 or newer; systemd for running it as a service (Linux).

## Quick start

On the machine that will run the bridge (usually the Hermes host), with the board on USB:

```bash
git clone https://github.com/Flopsstuff/keryx.git && cd keryx
./setup.sh
```

It installs the bridge and its service, asks for the xAI key and for Hermes' (none: a speaker without an agent),
flashes the board with the release in
`firmware/release/` and pairs it (asks for the Wi-Fi). `--no-flash` skips flashing, `--no-service` the systemd
service, `--port` names the board's serial port. The sections below are the same steps one by one. To have the
conversations run on an xAI subscription instead of the key, sign the bridge in afterwards:
`bridge/.venv/bin/keryx-bridge xai login`.

## Install

On the machine that will run the bridge:

```bash
git clone https://github.com/Flopsstuff/keryx.git
cd keryx
bridge/install.sh
```

The script makes a venv in `bridge/.venv`, installs the `keryx-bridge` command there, creates
`~/.config/keryx/bridge.env` (mode 600) with a fresh board token and, beside it, [the settings
file](#the-settings-file) `keryx.toml` from `keryx.toml.example`, and installs the systemd user service
`keryx-bridge`. Neither file is touched once it is there. Fill in the keys:

```bash
$EDITOR ~/.config/keryx/bridge.env     # XAI_API_KEY; for Hermes: HERMES_API_KEY, and HERMES_URL if it is elsewhere
bridge/install.sh                      # again: checks the settings and starts the service
```

`bridge.env.example` lists every setting. To update: `git pull && bridge/install.sh`. To remove the service:
`bridge/install.sh --uninstall`. Without systemd (macOS), use `bridge/install.sh --no-service` and run
`bridge/.venv/bin/keryx-bridge run` yourself.

To keep the service running while nobody is logged in: `sudo loginctl enable-linger $USER` (the script says so
when it is needed).

## Pair the board

The board needs USB only once: to be flashed and to learn the Wi-Fi, the bridge's address and the token. After that
it runs on any USB power supply and keeps its settings across power cycles and firmware updates.

### On the bridge machine (the default)

The quickest way: do everything on the machine that runs the bridge, usually the one with Hermes. Flash the board
there (see [../docs/flashing.md](../docs/flashing.md)), install the bridge as above, keep the board on USB and run:

```bash
bridge/.venv/bin/keryx-bridge pair
```

It asks for the Wi-Fi network and password and writes them into the board together with this machine's bridge
address (`ws://<its IP>:8765/keryx`) and the token from `~/.config/keryx/bridge.env`, waits for the board to join
Wi-Fi and checks that it can reach the bridge. `--keep-wifi` changes only the bridge address and token.

### From another computer

Flashing and pairing work from any computer with the repository, for example a laptop next to the board while the
bridge runs on a headless Raspberry Pi. Install only the command there (no service, no keys needed):

```bash
bridge/install.sh --no-service
```

then give `pair` the bridge's address and its token instead of this computer's:

```bash
KERYX_BRIDGE_TOKEN=$(ssh pi@bridge-host 'grep ^KERYX_BRIDGE_TOKEN= ~/.config/keryx/bridge.env | cut -d= -f2-') \
    bridge/.venv/bin/keryx-bridge pair --url ws://bridge-host:8765/keryx
```

`pair` checks from the board itself that the address is reachable (`net check`), so a wrong host, a stopped bridge
or a firewall shows up right there.

## Commands

| Command | |
|---|---|
| `keryx-bridge run` | the bridge (what the service runs); `--help` lists the options. It serves the board at once and looks for [the agent](#the-agent) beside that: an agent that is away, or a wrong key or address for it, is said in the log and stops nothing |
| `keryx-bridge check` | settings, the prompts, voice ID, [the agent](#the-agent) (which one is on and why, whether it answers and whether it takes a change to a request under way; no agent, or one that is away, fails nothing, a wrong key or address, or a Hermes without the runs API, does) and xAI, without a board: it mints a real client secret for a conversation and says by which credential, and tries text-to-speech; then [the settings file](#the-settings-file): the MCP servers it names, each asked for its tools, and the clients of the bridge's own MCP server, by name; then the [music](#music): the providers that are on, what each can do on this machine, and whether Spotify takes the app's keys |
| `keryx-bridge xai login\|status\|logout\|secret` | the bridge's own sign-in to the xAI subscription (see [Signing in to xAI](#signing-in-to-xai)) |
| `keryx-bridge phrases [--refresh]` | record and list what the speaker says when a conversation cannot start (see [When a conversation cannot start](#when-a-conversation-cannot-start)) |
| `keryx-bridge services [--refresh]` | the services the voice model is told the agent has, from the file they are kept in; `--refresh` asks the agent for them anew ([The agent](#the-agent)) |
| `keryx-bridge spotify login\|status\|logout\|search\|playlists\|saved\|items` | the bridge's own read-only client of Spotify's Web API (`keryx_bridge/spotify_web.py`; `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET`), which the music provider `spotify` finds music with: the sign-in for the user's library, and what search and the library answer without a bridge running (see [Spotify](#spotify)) |
| `keryx-bridge pair` | configure the board on USB, see above |
| `keryx-bridge status` | what the running bridge knows: board connected, firmware, volume |
| `keryx-bridge volume 60` / `+10` / `-10` | the board's volume, 0–100 (100 is 0 dB, 0.5 dB a step) |
| `./set_volume.sh 60` / `+10` / `-10` | the same from the repository's root, printing just the number (no argument: the current volume) |
| `keryx-bridge say [--volume N\|+n\|-n] TEXT`, `./say.sh [--volume N\|+n\|-n] "TEXT"` | say something on the board now (after an answer in progress), optionally at volume N (0–100, the board's scale) or n steps from the board's, without changing the board's volume |
| `keryx-bridge console LINE`, `./console.sh LINE` | run a command on the board's console over Wi-Fi and print its answer, e.g. `ring brightness night 5 22:00`, `status`, `config`; only a safe set (the rest needs the board on USB) |
| `keryx-bridge mute [30m]`, `./mute.sh [30m]` / `./unmute.sh` | stop the board listening, optionally for a while (`90s`, `30m`, `2h`); only the microphone, it still speaks. The board keeps the state across restarts |
| `keryx-bridge end [--now]`, `./end.sh [--now]` | end the conversation without waiting for silence: once the answer in progress has been played, or at once with `--now` (as the stop button) |
| `keryx-bridge music [duck\|attack\|release\|gain\|fade VALUE]`, `./music.sh [...]` | how music is mixed with Keryx's voice (see Music): print the five settings, or change one, at once and for good |
| `keryx-bridge music search WORDS… [--kinds track,album,artist,playlist] [--limit N]`, `music library playlists\|saved\|items ID\|recent\|top_tracks\|top_artists`, `./music.sh [...]` | what there is to play (see Music): what the music providers that are on find, a line a result with its id first, and the user's own playlists, saved tracks and the tracks of one playlist, what they played last and what they play most; `--json` prints the answer as the bridge gives it |
| `keryx-bridge music play\|queue ID`, `./music.sh [...]` | play what an id names on the speaker, whichever provider's it is, or add a track after what plays |
| `keryx-bridge music pause\|resume\|stop\|next\|previous\|shuffle_on\|shuffle_off\|repeat_off\|repeat_all\|repeat_one\|mute\|unmute`, `music seek SECONDS`, `./music.sh [...]` | work what plays (the provider whose music it is), or mute the music while it goes on (see Music); `music now` prints what plays and `music queue` every track queued after it |
| `keryx-bridge wakes [N]`, `./wake_label.sh` | the latest wakes in the wake log (below): id, time, score, label |
| `keryx-bridge wake-label false\|true\|none [ID]`, `./wake_label.sh false [ID]` | label a wake, the latest without an id |

The commands from `status` on, and the scripts over them, are for people on the bridge's machine: they go through
the [HTTP control](#http-control) of a bridge running there. Hermes and other agents do the same things with the
tools of [the bridge's own MCP server](#the-speaker-as-an-mcp-server), from any machine, and the voice model with
its own functions; all three reach the same code.

Logs: `journalctl --user -u keryx-bridge -f`. Every line has the wall clock and, inside a conversation, the
milliseconds since its wake word: what xAI heard and said, the model's tool calls, every request to the agent with
its tool calls and first words, playback and interruptions.

## Settings worth knowing

- `XAI_VOICE` — `eve`, `rex`, `ara`, `sal`, `leo`, … ([all voices](https://docs.x.ai/developers/model-capabilities/audio/text-to-speech#voices)):
  the voice of the conversation, of what Keryx says on its own (`say.sh`, announcements) and of the recorded
  phrases. `KERYX_LIVE_VOICE` gives the conversation another one (eve, ara, rex, sal or leo).
- `KERYX_LIVE_PROMPT_PATH`, `KERYX_LIVE_AGENT_PROMPT_PATH` — your own prompts instead of the bundled ones, for the
  voice model and for Hermes (see [The conversation](#the-conversation)).
- `KERYX_FOLLOW_UP` — seconds of silence after an answer that end a conversation (7); after that it takes the wake
  word again. Sooner, say a stop phrase, or just that it is over ("спасибо, это всё"): the voice model then says
  goodbye and ends it.
- Stop phrases — saying one of them as a whole utterance ends the conversation at once, on the bridge, without
  the voice model or Hermes: "Arrivederci", "Всё, пока", "Отбой", "Fuck off", "Иди нахер" (after "Hey Keryx" too,
  and while Keryx is talking: what it is saying is cut). They are in
  [`keryx_bridge/stop_phrases.txt`](keryx_bridge/stop_phrases.txt), one per line, with every
  spelling speech recognition uses; case, punctuation and ё/е do not matter, and the bridge reads the file again
  when it changes.
  `KERYX_STOP_PHRASES_PATH` (or `--stop-phrases FILE`) points at another file, `--no-stop-phrases` turns them off.
  Hermes gets a note with the next request.
- `KERYX_SESSION_TIMEOUT` — how long the session lasts without talk (`30m`): a wake word within this time of the
  last phrase, the user's or Keryx's, continues it; a later one starts a new session. The session is the bridge's
  own, with an agent or without: the voice model's memory of the earlier conversations goes with it, and Hermes
  keeps its history under it, as one of its sessions (the `session_id` of a run, `keryx-<date>-<time>`; memory scope
  `X-Hermes-Session-Key: keryx`), so a new session is a new chat there. It is time without talk: the wake word
  itself is not a phrase, so one that nobody follows up, or that was noise, does not keep a session going. The
  bridge remembers the session in `~/.local/state/keryx/session.json`, so a restart does not lose it.
- `keryx-bridge run` options, also usable in the service's `ExecStart`: `--follow-up`, `--session-timeout`,
  `--gain` (dB on Keryx's speech, −6), `--no-barge-in`, `--save [DIR]` (keeps what went to xAI of every
  conversation as WAV, default `recordings/bridge`), and those of [the conversation](#the-conversation).

## Voice ID

With voice ID in place the bridge knows who is talking: every request reaches Hermes with a tag in front,
`[voice: Alex 0.97] what's on tomorrow?` — the most likely speaker and how sure that is (0–1), `unknown` for a voice
it does not know, `Alex+Sam` for two people in one utterance. Hermes' prompt tells it what the tag means, and
the "Device status" lines name the people it knows. The tag is a guess from the sound of the voice, for
personalising answers, not a proof of who is speaking. The voice model is told who is speaking too (see
[The conversation](#the-conversation)).

For every utterance the bridge takes its audio from the board's stream (between the times xAI gives for it),
compares two speaker embeddings with the household's voice profiles and calibrates the result; over a conversation
a short "yes" keeps the speaker of the request before it, and a pause lets it change. The log shows each one:
`voice: [voice: Alex 0.97] (2.1 s; utterance alex 0.96 sam 0.00 other 0.04; 180 ms)`. The work is in
[`keryx_bridge/voiceid.py`](keryx_bridge/voiceid.py); the profiles and the calibration are made from recordings
in [`voiceid/`](../voiceid/README.md) and are not in git.

- `voiceid/install.sh [host]` puts them in `~/.local/share/keryx/voiceid` here or on the bridge's machine; restart
  the bridge after it. `install.sh` installs the `voiceid` extra (`sherpa-onnx`).
- `KERYX_VOICEID` (or `--voiceid DIR`) — another folder; without the folder, or with `--no-voiceid`, there is no tag.
- `keryx-bridge check` says whether voice ID is on and whom it knows.
- The voice ID log keeps every utterance it heard, to make it better from real days: per day a folder in
  `~/.local/share/keryx/voiceid/log/` with each utterance as 16 kHz WAV and `voices.jsonl` (tag, probabilities,
  cosines, pause, the transcript). Guests' voices land there too. `KERYX_VOICEID_LOG` moves it,
  `KERYX_VOICEID_LOG_DAYS` (90) is how long it keeps, `--no-voiceid-log` turns it off.

## MCP servers for the voice model

The voice model can use MCP servers itself, without Hermes: good for what is short and
simple, such as the lights. The bridge is the client (`keryx_bridge/mcp.py`), over Streamable HTTP only; the model gets
the tools as plain functions named `server__tool`. The servers are in [the settings file](#the-settings-file),
`~/.config/keryx/keryx.toml`, one `[mcp.<name>]` table each; the file is read again when it changes, without a
restart:

```toml
[mcp.hue]
url = "http://127.0.0.1:4830/mcp"
token_env = "HUEMCP_TOKEN"
tools = ["get_home", "set_light", "activate_scene"]
context = ["get_home"]
hint = "The lights at home: on and off, brightness, colour, scenes"
```

| Key | What |
|---|---|
| `url` | the server's Streamable HTTP endpoint |
| `token_env` | the name of the setting (in `bridge.env`) with its bearer token; leave it out when it needs none |
| `tools` | what the model may call, by name or pattern (`set_*`); nothing else is offered, so nothing is without it |
| `context` | tools called without arguments as every conversation starts; the answers go into the prompt, so that the model knows the names and the state of things. Only tools that change nothing |
| `hint` | what the server is for, in the prompt |
| `timeout` | seconds an answer may take (10), also while a conversation starts, which does not wait for it: more for a server that is slow to wake up |

- Whoever talks to the speaker can use these tools, and there is no confirmation: allow only what may go wrong.
- Music is not one of these servers: finding and playing it are the speaker's own tools, over its
  [music](#music) providers, and Hermes has the same ones.
- xAI sees the tools, the calls and the answers (names of rooms, say), but not the addresses and tokens.
- The servers are asked anew for every conversation, alongside the client secret for it. One that does not answer
  is left out of it, and what it is for goes to Hermes.
- `keryx-bridge check` tries every server and lists its tools; in the log, `MCP hue: …` tells when one comes or goes,
  and `xAI ← hue__set_light in 15 ms: …` what a call brought.
- These servers used to be in `~/.config/keryx/mcp.json` (`KERYX_MCP_CONFIG`), which is no longer read. While one
  is still there and the settings file names no server, the log says so when the bridge starts, and `keryx-bridge
  check` fails with its servers written out as the tables to paste into `keryx.toml`; then delete the old file.

## The speaker as an MCP server

The bridge is an MCP server itself: the speaker as a set of tools, for Hermes and for any other agent that is to work
it. It is how Hermes changes the volume, mutes the microphone, speaks on its own or ends the conversation: by
calling a tool over the network, from whatever machine it runs on, with no terminal and no scripts on the bridge's
machine. The server is at `http://<bridge host>:8765/keryx/mcp`, on the port the board connects to: MCP over
Streamable HTTP, answered with plain JSON (`keryx_bridge/mcpserver.py`; no event stream, no session).

| Tool | What it does |
|---|---|
| `set_volume` | the speaker's volume: `level` is 0–100, or a change such as `+10` or `-10`; answers with the volume the board reports |
| `mute_microphone` | the microphone off, for `minutes` or until unmuted. With nobody talking to the speaker, at once. During a conversation, once the answer in progress has been said (the board ends the conversation when it mutes, so muting at once would cut the very answer that says goodbye); if the user speaks again first, it stays on |
| `unmute_microphone` | the microphone back on |
| `say` | says `text` on the speaker, after any answer in progress, and answers once it has been played; `volume` (0–100, or `-20` / `+10` from the speaker's) says it quieter or louder without changing the speaker's volume. For reminders and timers, not for the answer to a request |
| `end_conversation` | ends the conversation once the answer in progress has been played, or at once with `now` |
| `speaker_status` | the board connected or not, its firmware, the volume, the microphone, whether a conversation is on, what music plays |
| `console` | a line of the board's console and what it printed; the board allows only its safe set |
| `list_wakes`, `label_wake` | the wake log: the latest wakes, and labelling one `false`, `true` or `none` (only while a [wake log](#wake-log) is kept) |
| `search_music`, `music_library`, `play_music` | the [music](#music), as the voice model has it: what every provider that is on finds (`query`, `kinds`, `limit`), the user's own playlists and saved tracks, what they played last and what they play most (`what`), and playing what was found by its `id`, now or queued (`when`). Each only where a provider that is on can do it |
| `music_control`, `now_playing`, `get_queue`, `mute_music`, `music_settings` | working what plays (pause, resume, stop, next, previous, shuffle, repeat, seek), what plays now and what comes next, the music's mute, and the five settings of its mix (on a bridge that plays music) |

They are the same capabilities the voice model has as its functions, each described once
(`keryx_bridge/capabilities.py`) and carried out by the same code as the `keryx-bridge` commands. A tool acts at
once, and nobody is asked first. The agent's own tools of the voice model (`ask_agent` and the rest) are not
offered here.

**Who may call.** Not whoever has the board's token: that one (`KERYX_BRIDGE_TOKEN`) opens the board's endpoints and
the [HTTP control](#http-control), and is refused here. Each client gets a token of its own:

1. Make a token, `python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`, and put it into
   `~/.config/keryx/bridge.env` under a name of your choice: `KERYX_CLIENT_HERMES_TOKEN=…`.
2. Name the client in [the settings file](#the-settings-file), with the setting that holds its token:

   ```toml
   [clients.hermes]
   token_env = "KERYX_CLIENT_HERMES_TOKEN"
   ```

3. Restart the bridge (the tokens of `bridge.env` are read when it starts; the list of clients itself is read
   again whenever the file changes). The log then says `MCP server: http://…/keryx/mcp for hermes; tools: …`, and
   `keryx-bridge check` lists the clients.

The client sends the token as `Authorization: Bearer …`. A request without a known client's token gets 401. With no
client in the file the server lets nobody in, and the log says at the start that it is off. Every call is logged
with the client's name: `MCP server: hermes → set_volume(level='-10')`. What a client may do is not told apart yet:
each sees every tool.

**Hermes.** Give the profile the speaker talks to this server under the name `keryx`, which is what the bridge's
prompt for Hermes calls it. In the profile's `config.yaml`, with the token in the profile's `.env` as
`KERYX_MCP_TOKEN` (the address and the token here are made up):

```yaml
mcp_servers:
  keryx:
    url: http://192.0.2.10:8765/keryx/mcp
    headers:
      Authorization: Bearer ${KERYX_MCP_TOKEN}
    enabled: true
```

```bash
KERYX_MCP_TOKEN=put-the-clients-token-here          # in ~/.hermes/profiles/<profile>/.env
```

With the bridge and Hermes on one machine the address is `http://127.0.0.1:8765/keryx/mcp`. Hermes then has the
speaker in every channel that reaches that profile, not only in answers to the speaker. The bridge's prompt for
Hermes (`prompts/live-agent.md`) says when to use which: a goodbye before muting, ending the conversation when the
user says it is over, labelling a false wake, speaking on its own at a low volume at night, and how to play music:
`search_music`, then `play_music` with the id found. Hermes needs no music service of its own for the speaker: see
[Music](#music), "Hermes". The "Device status" lines the bridge adds to every request tell only the speaker's state;
the shell scripts at the repository's root stay for people, and Hermes is no longer told of them.

## The agent

The voice model holds the conversation; what it cannot do itself (an action, the user's accounts and data, memory
from one day to the next) it hands to an agent. The agent is an extension of the bridge: a Python module behind an
interface (`keryx_bridge/agents/`, whose `__init__.py` says what an agent has to do), and Hermes is the one there
is (`agents/hermes.py`). Which agent is on is said in [the settings file](#the-settings-file), and read when the
bridge starts:

```toml
[agent]
kind = "hermes"        # or "none": a speaker without an agent
```

Without that table the agent is Hermes when `bridge.env` has `HERMES_URL` or `HERMES_API_KEY`, and none when it has
neither. So an installation from before this table goes on with Hermes and no file edited, and a bridge that was
given only an xAI key is a speaker without an agent. When the bridge starts, the log says which it is and why
(`agent: Hermes (…)`, `agent: none (…)`), and so does `keryx-bridge check`.

**Hermes.** `HERMES_URL` is its API server (`http://127.0.0.1:8642/v1` without the setting) and `HERMES_API_KEY` the
`API_SERVER_KEY` of Hermes' `.env`. To talk to another Hermes agent (profile) than the default one — say a `keryx`
profile with a faster model and fewer tools — give that profile an `API_SERVER_KEY` of its own in
`~/.hermes/profiles/<profile>/.env` and point the bridge at its prefix on the same listener:
`HERMES_URL=http://<host>:8642/p/<profile>/v1` with that key as `HERMES_API_KEY` (Hermes'
`gateway.multiplex_profiles`; the default agent's key is refused there).

The bridge and Hermes may run on different machines. There are two links between them and no third: the bridge calls
Hermes' API (`GET /models` and `GET /capabilities`; its runs API for a request: `POST /runs`, the run's events, its
steer and its stop; `POST /chat/completions` for the list of Hermes' services), and Hermes calls [the bridge's own
MCP server](#the-speaker-as-an-mcp-server) to work the speaker. The bridge runs no command of Hermes', reads no file
of its and knows no path on its disk.

A request is a run at Hermes, and a run goes on there whether anyone reads its answer or not. So the bridge stops
a run it has dropped (the task was cancelled, the user cut in on the answer, the conversation or the session is
over) in so many words, without waiting for that; a bridge that is killed in the middle of a request stops nothing,
and the run finishes by itself. A run that stops to have a person approve something cannot be answered from a
speaker: the bridge stops it, the speaker says «Не получилось: агент не ответил», and the log has what was asked
for.

**Without an agent** the voice model is not offered `ask_agent`, `steer_agent` and `cancel_agent`, and its prompt
leaves out every passage about an agent (in `prompts/live.md` they stand between marker lines, `<!-- with an agent
-->` … `<!-- either way -->`, and what is said in their place after `<!-- without an agent -->`; the marker lines
never reach the model). Everything else is the same: it talks, searches the web, works the speaker (volume,
microphone, a false wake, the end of the conversation), calls the tools of the [MCP servers for the voice
model](#mcp-servers-for-the-voice-model), works the [music](#music), and remembers the session's earlier
conversations. Asked for what only an agent could do (a timer, a reminder, a message, the calendar, remembering
something for good) it says in a sentence that it cannot. `say.sh`, the announcements and the bridge's own MCP server
work as with an agent; nothing is noted down for an agent that is not there.

**With the agent away** the speaker works too. The bridge does not wait for the agent when it starts (the service
starts at boot, before Wi-Fi and Hermes are up): it serves the board at once and looks for the agent beside that,
every 2 seconds while it does not answer. The voice model keeps the agent's tools; a request made meanwhile is tried
all the same, and when it fails the speaker says so («Не получилось: агент не ответил»), as after any failed
request. The log says what is wrong once, in words, and when the agent is back:

```
agent: Hermes does not answer at http://127.0.0.1:8642/v1 (ClientConnectorError: …): is it running there with its
       API server on (API_SERVER_ENABLED=true), and is HERMES_URL its address? The speaker works without it
       meanwhile, and the bridge goes on trying
Hermes is up after 31 s of waiting
agent: Hermes at http://127.0.0.1:8642/v1, model 'hermes-agent' (19 ms), takes a change to a request under way
```

The last words of that line are about `steer_agent` ([The conversation](#the-conversation)): of a Hermes whose
`GET /capabilities` has no `run_steer` it says `has no steer: a change to a request under way drops it and asks
anew`.

A key Hermes does not take, or an address that is not its API server, is said in the same way (`agent: Hermes at …
does not take the key (HTTP 401): HERMES_API_KEY in … has to be the API_SERVER_KEY of Hermes' own .env`) and stops
nothing either; the bridge then asks again every 30 seconds. So is a Hermes without the runs API: `that Hermes is
too old for this bridge and has to be updated`. `keryx-bridge check` tells the three cases apart: no agent is on,
the agent answers, or it is on and away (none of which fails the check), and fails on a wrong key or address and on
a Hermes that is too old. `GET /keryx/status` has `"agent"` and `"agent_up"`.

**What the agent can do.** The voice model's prompt lists the services connected to Hermes (its MCP servers), each
with a line on what it is for and the names of a few of its tools, so that it knows a service when the user names
one. They are learned over Hermes' API alone: one request, in a session of its own (`keryx-services-<date>-<time>`),
asks Hermes to list them as JSON, from the tools it has. That takes Hermes some ten seconds, so it is never done
when a conversation starts. The answer is kept in `~/.local/state/keryx/services.json`, and a conversation only reads
that file (again when it has changed, without a restart):

- Hermes is asked when the file is not there, in the background, once the bridge has reached it; and again only
  when you run `keryx-bridge services --refresh`, which you do after connecting a service to Hermes or taking one
  away. `keryx-bridge services` prints the lines as the voice model gets them.
- A description that stands in the file is never replaced, so one you wrote by hand stays for as long as Hermes
  still lists the service; empty it to get Hermes' own at the next refresh. The names of the tools are Hermes'
  each time.
- An answer that is not the list that was asked for changes nothing: the file and the lines stay as they were, and
  the log and the command say so.
- The bridge's own MCP server, which Hermes has as the service `keryx`, is left out of the lines: those are the
  voice model's own tools.
- A file written before the services were learned this way is read as it is.

**Another agent** is a module in `keryx_bridge/agents/` with a subclass of `Agent`, listed in `KNOWN` there: it says
whether it can be reached, takes a request (the text, the session's id, the notes, the speaker's state as lines)
and gives the answer as a stream of text, and may take a change to the request under way and tell what it can do.
The session, its phrases and the notes stay the bridge's.

## The settings file

`~/.config/keryx/keryx.toml` says what is joined to the bridge. `bridge.env` keeps the bridge's own options and
every secret; this file only names the settings that hold a token (`token_env`), so it can be shown and copied.
`install.sh` creates it from [`keryx.toml.example`](keryx.toml.example), which explains every section; in a
development checkout it is `keryx.toml` beside the repository's `.env` (ignored by git); `KERYX_SETTINGS` names
another place.

| Section | What |
|---|---|
| `[mcp.<name>]` | an MCP server whose tools the voice model calls itself: [MCP servers for the voice model](#mcp-servers-for-the-voice-model) |
| `[clients.<name>]` | who may use the bridge's own MCP server, with `token_env`: [The speaker as an MCP server](#the-speaker-as-an-mcp-server) |
| `[agent]` | `kind = "hermes"` or `"none"`: which agent the voice model hands its work to, if any ([The agent](#the-agent)). Read when the bridge starts |
| `[music]` | `providers = ["spotify", "mpris"]`: the [music](#music) providers that are on, in order of preference; without the key, every provider that can work on this machine |

The bridge reads the file again whenever it changes, without a restart: a new MCP server is there from the next
conversation, a new client from its next request (its token, in `bridge.env`, needs the restart), other music
providers from the next thing asked of the music. A file that cannot
be read stops nothing: the log says what is wrong with it (`settings: … cannot be read, what it said before it
changed stays: …`), and the bridge goes on with what it had. One wrong table is left out and named in the log, the
rest is used. `keryx-bridge check` reports the file, every MCP server and every client.

## The conversation

The conversation is held by one full-duplex voice model, xAI's Voice Agent API (`wss://api.x.ai/v1/realtime`): the
board's microphone goes up and the model's speech comes down over one WebSocket for the whole conversation. The
model hears the room while it talks, decides itself when a turn is over or the user interrupts (the bridge then
stops the board and tells the model how much of its answer was heard), and answers small talk and general questions
in its own voice, about half a second after the user stops. [The agent](#the-agent), Hermes, only does the work
(without an agent the model has no tools for it, and says what it cannot do):

- Simple current facts (the weather, the news, a result, a rate) the model looks up itself with xAI's `web_search`,
  in two or three seconds instead of a round trip through Hermes. xAI runs the search within the answer and sends no
  event for it, so the log cannot show whether it searched. `KERYX_LIVE_LOCATION` tells it where the speaker is, for the
  weather and the like; without it such a question goes to Hermes unless the user names the place. It works on the
  subscription; xAI's API price is $5 per 1000 searches, and whether a subscription is charged is not documented.
- Tools of [MCP servers](#mcp-servers-for-the-voice-model) you name in the settings file the model calls itself,
  through the bridge: the lights, say, in a fraction of a second.
- Anything else that needs an action or the user's data the model hands to the agent with three tools.
  `ask_agent` starts a task: a request to Hermes in the bridge's session, with the latest of the spoken
  conversation and the voice ID tag in front of it. `steer_agent` changes the task under way: the change goes to
  Hermes for the request it is working on, with the voice ID tag in front of it and nothing else, and Hermes takes
  it in at its next tool call and goes on with the work it has done. When Hermes is already writing its answer it
  finishes that one and answers the change after it, and the speaker says both. When the change is not taken (a
  Hermes without the steer, a refusal, a request that has not started there yet) that request is dropped and a new
  one carries the change; with none under way the change starts a task of its own. `cancel_agent` stops the task.
  After a call the bridge did not carry out the model gets a turn to put it right, since it has just told the user
  that it is being done.
- With [voice ID](#voice-id) the model knows who is speaking too: the same tag goes into its conversation as a line
  that is nobody's turn, when the speaker changes or the recognition becomes much more or less sure. The first one
  comes from the wake phrase itself, the last second of the board's wake clip, so the model knows who called before
  the first utterance is over (an utterance's own voice ID is ready only after the answer to it has begun). The
  names then reach xAI, as they reach Hermes.
- The model starts every conversation with nothing, so the bridge is its memory of the session: every phrase said
  or heard, with who said it, is kept in `~/.local/state/keryx/history.json`, and the conversations before the
  present one go into the prompt (the newest 6000 characters, each conversation under when it was). The model then
  goes on from them and answers "what did you tell me about …?" itself. It lasts exactly as long as Hermes' chat:
  when a wake word starts a new session (`KERYX_SESSION_TIMEOUT` without talk), the history starts empty
  too. What `say.sh` and the announcements said is kept as well.
- "Начни новую сессию" (`new_session`) does the same at once, in the middle of a conversation: Hermes gets a new
  chat, the kept phrases are deleted, and so is what was said so far from xAI's own context; a task under way is
  stopped. Hermes' long-term memory stays.
- The model's prompt lists the services connected to Hermes, its MCP servers, each with a line on what it is for
  and the names of some of its tools. The model then knows a service when the user names it or asks for what it
  does ("check my notes", "turn the light off") and hands the request over, and can say what it is connected to.
  Nothing is asked when a conversation starts: the list is read from `~/.local/state/keryx/services.json`, which
  Hermes is asked for once, over its API ([The agent](#the-agent), "What the agent can do").
- Hermes' answer is spoken sentence by sentence as it streams, each as a `force_message`: the exact text in the
  model's voice, speech tags included. While Hermes works the board plays its thinking loop and the model goes on
  talking. Interrupting Hermes' answer drops the rest of it, and Hermes hears about that with the next request.
- The speaker itself the model works at once, without Hermes: `set_volume` ("сделай потише" takes half a second,
  not the ten of a round trip through Hermes), `mute_microphone` (after its goodbye, for a time or until unmuted)
  and `false_wake` (labels the wake in the wake log, as `wake_label.sh false` does, and stops listening). And the
  music the speaker plays ([Music](#music)): it knows what it is, from its prompt as the conversation begins and
  from `now_playing` when asked, with the next few tracks and how many more are queued; `get_queue` tells the
  whole queue; `music_control` pauses, resumes, skips forward and back and sets shuffle;
  `play_music` plays a Spotify URI on the speaker or queues a track (the URI it gets from Spotify's search, a tool
  of an MCP server); `mute_music` silences the music while it goes on, which is neither a pause nor the microphone's
  mute.
- A conversation ends as usual (silence, a stop phrase, the end command, the stop button, a false wake), and the
  model ends it itself after a goodbye (`end_conversation`). A stop phrase is the bridge's own and acts at once;
  a goodbye in other words ("спасибо, это всё") ends it when the model has said its own.
- All of these functions, the agent's three included, are capabilities of one registry
  (`keryx_bridge/capabilities.py`), which describes each once: its name, its wording for the model, its arguments,
  what carries it out, and how the conversation goes on around a call. There are three ways. What is answered at
  once (the agent's tools, `new_session`, `end_conversation`) gives the model another turn only if it called
  without a word, was refused, or was told to do something more. What waits a moment for the board (`set_volume`,
  `mute_microphone`, `false_wake`) gives it one if it had not spoken, or if it did not work. What waits for a
  player (the music's tools) always gives it one, a single turn for all such calls made together, as the tools of
  the MCP servers do. The same registry is what [the bridge's own MCP server](#the-speaker-as-an-mcp-server) offers
  to agents.
- When the session with xAI cannot start, the speaker says why with a phrase recorded in advance (see
  [When a conversation cannot start](#when-a-conversation-cannot-start)).

The code is `keryx_bridge/live.py`. There are two prompts: `keryx_bridge/prompts/live.md` is the realtime model's
instructions, and `keryx_bridge/prompts/live-agent.md` Hermes' system prompt, which Hermes layers on top of its
own: its requests come restated and already acknowledged, so it answers with the result only, short and written for
the ear, in Russian by default, with xAI's speech tags where they help (`[laugh]`, `[pause]`, `<whisper>…</whisper>`,
`<singing>…</singing>` and the rest). The bridge appends a "Device status" section to it with every request: the
speaker's state (the volume, the microphone, what plays, whom voice ID knows, the date and time) and where the
bridge's code, config and service are, on the machine the bridge runs on. What Hermes does to the speaker it does
with the tools of [the bridge's own MCP server](#the-speaker-as-an-mcp-server), which the prompt calls the `keryx`
server.

| Option | What |
|---|---|
| `--live-voice` (`KERYX_LIVE_VOICE`) | eve, ara, rex, sal or leo; default `--voice` (`XAI_VOICE`) |
| `--no-live-web-search` (`KERYX_LIVE_WEB_SEARCH=off`) | the model does not search the web itself; such questions go to Hermes |
| `--live-location` (`KERYX_LIVE_LOCATION`) | "City, Country" or just the country, for local searches; it goes to xAI |
| `--live-silence 700` | ms of silence after which the user's turn is over |
| `--live-threshold` (`KERYX_LIVE_THRESHOLD`) | how sure xAI's voice detection must be that it hears speech, 0..1 (xAI's default 0.85) |
| `--live-mic-gain 10` (`KERYX_LIVE_MIC_GAIN`) | dB applied to the microphone on its way to xAI: the board gives ordinary speech at about −33 dBFS, and xAI does not take what is quieter than about −40 for speech. With +10 dB the fake board's speech was heard whole down to −46. Voice ID and the wake check hear the microphone as it is. Keryx's own echo is raised as well |
| `--live-duck -12` | dB applied to the microphone while Keryx is talking, to keep its echo under the voice detection |
| `--no-barge-in` | talking over Keryx does not stop the board: what xAI has sent of the answer is played out (xAI itself still stops writing it) |
| `--live-prompt` (`KERYX_LIVE_PROMPT_PATH`) | the model's instructions |
| `--live-agent-prompt` (`KERYX_LIVE_AGENT_PROMPT_PATH`) | Hermes' system prompt |

What the log shows: `xAI → speech started` (`OVER KERYX` when it was talking, with the microphone level), `xAI →
heard …` with the share of the words that Keryx itself had said, the time from the end of the user's speech to the
first audio, every request to Hermes, and a line at the end of every conversation counting the interruptions that
look like Keryx's own echo. `--save` keeps what went to xAI as WAV. The board stops streaming 120 s after a wake
word, which ends the conversation.

## Signing in to xAI

The session of a conversation is opened with a short-lived client secret, which the bridge mints itself for every
conversation (`keryx_bridge/xai.py`), on one of two credentials:

- the xAI subscription (SuperGrok or X Premium+) the bridge is signed in to. `keryx-bridge xai login` prints an
  address and a code: open the address in a browser on any device and approve the code (OAuth's device-code flow at
  `auth.x.ai`). The tokens are kept in `~/.local/state/keryx/xai.json`, for the owner only, and the bridge renews
  them itself; a running bridge sees a new sign-in at once, without a restart. xAI registers no clients for others,
  so the sign-in is made as the public client of xAI's own Grok CLI, which has no secret (`KERYX_XAI_CLIENT_ID` and
  `KERYX_XAI_SCOPE`, should xAI change them);
- the API key, `XAI_API_KEY`, billed by the minute: when nobody is signed in, or xAI does not take the sign-in (the
  subscription's limit, a sign-in it has ended, its servers away).

That is the order (`KERYX_XAI_AUTH=auto`); `subscription` or `api-key` there leaves one of them only. Nothing of
Hermes' installation is used for it. The log of every conversation says which credential it was, and why not the
one before it:

```
live: client secret by the API key, since the subscription: not signed in: run `keryx-bridge xai login` in 183 ms
```

| Command | |
|---|---|
| `keryx-bridge xai login` | sign in: prints the address and the code, then waits for the approval |
| `keryx-bridge xai status` | whether the bridge is signed in, until when the access token lasts, whether a key is set |
| `keryx-bridge xai secret [--auth auto\|subscription\|api-key]` | mint a client secret now: says by which credential and how fast |
| `keryx-bridge xai logout` | forget the sign-in |

`KERYX_LIVE_MODEL` names the realtime model (`grok-voice-latest`). What Keryx says outside a conversation (`say.sh`,
announcements, the recorded phrases below) is xAI text-to-speech on `XAI_API_KEY`, in the voice `XAI_VOICE`, and so is
the wake check's transcription: the sign-in is for the conversations only.

## When a conversation cannot start

Without a session there is no voice model to say what is wrong, so the speaker says a phrase recorded in advance,
in Keryx's voice, that tells why; then the conversation is over, and the next wake word tries again.

| Kind | When |
|---|---|
| `no-credentials` | there is nothing to ask xAI with: the bridge is not signed in and has no key (or `KERYX_XAI_AUTH` leaves only the one that is missing) |
| `limit` | the subscription's or the key's limit is reached |
| `refused` | xAI does not take the sign-in or the key |
| `unreachable` | xAI does not answer, or the network is down; also when no client secret has come within 15 s |
| `failed` | anything else: xAI did not take the session's settings |

- The texts are in [`keryx_bridge/failure_phrases.txt`](keryx_bridge/failure_phrases.txt), a line `kind: text` each,
  in spoken Russian. `KERYX_FAILURE_PHRASES_PATH` (or `--failure-phrases FILE`) names a file of your own in the same
  form, for a household that speaks another language; a kind it leaves out keeps the bundled text.
- Each phrase is synthesized once with xAI text-to-speech, in the voice `XAI_VOICE` and at the rate the board is
  sent, and kept as a WAV file in `~/.local/state/keryx/phrases`. A wake then only reads a file, so the phrase is
  said with xAI away too. A changed text or voice is recorded anew and the old file removed.
- The bridge records what is missing in the background when it starts, and again after a wake that found a phrase
  missing, never while a wake waits for it. While a phrase is not recorded, the board's own "end" sound is played
  in its place.
- `keryx-bridge phrases` records what is missing and lists them with their lengths; `--refresh` records them all
  anew. Give it `--voice` and `--tts-rate` when the service runs with them.
- The log has the reason in full, for every credential that was tried, and what was said:

  ```
  live: no session with xAI (no-credentials): the subscription: not signed in: run `keryx-bridge xai login`
  live: saying the recorded phrase for it, 5.1 s: 'Не могу начать разговор: я не вошёл в аккаунт xAI, и ключа …'
  ```

## Wake log

Every wake word is kept for training it: at each detection the board POSTs the last 3 s the wake word heard (its
own input, the ASR beam at 16 kHz, ending at the detection) to `/keryx/wake-clip`, and the bridge saves it at once
as `~/.local/share/keryx/wakes/<YYYY-MM-DD>/<HHMMSS-mmm>.wav` with a JSON of the same name: time, score and the
user's `label`. The id of a wake is `<YYYY-MM-DD>/<HHMMSS-mmm>`. The label comes from the conversation: say "это
было ложное срабатывание" and the voice model labels the wake that started it (`false_wake`) and stops listening;
`wake_label.sh false` labels the latest wake by hand, and Hermes can with its `label_wake` tool. False wakes go into
the wake word's
negatives ([../wakeword/README.md](../wakeword/README.md)).

**Wake check.** The wake word on the board sometimes fires on room noise (a creak, a whistle). So each clip also
goes to xAI's batch speech-to-text with the wake phrase as key terms (`keyterm`: "Hey Keryx", "Хэй Керикс",
"Керикс", "Keryx"); without them xAI writes a real wake as "Hey kids" or "Take care", with them as "Hey Keryx", while
noise comes back empty. The clip ends the moment the wake word fires, before the end of "Keryx", so xAI transcribes
it twice: as it is, and with the 0.3 s that follow from the board's microphone stream. The wake stands when either
transcript has a word that is Keryx in one of its spellings, or the "hey" in front of it (the name is what xAI loses
first: "Hey", "Hey Kex"). Otherwise (nothing heard, or other words) the conversation that wake started ends at once,
about a second after the wake, with the board's end chime and ring. The clip's JSON gets `"stt"` (what xAI heard) and
`"guess"` (`"true"` or
`"false"`; wakes in the middle of a conversation are only noted). If xAI does not answer within 2 s, the wake
stands. The key terms also pull towards Keryx what merely sounds like it ("Hey, Eric"): this catches noise, not
similar words. `KERYX_WAKE_CHECK=off` (or `--no-wake-check`) turns it off, `KERYX_WAKE_KEYTERMS` (comma-separated,
or `--wake-keyterms`) changes the key terms, `--wake-check-timeout` the 2 s.

`KERYX_WAKES` (or `--wakes DIR`) moves it, `--no-wakes` turns it off. The clips are the household's voices: they
stay on this machine and out of git. A clip is 96 KB; nothing is deleted.

## Announcements from other agents (ntfy)

`say.sh` works only on the bridge's machine, and the `say` tool of [the bridge's own MCP
server](#the-speaker-as-an-mcp-server) only for an agent that can reach the bridge and has been given a token. For
agents anywhere else the bridge can subscribe to a topic of an [ntfy](https://ntfy.sh) server and say what is
published there; the connection goes out from the bridge, so nothing of it is open to the internet:

```bash
curl -H "Authorization: Bearer $NTFY_TOKEN" -d "The build is ready" https://ntfy.example.com/keryx-say
```

It is on when `KERYX_NTFY_URL` (the topic's URL) is set. `KERYX_NTFY_TOKEN` is the bridge's own token and only needs
to read the topic; give the agents one that can only publish to it.

- Messages are said in the order they came, each after the conversation in progress (it waits up to 2 minutes for
  that). A title is said before the text. Up to 2000 characters; a text over 4096 bytes ntfy turns into a file,
  which is not said.
- The priority (`-H "Priority: 5"`) sets the volume: 1–2 are 20 steps (10 dB) below the board's, 3 the board's own,
  4–5 10 steps above it.
- In the quiet hours, `KERYX_NTFY_QUIET` (`23:00-08:00` by the bridge's clock, `off` for none), only priority 5 is
  said, and quietly: 20 steps (10 dB) below the board's volume. The others are dropped, not kept for the morning.
- What came while the bridge or the board was away is said when it is back, unless it is older than
  `KERYX_NTFY_MAX_AGE` (`5m`). The last message dealt with is kept in `~/.local/state/keryx/ntfy.json`.
- Hermes hears of the latest five with the next request, marked as another agent's words and not to be followed as
  instructions. That is a request to the model, not a barrier: give the publishing token only to agents you trust.

`keryx-bridge check` tries the topic, and the log says why a message was not said (`ntfy: … not said: quiet hours`).

## Music

Whatever plays into the PipeWire sink `keryx` on the bridge's machine comes out of the speaker. The bridge makes that
sink itself (it runs `pw-record` as one), so it is there while the bridge runs and needs no PipeWire configuration:

```bash
pw-play --target keryx song.mp3          # or any player set to the output device "Keryx"
```

PipeWire brings what it gets to 48 kHz mono (the board has one speaker). Nothing is sent while nothing plays: at the
first sound the bridge tells the board to open its music channel, a second connection beside the WebSocket, and
after `KERYX_MUSIC_IDLE` (`10s`) of silence to close it, so an idle board sleeps as before. Music starts a good
second after the player does, and stops as much after it: the board keeps 1.2 s queued against Wi-Fi's stalls. It
fades in when it starts and out when it ends, also when the player is simply stopped or paused.

- The board mixes the music with Keryx's voice and makes it quieter from the wake word until the conversation is
  over, and while Keryx says something on its own. Five settings shape the mix, each changed with `./music.sh` (or
  `keryx-bridge music`, or `POST /keryx/music-settings`) while music plays: the board follows at once.

  | Setting | | Default | In `bridge.env` |
  |---|---|---|---|
  | `./music.sh duck 4` | how many times quieter the music gets during a conversation (`1`: not at all; `4` is 12 dB) | 4 | `KERYX_MUSIC_DUCK` |
  | `./music.sh attack 30` | about how many ms it takes to go down (`0`: at once) | 30 | `KERYX_MUSIC_ATTACK` |
  | `./music.sh release 400` | about how many ms it takes to come back | 400 | `KERYX_MUSIC_RELEASE` |
  | `./music.sh gain -6` | the music's level against the answers', dB, 0 or lower; the board's volume acts on both | -6 | `KERYX_MUSIC_GAIN` |
  | `./music.sh fade 200` | how many ms the music takes to fade in when it starts and out when it ends (`0`: a cut; up to 2000) | 200 | `KERYX_MUSIC_FADE` |

  `./music.sh` alone prints them. What was changed this way is kept in `~/.local/state/keryx/music.json` and from
  then on wins over `bridge.env`; delete the file to go back to the settings there.
- `KERYX_MUSIC_SINK` names the sink (`keryx`); `KERYX_MUSIC=off` turns all of this off. It is off by itself where
  there is no `pw-record` (a Mac): such a bridge has no channel to the board and plays nothing, and its providers
  (below) still find music.
- The board must run a firmware that plays music (its `hello` says so; the log tells when it does not).

The log shows the channel every 10 s: `board → music playing, 1180 ms queued (at least 940), -35 ppm, ran dry 0
times, …`. `ran dry` counts the times the board's buffer emptied: the player paused, or Wi-Fi stalled for longer
than the buffer.

**Providers.** The channel knows nothing of who plays. What there is to play, what plays now and the orders to it
go through *music providers*, small modules inside the bridge (`keryx_bridge/providers/`), each behind the same few
questions and orders:

| Provider | What it is | What it can do |
|---|---|---|
| `spotify` | [Spotify](#spotify): its Connect receiver on this machine plays, the bridge's own read-only client of Spotify's Web API finds | search, the user's playlists and saved tracks, what they played last and play most, play and queue by id, what plays and what is paused, the queue, pause, resume, next, previous, shuffle, repeat, seek. Without a receiver on the machine it only finds |
| `mpris` | any MPRIS player on the machine's session bus (`busctl`) | what it plays, pause, resume, stop, next, previous |

Which are on is `providers` in the `[music]` table of [the settings file](#the-settings-file), in order of
preference: `providers = ["spotify", "mpris"]`. Without the key, every provider that can work on the machine is on
(Spotify where its receiver is installed); `providers = []` turns them all off. A change is taken without a
restart, and `keryx-bridge check` lists the providers that are on and what each can do there. A thing found has an id
that starts with its provider's name (`spotify:track:…`), so the id alone says who plays it. One provider plays at a
time: when one starts, what another was playing is paused; pause, skip and "what plays" go to whichever plays now.
Adding a provider (a player with a local library, say) is a module in `keryx_bridge/providers/`, whose own words say
what it has to answer.

**The music tools.** One set, the same for the voice model and for the clients of
[the bridge's own MCP server](#the-speaker-as-an-mcp-server) (Hermes), described once in
`keryx_bridge/capabilities.py`. No tool, argument or schema names a provider: results are labelled with theirs.

| Tool | What it does | Offered when |
|---|---|---|
| `search_music` | `query`, `kinds` (track, album, artist, playlist) and `limit` of each kind: what every provider that can search found, each result with its provider and its id | a provider that is on can search |
| `music_library` | `what`: the user's `playlists`, their `saved` tracks, the `items` of one playlist by its `id`, what they played last (`recent`), or what they play most (`top_tracks`, `top_artists`, over a `period` of `month`, `half_year` or `year`) | a provider that is on has a library |
| `play_music` | plays what an `id` names, `when`: `now`, or `queue` after what plays | a provider that is on can play, or find: where nothing can play what was found (no receiver), the answer says so |
| `music_control` | `action`: `pause`, `resume`, `stop`, `next`, `previous`, `shuffle_on`, `shuffle_off`, `repeat_one`, `repeat_all`, `repeat_off`, or `seek` with a `position` in seconds | music plays from this machine, and a provider is on |
| `now_playing` | what plays now, as far as it is known | music plays from this machine |
| `get_queue` | what plays and every track queued after it | a provider that is on has a queue |
| `mute_music`, and for clients `music_settings` | the music's mute on the board, the five settings of the mix | music plays from this machine |

The words of these descriptions, and of the "Music" part of the voice model's prompt, decide whether the speaker
finds and plays what it was asked for; they were tuned on a real speaker and are written as bare steps, without
reasons (an explanation made an agent decline more often, see "Hermes" below). They make the model search first, ask
for the kinds that were meant and three of each, play in the same turn without asking which result was meant unless
they are really different things, and never make an id up. Change them only with a measurement over several
conversations (`tools/fake_board.py --say "Включи …"` shows the calls in the bridge's log).

**What is playing.** The bridge tells, as far as its machine knows it: whether anything plays and for how long, the
program whose stream is linked to the sink (`pw-dump`) with the tags it gave PipeWire (title, artist, album; for
`pw-play` the file's name), and from an MPRIS player on the session bus (`busctl`) the title, artist, album,
position and length. A player is taken for the stream's when it is the same process; a stream that says nothing of
itself gets the only player that is playing. Spotify's receiver (Soloist) has no MPRIS, so when the stream is its
own the bridge asks it itself (`soloist ctl now --json`: title, artist, album, position, length, the track's URI and
the playlist or album it plays from), and asks it too when nothing sounds, since it alone knows of a track that is
paused on this speaker. Only what is known is told:
`{"playing": true, "for_s": 95, "app": "pw-play", "file": "song.mp3", "artist": "…"}`, with a player also `"title"`,
`"album"`, `"position_s"`, `"duration_s"`, `"player"` (from Spotify `"uri"` and `"context"` instead of `"player"`);
`{"playing": false}` otherwise, and with a track paused in Spotify
`{"playing": false, "paused": true, "app": "Spotify", "title": …}`. It goes

- to the voice model: a line among its prompt's parameters (`Music from the speaker, as this conversation
  began: playing, "Title" by Artist, at 1:23 of 3:35, from Spotify; next: "One", "Two", "Three"; 9 more in the
  queue`) and the tool `now_playing` for a fresh answer ("что сейчас играет?");
- to Hermes, as a line of the "Device status" section, with every request;
- to `GET /keryx/status`, as `now_playing` beside the plain `music` flag.

**What comes next.** Spotify's receiver also tells its queue (`soloist ctl queue <n> --json`): first what was added
to the queue (`"from": "queue"`), then the rest of the album or playlist that plays (`"from": "context"`), then
what Spotify adds by itself once that is over (`"from": "autoplay"`).
`now_playing` carries the first three as `"next"` and their number as `"queued"` (up to 30, `"queued_more"`
beyond). The whole of it, up to 30 tracks with title, artist and URI, is the voice model's tool `get_queue` ("что
дальше?", "что в очереди?"), `./music.sh queue` and `GET /keryx/music-queue`. Another player's queue cannot be read.

While music plays the bridge looks every 5 s, and every 10 s while a track is paused in Spotify, so a
conversation's prompt never waits for it; the log says when what plays changes (`music: playing, …`,
`music: paused in Spotify: …`).

**Finding music.** `search_music` asks every provider that can search at once, each for no longer than its own
timeout (6 s), so a slow or failing one costs only its own results and is named in the answer (`"failed"`):
`{"results": [{"provider": "spotify", "id": "spotify:track:…", "kind": "track", "title": …, "artist": …,
"album": …}, …]}`, grouped in the providers' order. `music_library` reads the user's own music the same way. People
have both as `./music.sh search get lucky daft punk`, `./music.sh library playlists` (or `saved`, or `items <ID>`),
and as `GET /keryx/music-search` and `GET /keryx/music-library`. What is found is played by its id.

The library also tells what the user listens to, so that "включи что-нибудь из того, что я слушаю" has something to
go by: `recent`, the tracks played last, the latest first and each once; `top_tracks` and `top_artists`, the most
played first, over about four weeks (`month`), six months (`half_year`, when no `period` is given) or a year
(`./music.sh library recent`, `./music.sh library top_artists --period year`). A provider that has a library and
keeps no such list is named in `"failed"`, and the others answer. With Spotify it is the account's listening, on
every device and not on this speaker alone, and at most the last 50 plays. Ten come without a `limit`.

**Working what plays.** The providers take orders, from the voice model and from agents (`music_control`,
`play_music`), from `./music.sh` and from `POST /keryx/music-control`:

| Order | What it does | Who carries it out |
|---|---|---|
| `./music.sh pause`, `resume` | pause what plays; resume what was paused, also after the channel has closed | Spotify's receiver over its local control (`soloist ctl pause` / `play`), or an MPRIS player (`busctl`) |
| `./music.sh stop` | done with the music, which is more than a pause: it is stopped, the track is no longer told of as paused (to the voice model, the agent, `music now`), and the music's mute is lifted. Music that plays again, or any other order, ends that; `resume` still brings the track back | an MPRIS player's own Stop; Spotify has no stop, neither over Connect nor in its receiver, so there it is a pause that the bridge stops telling of |
| `./music.sh next`, `previous` | the next track; the previous one, or the start of this one when there is none | the same |
| `./music.sh shuffle_on`, `shuffle_off` | shuffle | Spotify's receiver |
| `./music.sh repeat_one`, `repeat_all`, `repeat_off` | repeat the track, or the album or playlist that plays | Spotify's receiver (`soloist ctl repeat track` / `context` / `off`) |
| `./music.sh seek 90` | move to a position in the track, in seconds or as `1:30` | Spotify's receiver (`soloist ctl seek <ms>`) |
| `./music.sh play <ID>` | play what an id names (a track, an album, an artist, a playlist), in place of what plays; with Spotify the speaker becomes its active device by itself | the provider whose id it is: Spotify's receiver (`soloist ctl play <uri>`) |
| `./music.sh queue <ID>` | add a track after what plays | the same |
| `./music.sh mute`, `unmute` | silence the music while it goes on, and bring it back | the board: the bridge sends it a level at which nothing is heard (`music_set`) |

- Nothing of this goes through Spotify's Web API: the receiver is on the same machine, and an order takes 0.1–0.9 s
  with the look at what came of it. `soloist ctl` itself says nothing, so the bridge asks the receiver before
  (is there anything to pause, is there a next track) and after (which track it is now), and answers with that:
  `{"status": "paused", "title": "…", "artist": "…"}`, `{"status": "there is no next track", …}`,
  `{"error": "…"}`. What plays from anything else (`pw-play`) cannot be worked: the answer says so, and so does an
  order the provider that plays cannot carry out (an MPRIS player has no seek here).
- Finding music is not the receiver's job: the `spotify` provider asks Spotify's Web API with the bridge's own
  client, and what comes back is a Spotify URI, which is the id the receiver plays. [Spotify](#spotify) below says
  how the receiver and that client are set up.
- The mute is the speaker's, not the player's: it works for whatever plays, leaves Spotify's own volume where the
  user put it, and comes back at the `gain` setting, also one changed meanwhile. Keryx's voice is not affected.
  It lasts until `unmute`, until new music is asked for with `play`, or until the bridge restarts; while it is on,
  `now_playing`, the prompt's line and the answers to orders say `muted`.

**Hermes.** The agent plays through the speaker, with the same music tools, over
[the bridge's own MCP server](#the-speaker-as-an-mcp-server): `search_music`, then `play_music` with the id found.
It needs no music service of its own, and whatever it plays comes out of this speaker, never out of whichever
device the account happens to be active on. Plain requests (play this, pause, next) the voice model does itself, in a
fraction of a second; music as part of a larger task ("something calm for the evening", music at a set time) goes to
Hermes, and the bridge's prompt for it (`prompts/live-agent.md`) gives the steps. In a chat with Hermes there is no
bridge and no such prompt in between, so the same steps go into the profile's `SOUL.md`, where they are always in
context:

```markdown
## Music on this speaker

To play music on this speaker:

1. `mcp__keryx__search_music` {"query": "<what was asked for>", "kinds": "track", "limit": 3}  (or "album", "artist",
   "playlist")
2. `mcp__keryx__play_music` {"id": "<the id found>", "when": "now"}

Step 1 is the search for everything asked for by name: a song, an album, an artist. Ids or Spotify links the user
gave go straight into step 2, one call each: the first with "when": "now", the others with "when": "queue". Then say
in a few words what plays.

Pause, resume, next, previous: `mcp__keryx__music_control` {"action": "pause"} (or "resume", "next", "previous",
"shuffle_on", "shuffle_off", "repeat_one", "repeat_all", "repeat_off"; "seek" with "position" in seconds). When the
user is done with the music ("выключи музыку", "хватит"): {"action": "stop"}. Queue:
step 1, then `mcp__keryx__play_music` with "when": "queue". What plays: `mcp__keryx__now_playing`; the queue:
`mcp__keryx__get_queue`.

Only for "мой плейлист …": `mcp__keryx__music_library` {"what": "playlists"}, then `mcp__keryx__play_music` with the
playlist's id. Only for "мои любимые": `mcp__keryx__music_library` {"what": "saved"}, then `mcp__keryx__play_music`:
the first id with "when": "now", the others with "when": "queue". What the user played last, and what they play most:
`mcp__keryx__music_library` {"what": "recent"} (or "top_tracks", "top_artists").
```

Three things made the agent play reliably in a plain chat (gpt-6.2-sol; counted over fresh sessions, each a single
request such as "включи Get Lucky") when it still played with a third-party Spotify server's tools, and each of them
alone did not; they are kept, and have not been counted again with the speaker's own tools:

- The rule as steps and nothing else. Written as an explanation (the subscription, what may be played, what not to
  answer) the same content made the model decline more often, with "I cannot start it from Spotify's catalogue,
  send me the audio file": 1 of 5 played, against 12 of 12 with the bare steps.
- No `spotify` skill (`skills: disabled: [spotify]` in the profile's `config.yaml`). Hermes ships one that describes
  the tools of its own Spotify plugin; the agent opens it on every music request, and whatever its text the answer
  after reading it was often the refusal: 9 of 15 played with the skill, 12 of 12 without.
- The tools as functions (`tools: tool_search: enabled: off`). Behind Hermes' tool search the agent has to discover
  the play tool before it can call it, and when it did not take that step it answered that it could not play. The
  price is the prompt: about 35 thousand tokens a request with the servers of that profile instead of about 14
  thousand (nearly all of it read from the cache); the time to an answer is the same, 8–12 s.

## Spotify

Spotify on the speaker is the music provider `spotify` with two things beside the bridge, on its machine; neither is
installed by `install.sh`, and what follows is how it was set up on a Raspberry Pi 5 (Debian 13, no root needed):

| Piece | What it is | What it does here |
|---|---|---|
| the receiver | [Soloist](https://github.com/spotify/soloist), Spotify's own headless Connect client (a closed binary; Linux aarch64) | appears in Spotify as the device "Keryx" and plays into the PipeWire sink `keryx`, so into the [music](#music) channel; the bridge works it over its local control (`soloist ctl …`): play, pause, next, previous, seek, shuffle, repeat, the queue |
| a developer app | made by the account's owner in Spotify's developer dashboard | the Client ID and Secret with which the bridge's own client (`keryx_bridge/spotify_web.py`) asks Spotify's Web API, read-only: search, the user's playlists, a playlist's tracks, the saved tracks |

So "включи …" is the model's `search_music` (the Web API, from the bridge itself), then its `play_music` with the id
found (the receiver, locally); pause, next and the rest never leave the machine. Nothing is ever ordered through the
Web API, so nothing can start on another device of the account.

**Setting it up**

1. A Spotify Premium account. In the [developer dashboard](https://developer.spotify.com/dashboard) create an app
   with the Redirect URI `http://127.0.0.1:8888/callback` (not `localhost`) and note its Client ID and Client Secret;
   there too generate a *Spotify Soloist API Key*, which is personal to the account that will play.
2. The receiver: download Soloist for Linux aarch64 (its repository says where), unpack it into
   `~/.local/opt/soloist/`, put [`spotify/wait-sink.sh`](spotify/wait-sink.sh) beside it, and save the key:
   `echo "$KEY" | ~/.local/opt/soloist/soloist setup-api-key`. Make its two writable directories,
   `mkdir -p ~/.local/share/soloist ~/.cache/soloist` (the confined unit binds them and does not start without
   them), and install [`spotify/keryx-soloist.service`](spotify/keryx-soloist.service) as a systemd user unit.
   Then, once, pick the device "Keryx" in the Spotify app on a phone in the same network: the receiver keeps that
   session in `~/.local/share/soloist` and logs in by itself from then on.
3. The bridge's own client: the app's keys into `~/.config/keryx/bridge.env`, and a restart of the bridge, which
   reads them when it starts:

   ```bash
   SPOTIFY_CLIENT_ID=…
   SPOTIFY_CLIENT_SECRET=…
   SPOTIFY_REDIRECT_URI=http://127.0.0.1:8888/callback     # the app's Redirect URI, character for character
   ```

   Search works from then on, with the app's keys alone: `keryx-bridge spotify status` says whether Spotify takes
   them, `keryx-bridge spotify search get lucky` tries it.
4. The sign-in, for the user's playlists and saved tracks, what they played last and what they play most:
   `keryx-bridge spotify login` on the bridge's machine. It prints an address to open in a browser, where the
   account's owner signs in and lets the app read the library and the listening history (read scopes only), and
   then waits for Spotify's redirect to `SPOTIFY_REDIRECT_URI`:
   - a browser on the same machine, or with that port forwarded (`ssh -L 8888:127.0.0.1:8888 <the bridge's
     machine>`): the sign-in finishes by itself;
   - a machine reached over ssh, a browser elsewhere: the browser cannot open that page and shows the address it was
     sent to, with the code in it. Copy the address from its address bar, paste it into the terminal where `login`
     waits, and press Enter.

   The sign-in is kept in `~/.local/state/keryx/spotify.json` (mode 600), and a running bridge takes it by itself. It
   lasts 180 days, Spotify's limit on a sign-in however often it is renewed: then `keryx-bridge spotify login`
   again. Until then, and after it has ended, search goes on working, and `music_library` answers with the sentence
   that says to sign in. A sign-in made before the bridge asked for the listening history does not cover it:
   `keryx-bridge spotify status` and `keryx-bridge check` say so, `recent` and the two `top_…` answer with the
   sentence that says to sign in again, and the playlists and saved tracks go on working meanwhile.
5. `keryx-bridge check` should then say `ok music providers: … spotify: finds music, plays` and `ok Spotify's Web
   API`, and the bridge's log `music: the providers that are on: spotify (finds music; plays), …`.

**Moving from the third-party server.** Before the bridge had a client of its own, search went through
[`mcp-server-spotify`](https://github.com/llyfn/spotify-mcp), a third-party MCP server on `127.0.0.1:8767` that the
voice model and Hermes both used. Whoever set that up takes it away once the steps above are done:

1. The keys: `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET` and `SPOTIFY_REDIRECT_URI` move from
   `~/.config/keryx/spotify.env` to `bridge.env` (step 3), and `SPOTIFY_MCP_AUTH_TOKEN` goes from `bridge.env`. The
   old server's login does not carry over: sign in anew (step 4).
2. The voice model: the `[mcp.spotify]` table goes from `keryx.toml` (or the `spotify` entry from the old
   `mcp.json`). Its hint, which told the model how to find and play, is now part of the music tools' own
   descriptions.
3. Hermes: the `spotify` server goes from the profile's `config.yaml` (`mcp_servers`) and `SPOTIFY_MCP_AUTH_TOKEN`
   from its `.env`; the speaker's own server, `keryx`, is what it plays with
   ([The speaker as an MCP server](#the-speaker-as-an-mcp-server)). The "Music on this speaker" section of its
   `SOUL.md` is replaced by the one in [Music](#music), "Hermes": no device id is needed any more. Then run
   `keryx-bridge services --refresh`: the voice model was told that Hermes has a `spotify` service, and for as long
   as that line stands in `services.json` it may hand a request for music to the agent instead of searching itself
   ([The agent](#the-agent), "What the agent can do").
4. The server itself: `systemctl --user disable --now keryx-spotify-mcp`, then delete
   `~/.config/systemd/user/keryx-spotify-mcp.service`, its virtual environment `~/.local/share/spotify-mcp`, its
   tokens `~/.spotify-mcp` and `~/.config/keryx/spotify.env`, and `systemctl --user daemon-reload`.

**Worth knowing**

- Spotify Premium is needed: for the Soloist API key and for playing.
- A build of the receiver stops working after 90 days (it exits with status 10, and the unit then does not restart
  it): download the current one into the same place.
- The receiver's unit is part of `keryx-bridge.service`, since the sink is the bridge's: restarting the bridge
  restarts the receiver, which then is not Spotify's active device until something is played on it (`play_music`,
  `./music.sh resume`, or the Spotify app), and its own volume is back at the unit's `--initial-volume`.
- The volume in the Spotify app is the receiver's own, a factor on Spotify's music before it reaches the speaker;
  the speaker's volume, the knob and `set_volume`, acts on everything. Keep Spotify's at 100.
- Spotify tells the tracks only of the user's own playlists (since February 2026); any playlist can still be played
  whole, by its id. Search gives at most 10 results of a kind.
- All the apps of one developer account share its quota of requests: when Spotify limits them, the answer says for
  how long, and nothing is asked of it until then.
- Spotify's [developer policy](https://developer.spotify.com/policy) restricts apps that let a user control Spotify
  by voice: this is a personal setup at its owner's risk, and Spotify may revoke the app's Client ID.

**Confinement.** The receiver's unit is sandboxed with what systemd gives a user unit without root, because it is a
closed binary and a user service otherwise has the user's whole account: an empty root file system with only the
system's libraries, the program's own files and state, and the PipeWire socket bound into it, so no home directory
(the bridge's settings and its Spotify sign-in among it), no Docker, D-Bus or systemd sockets, no ssh agent; a PID
namespace of its own and no `ptrace`, so no other process's memory or environment; a clean environment; no devices.
The comments in the unit file say what each line closes and what was tried. What it cannot close: the network (the
receiver streams from Spotify and listens for the app; a user unit cannot filter addresses), and PipeWire, through
which a client can record what plays on that machine (music only: the board's microphone reaches the bridge over the
network, not through PipeWire).

## HTTP control

For people and their scripts: what the `keryx-bridge` commands and the shell scripts at the repository's root call.
On the bridge's port, with the board's token, `Authorization: Bearer <KERYX_BRIDGE_TOKEN>` (a client's token of
[the MCP server](#the-speaker-as-an-mcp-server) is refused here, as the board's is there):

- `GET /keryx/status` — `{"connected": …, "id": …, "firmware": …, "volume": …, "muted": …, "muted_until": …,
  "conversation": …, "music": true|false, "now_playing": {…}, "session": …, "session_idle_s": …, "agent": …,
  "agent_up": …}` (`now_playing`: what plays, see [Music](#music); `session`: the session's id, and for how long
  nothing was said in it; `agent`: the agent's name, `null` without one, and whether it answered when it was last
  asked)
- `POST /keryx/volume` with `{"value": 0..100}` or `{"delta": n}` — answers with the volume the board reports back
- `POST /keryx/say` with `{"text": "…"}` and optionally `{"volume": 0..100}` or `{"volume_delta": ±n}` (from the
  board's volume) — says it on the board and answers
  `{"said_s": …}` once it has been played. Below the board's volume the bridge turns the speech down itself (the
  board's volume and its ring stay as they are); above it the board's volume goes up for the phrase and back after
- `POST /keryx/mute` with `{"value": true|false}` and optionally `{"for": seconds}` — mutes or unmutes the
  microphone; with `for` the bridge unmutes it when the time is up
- `POST /keryx/console` with `{"line": "…"}` — runs it on the board's console and answers `{"output": "…", "ok": …}`;
  the board runs only a safe set of commands (see `firmware/README.md`)
- `POST /keryx/end`, optionally with `{"now": true}` — ends the conversation once the answer in progress has been
  played, or at once; answers right away with `{"conversation": …, "ends": "after the answer"|"now"|null}`
- `GET /keryx/music-settings` — `{"duck": 4, "attack": 30, "release": 400, "gain": -6, "fade": 200,
  "muted": false}`, how music is mixed with the voice (see Music); `POST /keryx/music-settings` with any of the five
  settings changes them at once and for good, and answers the same way
- `POST /keryx/music-control` with `{"action": "pause"}` (or `resume`, `stop`, `next`, `previous`, `shuffle_on`,
  `shuffle_off`, `repeat_one`, `repeat_all`, `repeat_off`, `mute`, `unmute`), `{"action": "seek", "value": 90}`
  (seconds), or `{"action": "play", "id": "spotify:album:…"}` (or `queue`; the id as a search or the library gave
  it, `"uri"` is taken too) — an order to what plays, or the music's mute; answers with what came of it, 409 with
  `{"error": …}` when it could not be done
- `GET /keryx/music-queue` — what plays and every track queued after it (a provider that has a queue; see Music):
  `{"playing": true, "title": …, "queue": [{"n": 1, "title": …, "artist": …, "uri": …, "from": "queue"}], "count": 4}`
- `GET /keryx/music-search?q=get+lucky` — what the music providers that are on find, optionally with
  `kinds=track,album,artist,playlist` (tracks without it) and `limit=N` of each kind (3):
  `{"results": [{"provider": "spotify", "id": "spotify:track:…", "kind": "track", "title": …, "artist": …}]}`, and
  `"failed": {"<provider>": why}` for one that did not answer; 409 with `{"error": …}` when none did
- `GET /keryx/music-library?what=playlists` (or `saved`, or `items&id=<a playlist's id>`), optionally with `limit=N`
  and `offset=N` — the user's own music, answered the same way, with `"total": {"<provider>": how many in all}`
- `GET /keryx/music` — the board's: the music as the body, while some plays (see Music)
- `GET /keryx/wakes?count=N` — the latest wakes in the wake log, newest first
- `POST /keryx/wake-label` with `{"label": "false"|"true"|null}` and optionally `{"id": "…"}` — labels a wake (the
  latest without an id) and answers with it
- `POST /keryx/wake-clip` — the board's, with the clip as the body (see the wake log)
- `POST /keryx/mcp` — [the bridge's own MCP server](#the-speaker-as-an-mcp-server), with a client's token, not
  the board's; any other method there gets 405

An endpoint and the tool of the same thing call the same code, so they cannot drift apart. Agents use the MCP
server: it needs no shell on the bridge's machine, and its tools describe themselves.

## Protocol

The board ⇄ bridge protocol (v1) is described in [`keryx_bridge/server.py`](keryx_bridge/server.py) and in
[../firmware/README.md](../firmware/README.md#bridge-protocol-v1).
