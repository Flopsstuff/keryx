# Tools

Bench tools for poking at the hardware. They share one Python environment:

```bash
cd tools
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
brew install libusb   # pyusb needs it on macOS
```

Run every tool from this directory, so that the shared `xvf` package is importable.

## `xvf` — XVF3800 control client

Reads and writes the chip's parameters over USB control transfers (the protocol `xvf_host` speaks). Used by the
other tools; see [the board notes](../docs/respeaker-flex-xvf3800.md) for what the parameters mean.

```python
from xvf import XVF
xvf = XVF()
xvf.read("AEC_AZIMUTH_VALUES")
xvf.channel_routing()
```

## `dashboard` — live view of the mic array

```bash
.venv/bin/python -m dashboard            # opens http://127.0.0.1:8765/
.venv/bin/python -m dashboard --help
```

Shows, at ~30 frames per second:

- **Beamforming** — the array with the chip's four beams (focused 1 and 2, free-running,
  auto-select) drawn as rays whose length follows their speech energy, the speech-gated processed DoA as a red
  pointer, and a host-side SRP-PHAT scan over the raw mics as the heat ring and grey lobe. Angles are the chip's
  own (counter-clockwise from +X of `AEC_MIC_ARRAY_GEO`), drawn with 0° at the bottom and growing clockwise; the
  mic positions go through the same mapping.
- **Direction over time** and **speech energy per beam** for the last 20 s.
- **Levels** — RMS and peak-hold meters for all six USB channels, labelled from the chip's output mux.
- **Waveforms** — the last 3 s of every channel with per-channel auto-gain (raw mics sit around −70 dBFS).
- **Spectrograms** — raw mic 0, processed output and ASR output side by side, to see what the DSP removes.

The selector in the header re-routes channels 2–5 between raw, amplified and amplified-plus-delay microphone
signals. The change is not saved to flash and is gone after the board reboots.

macOS asks for microphone access for the terminal on first run.

## `usb_board` — the board on USB as a board of the bridge

For bringing up a speaker with one cable, before its Wi-Fi and the bridge's host are set up: the board's USB sound
card and serial console stand in for its Wi-Fi link, and the tool speaks
[protocol v1](../firmware/README.md#bridge-protocol-v1) to a bridge as the firmware does. The bridge holds the
conversation and cannot tell the two boards apart.

```bash
# in one terminal, from bridge/: a bridge for the stand, here or on any machine
.venv/bin/python -m keryx_bridge.cli run --port 8799
# in another, from tools/
.venv/bin/python usb_board.py ws://127.0.0.1:8799/keryx              # answers through the board
.venv/bin/python usb_board.py ws://127.0.0.1:8799/keryx --speaker mac --enter --console
```

The token is the bridge's `KERYX_BRIDGE_TOKEN`, found where the bridge finds its settings (`$KERYX_CONFIG`,
`~/.config/keryx/bridge.env`, the checkout's `.env`); without an address the tool goes to this computer at
`KERYX_BRIDGE_PORT`. A bridge knows one board, the one that connected last, so give the stand a bridge of its own: on
the one a speaker on Wi-Fi talks to, the two would take it from each other, and the tool stops when that happens.

What it does with the board:

- **The wake word**: a `wake score=…` line on the console sends `wake` and starts the stream, 500 ms from before the
  line: the ASR beam (the card's right channel) brought from 48 to 16 kHz, 20 ms a frame, until `listen_stop` (or for
  2 minutes). A wake during a stream only tells the bridge. A detection also posts its clip, the last 3 s of the ASR
  beam, to `/wake-clip`, for the bridge's wake log, wake check and voice ID; the console's `wake` and the knob do not.
- **An answer** (`play_start` at 24 or 16 kHz, `play_end`, `play_stop`) is brought to 48 kHz and played through the
  board, so that the XVF3800 cancels it as echo: it starts once 150 ms are queued, a `play_stop` fades out over 10 ms,
  and `played` goes back when the last of it has left the output buffer.
- **Volume, mute, the board's sounds and console lines** go through the serial console (`volume 40`, `mute on`,
  `sound thinking`, …), and what the console answers is what the bridge is told. The bridge may run the lines the
  firmware allows over Wi-Fi, less `ota`: an update restarts the board under the tool.
- **The knob**: holding it (mute) shows on the console and reaches the bridge at once; a press ends the conversation
  the tool has running (`stop`) and otherwise wakes. Turning it prints nothing, so the bridge learns of a volume set
  by hand only at the next wake, when the tool asks the console.

| Option | What |
|---|---|
| `--speaker mac` | answers on the Mac's default output, not through the board: nothing is cancelled as echo then |
| `--stt-channel l` | send the processed beam (the card's left channel), which the board on Wi-Fi sends unless told otherwise (`stt channel`), in place of the ASR beam; here without the firmware's level matching |
| `--enter` | Enter counts as a wake word too: the console's `wake`, with the board's chime |
| `--console` | also print every line of the board's console |
| `--latency 0.06` | seconds of output buffering; less makes holes whenever Python is busy |
| `--id NAME` | the id in the hello (default: the board's own with `-usb` after it) |

What a board on USB does not do: play music (its hello has no `"music"`, so the bridge opens no music channel), and
show a conversation on its LED ring: the firmware knows only of a bridge on Wi-Fi, and without one the ring shows
that it has none. A board that is also paired answers a wake at its own bridge over Wi-Fi too; the tool says so at
its start.

The board's microphone and speaker share one duplex stream: CoreAudio refuses a second stream on the same USB
device. The macOS volume of the Keryx sound card applies on top of the board's own. Only one process can hold the
serial port: the tool takes it exclusively, as esptool and the IDF monitor do, and says when another has it
(`listen.py` takes no lock: beside the tool it loses lines to it, and the tool to it). When the board
restarts, its sound card goes away, and the tool stops and says so. macOS asks for microphone access for the terminal
on first run; without it the card gives silence, which the tool's first lines show.

## `fake_board` — a board that is not there

Speaks protocol v1 to a bridge and plays a scripted user, to try the bridge end to end without a board, a room or a
voice: the user's lines come from xAI text-to-speech, and the "loudspeaker" only counts what it is given and answers
`played` when it would have been heard. Everything that matters in
[a conversation](../bridge/README.md#the-conversation) happens between the bridge and xAI, and this shows it from
the board's side.

Run it with the bridge's Python, against a bridge on a spare port next to the one the real board talks to:

```bash
cd bridge && XDG_STATE_HOME=/tmp/keryx-test .venv/bin/python -m keryx_bridge.cli run --port 8799 \
    --no-wakes --no-wake-check --no-voiceid          # the bridge under test, with a session state of its own
bridge/.venv/bin/python tools/fake_board.py ws://127.0.0.1:8799/keryx
```

The script is three lines of the user's: at the wake word ("сделай потише": the volume tool), after the first thing
Keryx says ("спроси у агента, сколько будет два плюс два": a question it is told to hand to the agent), and once
Keryx has been quiet for four seconds after its second, not counting the time the agent works (a goodbye, on which
the model ends the conversation). The second line is for a bridge with an agent: without one the model has nobody
to ask and says so, and the lines to try are your own (`--say`).
Both logs together show what happened: the board's `play_start` / `play_stop` / `volume`, and the bridge's timing.

| Option | What |
|---|---|
| `--say TEXT` (up to three) | the user's lines instead of the script's |
| `--over 2` | say the second line 2 s into the first thing Keryx says: an interruption |
| `--stop-after 5` | press the stop button 5 s after Keryx first starts to speak |
| `--clip FILE.wav` or `--clip silence` | post it as the wake clip, for the wake check (run the bridge without `--no-wake-check`) |
| `--level -40` | how loud the user talks, dBFS over each line (the real board: about −33 for ordinary speech) |
| `--noise -62` | white noise in the microphone, dBFS: the room |
| `--echo -25` | mix the playback back into the microphone at that level, 100 ms late |

With Hermes as its agent (the `HERMES_URL` of its settings), the bridge under test talks to the real Hermes, in a
session of its own (the state folder above): Hermes may use its tools on the real speaker, so keep what is asked of
it harmless, all the more as a bridge that is killed in the middle of a request does not stop it at Hermes, which
works on to the end of it. Without a sign-in in that state folder the
conversations run on `XAI_API_KEY`, billed by the minute. To see what the speaker does when a conversation cannot
start, run the bridge with `KERYX_XAI_AUTH=subscription` and nobody signed in: the board gets the recorded phrase
as one answer, then `listen_stop`. To try the speaker without an agent, give the bridge under test a settings file
that says `[agent]` `kind = "none"` (`KERYX_SETTINGS=<file>`); to try it with the agent away, a `HERMES_URL` where
nothing listens. With `[music]` `providers = ["spotify"]` there and Spotify's keys in the settings, a bridge on a
machine without a receiver still finds music: asked to play a song, the model searches and is told that nothing
here plays it.

## `ota_push` — flash a build over Wi-Fi

Serves `../firmware/keryx/build/keryx.bin` (or `--image`) over http from this machine and tells the board to fetch
it with `ota url`, through the bridge's console or over USB:

```bash
.venv/bin/python ota_push.py --bridge http://<bridge host>:8765   # token from ../.env (KERYX_BRIDGE_TOKEN)
.venv/bin/python ota_push.py --usb
```

The board restarts into the image on trial (rolled back if it restarts within 30 s); this machine's firewall must
let it in on port 8070 (`--port`). Releases for everyone go through GitHub instead: see
[docs/building.md](../docs/building.md#updates-over-wi-fi).

## `watch_board.sh` — is the board there

Once a second: the board's USB serial port on this Mac, ping over Wi-Fi, and whether the bridge sees it; changes
are marked `<<<`. For hunting dropouts (a speaker's ground upsetting USB, Wi-Fi). Pings of 150–300 ms are the
board's Wi-Fi power save while idle (DTIM 3), single digits while it talks.

```bash
tools/watch_board.sh                      # KERYX_BOARD_IP, KERYX_BRIDGE_HTTP and KERYX_BRIDGE_TOKEN from ../.env
tools/watch_board.sh 192.168.1.20 http://192.168.1.10:8765
```
