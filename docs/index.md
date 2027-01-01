# Keryx documentation

Keryx is a voice interface to [Hermes](https://github.com/NousResearch/hermes-agent): a XIAO ESP32S3 on a
reSpeaker Flex hears "Hey Keryx", streams the request over Wi-Fi to a voice bridge next to Hermes and plays the
answer.

## Getting started

- [Flashing](flashing.md) — put the firmware on the board (the XVF3800's I2S firmware, then the XIAO), check it and
  pair it with the bridge. No ESP-IDF needed.
- [setup.sh](../setup.sh) — all of it in one go on the bridge's machine: installs the bridge, flashes, pairs.
- [Bridge](../bridge/README.md) — the service between the board and Hermes: install, pairing, commands, the
  conversation and its voice model, the agent (Hermes, or a speaker without one), signing in to xAI, the settings
  file, MCP servers for the voice model and the speaker as an MCP server for agents, HTTP control, music and Spotify.
- [Assembly](assembly.md) — the first Keryx built into an Edifier R1100 speaker: where everything goes, with
  photos.
- [CAD](../cad/README.md) — the printed parts (the mic hat, the encoder knob): parametric Onshape features and their
  STLs.

## Development

- [Building the firmware](building.md) — toolchain, building, flashing development builds, console, versions,
  releases.
- [Firmware](../firmware/README.md) — what each ESP-IDF project and component does, the console commands, the
  bridge protocol v1, measurements.
- [Wake word](../wakeword/README.md) — data, training and export of the "Hey Keryx" model.
- [Voice ID](../voiceid/README.md) — who is talking: recording the household, speaker embedding models, calibration,
  the live stand, and the bundle the bridge loads.
- [Tools](../tools/README.md) — bench tools on the Mac: XVF3800 control, the mic-array dashboard, recording around
  wake events, a board that is not there for trying the bridge, the board on USB as a board of the bridge.

## Reference

- [reSpeaker Flex and the XVF3800](respeaker-flex-xvf3800.md) — the board: pins, the XVF3800's parameters and
  output mux, I2S mode, switching its firmware.
- [Speech providers](speech-providers.md) — history: the STT and TTS services measured for the bridge's first
  design, the chained pipeline, and why xAI.
