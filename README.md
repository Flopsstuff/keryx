# Keryx

**A "Hey Keryx" voice speaker for the [Hermes agent](https://github.com/NousResearch/hermes-agent).** A
[XIAO ESP32S3](https://wiki.seeedstudio.com/xiao_esp32s3_getting_started/) on a
[Seeed reSpeaker Flex XVF3800](https://wiki.seeedstudio.com/respeaker_flex_introduction/) listens for its wake word
on the device, then lets you talk to Hermes out loud: the microphone goes over Wi-Fi to a small voice bridge next
to Hermes, a realtime voice model holds the conversation there and hands Hermes the work, and the answer comes back
as speech. A sibling of [RaspiDR](https://github.com/Flopsstuff/raspidr) on
different hardware.

*Keryx* (κῆρυξ) is Greek for a herald — the one who speaks aloud for Hermes.

![The prototype: the reSpeaker Flex core board with the XIAO ESP32S3 underneath, its circular four-microphone array and the Wi-Fi antenna](docs/images/keryx-prototype.jpg)

The first Keryx, built into an Edifier R1100 speaker ([how](docs/assembly.md)):

<table>
  <tr>
    <th width="33%">Front</th>
    <th width="33%">Back</th>
    <th width="33%">Demo (<a href="docs/videos/keryx-demo.mp4">download</a>)</th>
  </tr>
  <tr>
    <td><img src="docs/images/assembly/11.jpg" width="260"
      alt="Keryx in an Edifier R1100, front: the Keryx hat over the microphones on top, the LED ring shining through
      the grille"></td>
    <td><img src="docs/images/assembly/7.jpg" width="260"
      alt="Keryx in an Edifier R1100, back: the speaker's volume and bass knobs and the Keryx knob on an aluminium
      plate"></td>
    <td><video src="https://github.com/user-attachments/assets/df767fc8-8a61-4bc3-9485-95db17dcb93e" width="260"
      controls muted></video></td>
  </tr>
</table>

🔧 **[How it was built](docs/assembly.md)**: the wiring, the parts and photos of the assembly.

## What it does

- **Wake word on the board.** "Hey Keryx" (or «Хей / Эй, Керикс») is recognized by a small streaming model trained
  for this project and running on the ESP32-S3; nothing leaves the room until it is said.
- **Talk, not commands.** After the wake word the conversation goes on without it: ask a follow-up, or talk over an
  answer to stop it. A few seconds of silence end the conversation.
- **A voice that answers at once.** The conversation is held by xAI's realtime voice model: it hears you while it
  talks, answers small talk and simple questions itself in about half a second, and works the speaker (the volume,
  the music, the microphone) without a round trip.
- **Hermes does the thinking.** What needs an action, your data or memory the voice model hands to Hermes through
  its OpenAI-compatible API, with all its tools, memory and skills; the answers are short and written for the ear,
  and said word for word.
- **It knows who is talking.** Optionally, the bridge recognizes the household's voices and puts who is speaking,
  and how sure it is, in front of every request (`[voice: Alex 0.97]`, or `unknown` for a guest), so Hermes can
  answer each of them personally. The voice profiles come from a few minutes of each person talking through the
  board and stay on your machines ([voice ID](voiceid/README.md)).
- **Hermes can speak first, and works the speaker.** The bridge is an MCP server too: the speaker as tools for
  Hermes and other agents, on any machine. `say` for reminders, timers and anything you asked to be told later, the
  volume, the microphone, the conversation, the music ([the bridge](bridge/README.md#the-speaker-as-an-mcp-server)).
- **The room stays clean.** The XVF3800 cancels Keryx's own voice from the microphones (its playback is the echo
  reference), beam-forms towards the speaker and suppresses noise.

## How it works

![Keryx architecture: the board's microphones go through the XVF3800 and the wake word on the ESP32-S3, then over a Wi-Fi WebSocket to the voice bridge on a Raspberry Pi 5, which runs xAI speech-to-text, Hermes and xAI text-to-speech and streams the answer back to the board's speaker](docs/images/keryx-architecture.jpg)

The voice model starts to answer about half a second after you stop; what it hands to Hermes takes Hermes' own
thinking time, with a quiet sound meanwhile. The conversations run on an xAI subscription the bridge is signed in
to, or on an xAI API key, billed by the minute ([the bridge](bridge/README.md#signing-in-to-xai)). The picture
above still shows the first design, speech-to-text → Hermes → text-to-speech, which the voice model replaced
([its measurements](docs/speech-providers.md)).

## What you need

- A [reSpeaker Flex XVF3800](https://wiki.seeedstudio.com/respeaker_flex_introduction/) with a XIAO ESP32S3 and its
  U.FL Wi-Fi antenna, and a speaker on its 3.5 mm output (or a 4 Ω speaker on its JST amplifier output, which needs
  the 12 V input).
- [Hermes](https://github.com/NousResearch/hermes-agent) with its API server enabled.
- An [xAI API key](https://console.x.ai): the conversations run on it unless the bridge is signed in to an xAI
  subscription, and what Keryx says on its own always does.
- A Linux machine on the same network for the bridge — usually the one running Hermes. Python 3.11+, git-lfs.

## Quick start

On the machine that will run the bridge, with the board connected by USB:

```bash
git clone https://github.com/Flopsstuff/keryx.git && cd keryx
./setup.sh
```

`setup.sh` installs the bridge as a service, asks for the keys, flashes the board and pairs it with the bridge over
Wi-Fi; after that the board runs on any USB power supply. The XVF3800 itself needs Seeed's I2S firmware once,
before anything else — see [flashing](docs/flashing.md).

## Documentation

**[docs/index.md](docs/index.md)** is the map: flashing and pairing, the bridge, building the firmware, training
the wake word, voice ID, the board's hardware notes and the measurements behind the design choices.

## License

[Apache License 2.0](LICENSE). Vendored components keep their own licenses: `firmware/components/micro_frontend`
(TensorFlow Lite Micro's frontend, Apache-2.0, with KISS FFT, BSD-3-Clause) and
`firmware/components/usb_device_uac` (Espressif, Apache-2.0).

Work in progress.
