# AGENTS.md

Guidance for AI coding agents working in this repository.
`CLAUDE.md` and `GEMINI.md` are symlinks to this file.

## What this is

Keryx is a voice interface to the [Hermes agent](https://github.com/NousResearch/hermes-agent). A XIAO ESP32S3 on a
Seeed reSpeaker Flex (XMOS XVF3800 mic-array DSP) runs the "Hey Keryx" wake word on the device, then streams the
microphone over Wi-Fi to a **voice bridge**; the bridge gives the conversation to xAI's realtime voice model, which
talks by itself and hands work to an agent, and streams the model's speech back to the board. The agent is an
extension of the bridge, and Hermes, reached through its API server, is the one there is; without an agent the
speaker still talks, searches, and works its own controls, MCP servers and music.

| Path | What |
|---|---|
| `firmware/` | ESP-IDF v5.5.5 projects; `firmware/keryx/` is the real firmware, the others are predecessors and hardware checks |
| `bridge/` | the voice bridge, an installable Python package (`keryx_bridge`, command `keryx-bridge`) run as a systemd user service |
| `wakeword/` | data generation, training (PyTorch) and C export of the wake word model |
| `voiceid/` | voice ID: recording the household, speaker embedding models, calibration, the live stand; makes the bundle the bridge's `keryx_bridge/voiceid.py` loads |
| `tools/` | Mac bench tools: `usb_board.py` (the board on USB as a board of the bridge), `fake_board.py` (a board that is not there, with a scripted user, to try a bridge), `listen.py`, the mic-array `dashboard`, `xvf` control client |
| `cad/` | printed parts (mic hat, encoder knob): Onshape FeatureScript features (`.fs`) and their STLs |
| `setup.sh`, `say.sh`, `set_volume.sh`, `mute.sh`, `unmute.sh`, `console.sh`, `end.sh`, `wake_label.sh`, `music.sh` | one-step install on the bridge host; speak, set the volume, mute the microphone, run console commands, end the conversation, label a false wake, set how music is mixed with the voice, and find, play and work the music (search, play, pause, next, mute…) through a running bridge |

## Documentation

This file is the summary; the details live in the docs. Start at **[docs/index.md](docs/index.md)**, the map of
everything below, and read the relevant one before changing a part:

| Document | When you need it |
|---|---|
| [docs/index.md](docs/index.md) | the index: what each document covers |
| [docs/flashing.md](docs/flashing.md) | putting a release on a board: the XVF3800's I2S firmware, `flash_release.py` / `setup.sh`, checking, pairing, troubleshooting |
| [docs/building.md](docs/building.md) | ESP-IDF, building, development flashing, the console, versions, releases |
| [firmware/README.md](firmware/README.md) | every firmware project and component, all console commands, the bridge protocol v1, measurements |
| [bridge/README.md](bridge/README.md) | installing and running the bridge, pairing (also from another computer), commands, settings, the agent and running without one, the conversation, signing in to xAI, HTTP control, music and Spotify |
| [wakeword/README.md](wakeword/README.md) | wake word data, training and export to the firmware |
| [voiceid/README.md](voiceid/README.md) | voice ID: recordings, models, calibration, measurements, deploying to the bridge |
| [tools/README.md](tools/README.md) | the Mac bench tools, `fake_board.py` |
| [cad/README.md](cad/README.md) | the printed parts, their parameters, editing them in Onshape (FeatureScript MCP server) |
| [docs/respeaker-flex-xvf3800.md](docs/respeaker-flex-xvf3800.md) | the board: pins, free GPIOs and I2C, XVF3800 parameters and output mux, I2S mode, switching its firmware |
| [docs/speech-providers.md](docs/speech-providers.md) | history: STT/TTS providers compared and the latency measurements behind choosing xAI, made for the chained pipeline that the realtime voice model replaced |

When you change behaviour that one of them describes, update it in the same commit.

## Commands

There are no unit tests; each part has its own check (below).

Firmware (every new shell first needs `. ~/esp/esp-idf/export.sh`):

```bash
cd firmware/keryx && idf.py build        # idf.py size / size-components for memory
firmware/flash.sh keryx                  # build and flash; puts a running board into its bootloader via the console
firmware/release.sh                      # build into firmware/release/ (Git LFS); see below
bridge/.venv/bin/python firmware/flash_release.py [--port DEV]   # flash the release, no ESP-IDF (needs esptool)
```

A release is: commit the firmware change → `firmware/release.sh` → commit `firmware/release/` → push →
`firmware/publish.sh` (the GitHub release that boards take with `ota update`; `tools/ota_push.py` flashes a local build
over Wi-Fi, see docs/building.md). `release.sh` builds from the committed tree; the version is the last commit that
touched `firmware/` outside `release/`, with `-dirty` when there are uncommitted changes there.

Settings live in each project's `sdkconfig.defaults`; `sdkconfig` is generated — delete it after changing the
defaults.

The board's console is a serial port: `/dev/cu.usbmodemkeryx_*` on macOS, `/dev/ttyACM*` on Linux. For the first ~4 s
after boot it is the USB serial/JTAG console (USB 303A:1001), then TinyUSB takes the port (303A:8000, next to the sound
card). Commands include `status`, `top`, `log`, `log recent|saved` (the journal, kept in NVS by the watchdog when the
bridge is gone), `wake`, `volume [0-100|up|down]`, `sound wake|thinking|stop|end`, `loop on|mic|off`,
`xvf get|set|write`, `i2c scan|read|write`, `ring …`, `ota …`, `stt channel`, pairing with `set ssid|password|bridge|token`, `config`,
`erase`, `wifi scan`, `net check <host> <port>`, and `bootloader` / `reboot`; every answer ends with an `ok` or `error`
line. The full list is in `firmware/README.md#keryx`. Only one process can
hold the port, so stop `usb_board.py` / `listen.py` / monitors before flashing.

Bridge:

```bash
bridge/install.sh                        # venv in bridge/.venv, ~/.config/keryx/bridge.env and keryx.toml, systemd
                                         # user service (Python 3.11 or newer)
bridge/.venv/bin/keryx-bridge check      # settings, prompts, the agent (which one is on, whether it answers: none,
                                         # or one that is away, fails nothing), and xAI: a real client secret for a
                                         # conversation (says by which credential) and text-to-speech; the settings
                                         # file, its MCP servers and the clients of the bridge's own: the smoke test
bridge/.venv/bin/keryx-bridge xai login  # sign the bridge in to the xAI subscription; without it XAI_API_KEY pays
bridge/.venv/bin/keryx-bridge phrases    # record and list what the speaker says when a conversation cannot start
bridge/.venv/bin/keryx-bridge pair       # board on USB: writes Wi-Fi, this host's ws:// URL and the token into it
journalctl --user -u keryx-bridge -f     # logs: wall clock + ms since the wake word for every step of a conversation
```

In a development checkout the bridge reads the repository's `.env` (keys `XAI_API_KEY`, `HERMES_API_KEY`,
`HERMES_URL`, `KERYX_BRIDGE_TOKEN`, …; see `bridge/bridge.env.example`) and the settings file `keryx.toml` beside it
(untracked; `KERYX_SETTINGS` names another, see `bridge/keryx.toml.example`). To try a change without the speaker, run a
second bridge on a spare port with a state folder of its own and give it `tools/fake_board.py`, a board and a
scripted user (tools/README.md); `tools/usb_board.py` is the real board on USB as a board of such a bridge.

Wake word (`wakeword/.venv` for data tools, `wakeword/.venv-train` for PyTorch): the end-to-end check is
`.venv-train/bin/python export_model.py models/hey_keryx_v4.pt --threshold 0.95 --check`, which compiles the
firmware's C frontend and model for the host and compares them with the training side.

## Architecture across files

**Audio hardware.** The XVF3800 must run Seeed's I2S firmware; it clocks the bus and the ESP32 is the I2S slave
(48 kHz, 32-bit stereo). Capture L is the processed beam, R the ASR beam; the wake word and STT use R, at
`AEC_ASROUTGAIN` 4.0 (+12 dB) set over I2C at boot — the model was trained at that gain. Playback goes to I2S
DATA0, which the XVF3800 also reads as its echo-cancellation reference, so whatever the board plays is cancelled
from the ASR beam. UART0's pins carry I2S, so all logging is over USB. Two things that break echo cancellation:
- the XVF3800's `AUDIO_MGR_SYS_DELAY` must stay at −30, the I2S build's factory value;
- AEC cancels only the linear echo, not clicks or gaps in playback. That is why the playback task writes I2S
  without pauses, and why the USB speaker is asynchronous with feedback from how full our own buffer is (a patch
  in the vendored `usb_device_uac`, listed in its `KERYX.md`) — do not go back to FIFO-count feedback.

**Firmware `keryx`.** One capture task reads I2S and feeds the wake word (48 → 16 kHz esp-dsp FIR, micro_speech
features, streaming model), the USB sound card and the bridge link (speech-to-text hears L, the processed beam with the
XVF3800's residual echo suppression, R, or both crossfaded by whether the board is playing: `stt channel`; the wake word
always R). A separate playback task mixes the USB speaker, the bridge's audio (24 or 16 kHz, brought to 48 kHz by its
own FIR upsampler) and the board's sounds; the volume (0–100, kept in NVS) is the codec's analog volume, after the
DAC (whose hiss goes down with it). The XVF3800 takes its AEC reference from I2S channel L only and sends both channels
to the DACs, so R carries the mix at full scale to the outputs the volume is on, and L the same mix scaled by the
codec's gain, as the reference only (its routes to the outputs off): the echo path then does not change with the
volume. Do not put the volume after the reference again: the AEC follows a louder echo but never a quieter one, so
turning the volume down left Keryx's voice in the ASR beam until the XVF3800 restarted; `AEC_FAR_EXTGAIN` stays 0.
Core 1 runs capture (wake word) and playback, and under them the panel (`components/keryx_panel`: the knob and the LED
ring, on an I2C bus of their own on D0/D3 — not the XVF3800's, which the encoder hangs; on core 0 an answer's audio
burst froze the ring); core 0 runs USB (priority 20, above lwIP's 18 — otherwise Wi-Fi traffic starves the USB
audio), Wi-Fi, lwIP (pinned to core 0), the WebSocket client and the console.

The features must stay bit-exact with training: `components/micro_frontend` (vendored from pymicro-features) and
the FFT must not be swapped, and `components/keryx_wakeword/kww_weights.h` / `include/kww_config.h` are generated
by `wakeword/export_model.py`, not edited by hand. Vendored components list their local changes in `KERYX.md`.

Internal RAM is the scarce resource (about 58 KB free, 31 KB of it in one piece; the model's weights and state take
~140 KB, Wi-Fi needs its static RX buffers there): anything large goes to PSRAM (the USB sound card's stream buffers
too: with them in internal RAM the largest free piece was the 8 KB the OTA task's stack needs, and one more
allocation stopped updates over Wi-Fi), and so do the stacks of tasks that never write flash. After a change look at
`internal_largest` in `status`, and try `ota check`: it must not answer `no internal memory for the update task`.
`status` and `top` show memory and per-core load.

Pairing (Wi-Fi, bridge URL, token, volume) lives in NVS at 0x9000: it survives `flash.sh` and `flash_release.py`,
but `esptool erase_flash` wipes it. That is why a release is separate images at their offsets, never one merged
image, and why `partitions.csv` must keep NVS at 0x9000 (then two 3 MB OTA slots and a storage partition).

**Board ⇄ bridge protocol v1** is defined in two places that must change together: `firmware/README.md` ("Bridge
protocol v1", the `keryx_link` component) and the docstring of `bridge/keryx_bridge/server.py`. JSON text frames for
control (`hello`/`ready`, `wake`, `listen_stop`, `play_start`/`play_end`/`play_stop`, `played`, `sound`, `volume`,
`mute`, `stop`, `console`, `music_start`/`music_set`/`music_stop`, `music`); binary frames for 16 kHz PCM up and 24
or 16 kHz PCM down (the `rate` of `play_start`). Music does not go through the WebSocket: on `music_start` the board
opens a second TCP connection, `GET /keryx/music`, and plays its body (48 kHz mono PCM), mixed with the answers.
Beside it, at every detection the board POSTs the last 3 s the wake word heard (R) to `/keryx/wake-clip`, which the
bridge keeps in its wake log (`keryx_bridge/wakelog.py`, `~/.local/share/keryx/wakes`) for training the wake word, and
has xAI transcribe with the wake phrase as key terms (`keryx_bridge/wakecheck.py`, `KERYX_WAKE_CHECK`): without
Keryx or its "hey" in the transcript the conversation that wake started ends as a false wake (room noise). The
board keeps Wi-Fi power save off from `wake` or `play_start` until 5 s after the stream and playback end; when idle it
sleeps (DTIM 3), so the first message to an idle board can take up to ~300 ms.

**Bridge.** `keryx_bridge/live.py` holds the conversation, a `LiveConversation` for every wake word, and
`keryx_bridge/voice.py` what lasts longer than one: the `Assistant` (the session, the session's phrases, the
notes, voice ID, the request to the agent), the settings and the log. A conversation works through three adapters — a
microphone, a speaker and a board — which `server.py` supplies for the board on its WebSocket; the bridge knows one
kind of board (`tools/usb_board.py`, the board on USB, and `tools/fake_board.py` speak the same protocol to it).

The agent is an extension behind an interface (`keryx_bridge/agents/`: `Agent` in `__init__.py`, whose docstring
is the contract, and `hermes.py`, the one implementation). The core (`voice.py`, `live.py`, `capabilities.py`,
`server.py`, `cli.py`) says "the agent" and "session" and knows nothing of Hermes; everything that is Hermes' own
is in `agents/hermes.py`: `HERMES_URL` and `HERMES_API_KEY`, `GET /models` and `GET /capabilities`, a request as a
run of its runs API (`POST /runs` with its header, the run's events, its steer and its stop), its system prompt
(`prompts/live-agent.md`) and how the speaker's state goes into it, and its options (`--hermes`,
`--hermes-timeout`, `--session-key`, `--live-agent-prompt`). What the core needs of an agent:
- whether it can be reached, without holding anything up: `Agent.watch()` runs beside the bridge, which serves the
  board at once whether the agent answers or not, and goes on asking while it does not (every 2 s; every 30 s when
  the answer shows a wrong key or address, or a Hermes without the runs API, `wrong`). A request made meanwhile is
  tried all the same and fails as any failed request does, with a spoken «Не получилось: агент не ответил». Nothing
  exits over the agent any more;
- one request, `ask(text, session, notes, status, exchange, conversation, moved)`: an async generator of text, and
  closing it drops the request. `Assistant.ask_agent()` hands over the notes gathered since the last request and
  the speaker's state (`Assistant.status()`: "key: value" lines, the ones that change least first, the time last);
  the agent decides where they go. An agent that moves the session on says so at once (`moved`; Hermes keeps a
  session under the id it was given, and never does);
- a change to the request under way, `steer(text, conversation)`: True when the agent took it, and the answer that
  is coming is then the answer to the request as changed; False when it did not (no request under way, an agent
  that has no such thing, a refusal), and the core then drops the request and asks anew. It never raises;
- `new_session()`, `services()` (lines for the voice model's prompt, from what is kept: never asked for when a
  conversation starts) and `collect()` (the asking), `name` and `label`.
The session (its id, when it was last active, the kept phrases) and the notes are the core's and exist without an
agent. Which agent is on comes from the settings file, `[agent] kind = "hermes"` or `"none"`, read when the bridge
starts; without the table it is the agent `bridge.env` has settings of (`Agent.configured()`: for Hermes,
`HERMES_URL` or `HERMES_API_KEY`), else none, so an installation from before the table keeps its agent without an
edit. Without an agent (`Assistant.agent is None`) the registry does not offer `ask_agent`, `steer_agent` and
`cancel_agent` (`available=has_agent`), `new_session` has a description that does not speak of one, no notes are
kept, and the voice model's prompt is fitted (`live.fitted()`): `prompts/live.md` has marker lines, `<!-- with an
agent -->`, `<!-- without an agent -->` and `<!-- either way -->`, which say whom the lines after them are for and
never reach the model. With an agent the prompt must come out exactly as it is written between them: compare
`session_update()` before and after touching it.

What the speaker can do is described once, in the registry of capabilities (`keryx_bridge/capabilities.py`): a
`Capability` is a name, a description, its arguments, a handler `(bridge, caller, arguments)`, who sees it and
whether it is there right now (a music tool only where a music provider that is on can do it, or where music plays
from the bridge's machine; the wake log's only while one is kept; the agent's only with an agent). The
registry has two faces and no third: inward, `Registry.functions()` is the voice model's `tools` and
`LiveConversation.tool()` carries out its calls; outward, `keryx_bridge/mcpserver.py` offers `Registry.tools()` as
the bridge's own MCP server and `Registry.call()` carries out a client's. The HTTP endpoints, the `keryx-bridge`
commands and the shell scripts at the root stay, for people, over the same code: an `http_…` handler and the
capability of the same thing both call one method (`Link.set_volume`, `Bridge.mute`, `Bridge.answer_say`,
`Assistant.end_conversation`, `Music.control`, …; those named `answer_…` give the HTTP status and the answer). To
add an ability, add a capability; never describe one a second time elsewhere. Three things about them are easy to
break:
- the voice model's wording. Its functions' names, descriptions and argument texts were tuned by ear on the speaker
  and must come out of the registry exactly as they are, in the same order: a reworded description changes how the
  model behaves. Where a text does not fit a client outside ("once your goodbye has been said"), the capability
  has a second description (`outside_description`, `outside_arguments`): do not blur the model's. Compare the
  `tools` of `session_update()` before and after any change there;
- who gets a turn after a tool call, which each capability says as its `pattern` and `tool()` alone applies:
  `AT_ONCE` (answered at once; a turn only if the model called without a word, was refused, or got a `now`, and
  never after `end_conversation`), `BOARD` (answered when the board has; a turn if the model had not spoken, or on
  an error), `SLOW` (waits for a player; counted in `calling`, and one turn after all such calls, as after the
  tools of the MCP servers, which stay beside the registry in `service()`);
- who is calling. A handler gets a `Caller`: the conversation whose voice model calls, or the name of a client
  outside. `end_conversation` and `mute_microphone` are the model's own goodbye in a conversation and an order from
  outside otherwise; from outside the mute waits for the answer in progress to be said (`mute_after`), because the
  board ends the conversation when it mutes, and the agent calls it in the middle of the answer it is giving.

The bridge's own MCP server is at `POST <path>/mcp` (`/keryx/mcp`) on the bridge's port: Streamable HTTP with plain
JSON answers, no stream and no session, written by hand as the client in `mcp.py` is. It is not behind the board's
token, and the board's token does not open it: each client has a token of its own, named in the settings file, and
every call is logged with the client's name. Offered outside are `set_volume`, `mute_microphone`,
`unmute_microphone`, `say`, `end_conversation`, `speaker_status`, `console`, `list_wakes` / `label_wake` and the
music's, the same as the voice model's (`search_music`, `music_library`, `play_music`, `music_control`,
`now_playing`, `get_queue`, `mute_music`, and `music_settings`); not the agent's
own tools (`ask_agent`, `steer_agent`, `cancel_agent`) nor `new_session`, which only the voice model has. This is
how Hermes works the speaker, so the two may run on different machines: the bridge calls Hermes' API, Hermes calls
this server, and neither uses the other's files, commands or Python.

The settings file (`keryx_bridge/settings.py`: `keryx.toml` beside the config file, so
`~/.config/keryx/keryx.toml`, or `KERYX_SETTINGS`) says what is joined to the bridge: `[mcp.<name>]`, the MCP
servers for the voice model (what `mcp.json` held, which is no longer read); `[clients.<name>]` with `token_env`,
the clients of the bridge's own MCP server; `[music]` with `providers`, the music providers that are on, in order
of preference (without the key, every one that can work on the machine); `[agent]`, which agent is on (above; read
when the bridge starts). It
holds no secrets, only the names of the settings in `bridge.env` that do. It is read again whenever it changes; a
file that cannot be read leaves what was read before in place and is reported in the log and by `keryx-bridge
check`.

Behaviours that span several functions and are easy to break:
- the conversation is held by xAI's realtime voice model (`wss://api.x.ai/v1/realtime`) over one WebSocket, full
  duplex, open from the wake word until `--follow-up` seconds of silence (`KERYX_FOLLOW_UP`, 7), so follow-ups need
  no wake word and talking over Keryx interrupts it; it ends sooner on a stop phrase
  (`keryx_bridge/stop_phrases.txt`, a whole utterance, checked on the bridge against xAI's transcript of it, without
  the model or the agent: Keryx stops at once), when the model ends it after a goodbye (`end_conversation`), on the end
  command (`end.sh`, `POST /keryx/end`), the stop button, a false wake, or when the board stops streaming. There is
  no other mode: the chained pipeline (speech-to-text → Hermes → text-to-speech, with its echo filter) was removed.
  Mind the names when adding to `LiveConversation`: `playing()`
  tells whether Keryx's own speech is coming out of the speaker, and a new method of that name once silently took
  its place;
- the session is opened with a short-lived client secret that the bridge mints itself for every conversation
  (`keryx_bridge/xai.py`): on the xAI subscription the bridge is signed in to (`keryx-bridge xai login`, OAuth's
  device-code flow, the tokens in `~/.local/state/keryx/xai.json`), else on `XAI_API_KEY`, billed by the minute;
  `KERYX_XAI_AUTH` leaves one of the two. Nothing of Hermes' installation is used. The key stays required: text to
  speech outside a conversation (`say.sh`, announcements, the recorded phrases) and the wake check run on it. A
  secret that has not come within 15 s counts as xAI being unreachable, and the request for it is left to finish, so
  that a renewal of the sign-in under way is stored (xAI gives its new refresh token once);
- when the session cannot start (no credentials, the limit, refused, unreachable, settings xAI did not take) there
  is no voice to say so: the speaker says a phrase recorded in advance for that kind of failure
  (`keryx_bridge/phrases.py`: the texts in `failure_phrases.txt` or `KERYX_FAILURE_PHRASES_PATH`, each synthesized
  once with xAI text-to-speech into `~/.local/state/keryx/phrases`, in the background when the bridge starts, never
  while a wake waits; `keryx-bridge phrases`), or plays the board's "end" sound while that phrase is not recorded,
  and the conversation is over. The reason goes to the log in full, but never as an exception's repr: that of a
  refused WebSocket handshake has the request's headers, with the client secret or the API key;
- the bridge keeps no chat history for Hermes: each request carries only the new request with the session's id
  (the run's `session_id`), and Hermes loads the history from that session, which it keeps under that id when it
  compresses it. The session outlives conversations — a wake
  word within `--session-timeout` (`KERYX_SESSION_TIMEOUT`, 30m) of the last phrase said or heard continues it; the
  wake word alone does not count — and survives restarts
  (`~/.local/state/keryx/session.json`). Interruptions and `say.sh` reach Hermes as bracketed notes before the next
  request (`Assistant.notes`), since Hermes stores whole answers. What Hermes is sent, in which session, and how its
  answer is said were tuned on a real speaker: a change to `agents/hermes.py` or to the code around a request is
  checked by recording the requests of the same scripted conversation before and after (a stand-in for Hermes' API
  on localhost) and comparing them byte for byte;
- a request to Hermes is a run (`POST /runs`, then `GET /runs/{id}/events`), and a run goes on at Hermes whether
  anyone reads its events or not. So a request that is dropped (`cancel_agent`, the user cutting in on the agent's
  answer, a stop phrase, a new session, the end of the conversation, an error on the way) is stopped in so many
  words, `POST /runs/{id}/stop`, by a task nobody waits for (`Hermes.stop`); a bridge that is killed in the middle
  of a request stops nothing, and the run finishes by itself. `steer_agent` does not drop the request: the change
  goes to the run under way (`LiveConversation.steer` and `hand_over`, `Assistant.steer_agent`, `Agent.steer`,
  `POST /runs/{id}/steer`) as the voice ID tag and the change alone, without the spoken conversation or the notes,
  and Hermes takes it in at its next tool call and goes on with the work it has done. When it is already writing
  its answer it finishes that one and answers the change after it, and the speaker says both. When the change is
  not taken (no `run_steer` in Hermes' `/capabilities`, a refusal, a run that has not started yet) the request is
  dropped and a new one carries the change; one that is over by then gets the change as a new task, and one the
  user has dropped meanwhile gets nothing. Changes are handed over one at a time, in the order they were said, and
  a request that a change replaced is still the same task to the change after it (`carried`): only what the user
  does ends a change. A run that stops to have a person approve something cannot be answered from a speaker: it is
  stopped and the request fails, with what was asked for in the log;
- the model talks by itself and hands work to the agent with `ask_agent` / `steer_agent` / `cancel_agent` (Hermes
  gets `prompts/live-agent.md` as its system prompt), looks up simple current facts with xAI's own `web_search` (run
  by xAI, no event tells of it), calls the tools of the MCP servers of the settings file itself
  (`keryx_bridge/mcp.py`: the bridge is the client and knows nothing about any one server), and works the speaker
  itself, at once: volume, mute, a false wake, the end of the
  conversation, and the music: what is playing and what comes next (`now_playing`), the whole queue (`get_queue`),
  pause, resume, stop, next, previous, shuffle, repeat and seek (`music_control`), finding music (`search_music`, and
  the user's own in `music_library`), playing what it found by its id (`play_music`), and muting the music while it
  goes on (`mute_music`, not the microphone's mute). Its prompt
  (`prompts/live.md`) ends with parameters the bridge fills in: the time, the volume, the music playing, whom
  voice ID knows, and the services connected to Hermes (its MCP servers, each with a line on what it is for and
  the names of a few of its tools). They are learned over Hermes' API alone, by asking Hermes itself to list them as
  JSON, one request in a session of its own (`agents/hermes.py`: `LIST`, `collect()`), and kept in
  `~/.local/state/keryx/services.json`. Nothing is collected when a conversation starts: a conversation reads the
  file (again when it has changed), Hermes is asked in the background when the file is not there and otherwise only
  by `keryx-bridge services --refresh`; a description that stands in the file is never replaced, so a hand-written
  one survives a refresh while Hermes still lists the service; an answer that cannot be parsed changes nothing; the
  bridge's own MCP server (`keryx` in Hermes) is left out of the lines. Its voice is
  `KERYX_LIVE_VOICE`, else `XAI_VOICE`;
- Hermes' answer is spoken word for word, sentence by sentence, as `force_message`s. A sentence end inside a
  wrapping speech tag (`<whisper>…</whisper>`) is not a cut: the prompt lets Hermes use xAI's speech tags,
  `speakable()` must pass them through, and the notes and the kept phrases see the text without them (`untagged()`).
  xAI sends speech many times faster than it is spoken, so
  the bridge paces it to the board and, when the user cuts in, tells the model how much was heard
  (`conversation.item.truncate`). Nothing in the bridge filters Keryx's own voice out of the microphone: xAI's voice
  detection hears it as it is, so the XVF3800's echo cancellation is all that keeps Keryx from interrupting itself
  (the log only counts the interruptions that look like its echo). These were tuned by ear, with the thinking sound
  and who gets a turn after a tool call: change them only with the speaker to listen to;
- xAI keeps nothing between conversations: the bridge keeps the
  session's phrases (`Assistant.remember`, `~/.local/state/keryx/history.json`) and puts the earlier conversations into
  the model's prompt; the history is cleared when the session changes, so the model and the agent forget together
  (`new_session` does it when the user asks, and deletes the conversation's items at xAI too);
- Hermes' system prompt (`keryx_bridge/prompts/live-agent.md` unless `KERYX_LIVE_AGENT_PROMPT_PATH`, read for every
  request) ends with a "Device status" section that `agents/hermes.py` fills per request with the lines the core
  hands over (`Assistant.status()`, `Link.status()`). It tells the state only: the board's volume and
  microphone, where the bridge's code/config/service are on the machine the bridge runs on (`BRIDGE_LINES`, worded
  to be true when Hermes is elsewhere), what music plays, whom voice ID knows, and the date and time (last, so that
  the rest stays the same between requests). What Hermes does to the speaker it does with the tools of the
  bridge's own MCP server, which its profile has under the name `keryx` and the prompt calls so; the prompt keeps
  when to use which (a goodbye before muting, ending the conversation when the user says it is over, labelling a
  false wake, and the steps to play music: `search_music`, then `play_music` with the id found). No line tells
  Hermes of a shell script any more;
- voice ID (`keryx_bridge/voiceid.py`, made in `voiceid/`): each request goes to Hermes with `[voice: Name 0.97]`
  in front, from the audio of the utterance that led to it (by xAI's times for it in the microphone's stream); a
  conversation's belief carries over short pauses. The
  realtime model is told too, with the same tag as a line of the conversation: first from the wake
  phrase at the end of the wake clip, then whenever an utterance changes it. The
  speakers' names and profiles are biometric and personal: they live in untracked files only (`voiceid/speakers.json`,
  the bundle in `~/.local/share/keryx/voiceid`, its log of every utterance in `…/voiceid/log`), never in tracked
  code, docs or the prompt;
- music (`keryx_bridge/music.py`): the bridge runs `pw-record` as a PipeWire sink, `keryx`, and what plays into it
  goes to the board over the music channel, open only from the first sound until 10 s of silence. The board
  (`components/keryx_link/keryx_music.c`, a task above the link and clip tasks: a wake's burst of packets fills
  core 0 for half a second) keeps 1.2 s queued, resamples to its own clock by the queue's level, and
  turns the music down while a conversation is on, and fades it in at its start and out with the last of its
  queue. How far and how fast, the music's level and the fade are five settings of the bridge (`KERYX_MUSIC_DUCK`
  in times, `_ATTACK`, `_RELEASE`, `_GAIN`, `_FADE`) that `music.sh` /
  `POST /keryx/music-settings` change while music plays (`music_set`), kept in `~/.local/state/keryx/music.json`.
  Nothing in the bridge's audio pipeline knows of the music: in a conversation the XVF3800's echo cancellation is
  all that keeps it out of the microphone. That is the channel, and it knows nothing of who plays: what there is
  to play, what plays and the orders to it go through music providers (`keryx_bridge/providers/`: a `Provider` with
  a `name`, which is the prefix of its ids, and `can`, what it is able to do), and `music.py` is the one place that
  knows them. Two today: `spotify` (its Connect receiver on the machine, Soloist, a closed binary playing into the
  sink, for everything that plays, over its local control `soloist ctl now|queue|play [uri]|pause|next|prev|seek|
  shuffle|repeat|add-to-queue`, which says nothing, so the bridge asks it before and after; and the bridge's own
  read-only client of Spotify's Web API, `keryx_bridge/spotify_web.py`, for search, the user's playlists, a
  playlist's items, the saved tracks, and what the user played last and plays most (`recent`, `top_tracks` and
  `top_artists` of `music_library`; a provider's `recent()` and `top()`, which one that keeps no such list leaves
  out): nothing is ever ordered through the Web API) and `mpris` (any MPRIS player
  through `busctl`: what it plays, pause, resume, stop, next, previous). Which are on is `[music] providers` of the
  settings file, in order of preference, followed without a restart (`Music.follow`); without the key, every one
  that can work on the machine. What plays the bridge tells (`Music.now_playing`: the stream linked to the sink from
  `pw-dump`, and what the provider whose stream it is says of it, also of a track paused there and of its queue: the
  next three tracks and their number go into `now_playing`, the whole of it is `Music.queue`; looked up every 5 s
  while music plays): to the voice model in its prompt and through its tool, to Hermes in "Device status", in
  `GET /keryx/status`. Orders (`Music.control`) go to whichever plays now, and playing by id to the provider whose
  name the id starts with; one provider plays at a time. "stop" is the user being done with the music
  (`Music.stop`): a provider that can only pause pauses (Spotify has no stop), the track it then holds paused is no
  longer told of to anyone (`Music.done`, until music plays again or another order is given; "resume" still
  brings it back), and the music's mute is lifted. Without it a model asked to turn the music off had only the
  pause and the mute, and left the mute on. Finding (`Music.search`, `Music.library`) asks every
  provider that can at once, each within its own timeout, and labels the results with their provider. The music's
  mute is the board's, for any source: `music_set` with a gain nothing is heard at, back to the `gain` setting on
  unmute; not kept across a restart of the bridge.
  All of it is one set of music tools in the registry, the same for the voice model and for the clients of the
  bridge's MCP server, with no provider's name in a tool, an argument or a schema: `search_music`, `music_library`,
  `play_music`, `music_control`, `now_playing`, `get_queue`, `mute_music`. Each is offered where it can come to
  something: search, the library and the queue by what the providers that are on can do (`Music.can`), `play_music`
  also where music is only found (a machine without a receiver: the answer says that nothing there plays it), and
  what needs the channel (`now_playing`, `music_control`, `mute_music`, `music_settings`) where `pw-record` is: a
  bridge on a Mac offers search and plays nothing. The words of these descriptions and of the "Music" part of
  `prompts/live.md` decide whether the speaker finds and plays what it was asked for. They were tuned on a real
  speaker, as bare steps (explanations made an agent decline more often): search first, the kinds that were meant
  and a limit of 3, play in the same turn without asking which result was meant, never an id made up, of several
  saved tracks the first now and the others queued. Do not reword them without counting the calls over several
  conversations (`tools/fake_board.py --say`). For people the same is `keryx-bridge music …` / `music.sh` over
  `GET /keryx/music-search`, `GET /keryx/music-library`, `POST /keryx/music-control`, `GET /keryx/music-queue`.
  Hermes plays through the speaker, with those tools of the bridge's MCP server (`prompts/live-agent.md` gives the
  steps), and has no music service of its own; for a chat with it, where no bridge is in between, the same steps
  are a short section of the profile's `SOUL.md`, Hermes' bundled `spotify` skill is disabled and its tool search is
  off, without which the agent often declined to play (bridge/README.md "Music", "Hermes"). What is set up by hand
  beside the bridge is the receiver, as a confined systemd user unit (`bridge/spotify/`, bridge/README.md
  "Spotify"), and the sign-in to Spotify for the user's library (`keryx-bridge spotify login`, kept in
  `~/.local/state/keryx/spotify.json`, 180 days); the developer app's keys are `SPOTIFY_CLIENT_ID` and
  `SPOTIFY_CLIENT_SECRET` in `bridge.env`. Hermes has no music
  service of its own to be told of: a `spotify` line left in `services.json` from before may send music requests
  to the agent, and `keryx-bridge services --refresh` takes it away;
- announcements (`keryx_bridge/announce.py`, `KERYX_NTFY_URL`): the bridge subscribes to an ntfy topic and says its
  messages, so agents on other machines can speak; they reach Hermes as notes marked as another agent's words;
- HTTP control on the bridge port with the board token, for people and their scripts: `GET /keryx/status`,
  `POST /keryx/volume`, `POST /keryx/say`, `POST /keryx/mute` (a timed mute is the bridge's timer, lost if the
  bridge restarts), `POST /keryx/console` (a safe set of console commands, checked on the board),
  `POST /keryx/end`, `GET /keryx/wakes` and `POST /keryx/wake-label` (the wake log), `GET`/`POST
  /keryx/music-settings`, `POST /keryx/music-control`, `GET /keryx/music-queue`, `GET /keryx/music-search`,
  `GET /keryx/music-library`. Beside them, with a client's token instead, `POST
  /keryx/mcp`: the bridge's own MCP server (above), which is what agents use; Hermes labels a false wake with its
  `label_wake` tool when told, as the prompt asks.

Hermes is reached only through its API server: `GET /v1/models` and `/v1/capabilities` to see that it is there and
what it can do (one without the runs API is reported as a wrong setting); its runs API for a request, `POST /v1/runs`
(`input`, `session_id`, `instructions` and no `model`, which Hermes would take for an order to answer with another
one; the header `X-Hermes-Session-Key`), the run's events as a stream (`message.delta`, `tool.started` /
`tool.completed`, `run.completed` …), its `/steer` and `/stop`; and `/v1/chat/completions`, streamed, for the
bridge's own question about Hermes' services. No command of Hermes' is run, no file of its is read and no path on
its disk is known, so the bridge and Hermes may be on different machines. Latency is dominated by Hermes' agent
loop, not by the audio path — the timing lines in the logs show each step.

## Conventions

- Code, comments and documentation are in English; lines up to 120 characters.
- Commit subjects start with a gitmoji (`✨`, `🐛`, `⚡️`, `📦`, `📝`, `🔊`, …), as in the history.
- Binaries, images, audio and model files go through Git LFS (`.gitattributes`); a clone without git-lfs gets
  pointer files, which `flash_release.py` and `setup.sh` detect.
- Secrets stay in `.env` / `~/.config/keryx/bridge.env` (both untracked); recordings and datasets
  (`wakeword/data/`, `recordings/`) are untracked; real board ids, Wi-Fi names and home addresses are kept out of
  git (examples use made-up ones). `HANDOFF.md`, if present, is untracked working notes between sessions.
