#!/usr/bin/env bash
# How the Keryx board mixes music with Keryx's voice, through the bridge running on this machine:
#   ./music.sh               print the five settings
#   ./music.sh duck 4        the music gets 4 times quieter during a conversation (1: not at all)
#   ./music.sh attack 30     it goes down in about 30 ms
#   ./music.sh release 400   and comes back in about 400 ms
#   ./music.sh gain -6       the music's level against Keryx's voice, dB (0 or lower)
#   ./music.sh fade 200      it fades in over 200 ms when it starts, and out when it ends (0: a cut)
# A change acts at once, also on music that is playing, and is kept across restarts of the bridge.
# And what plays itself (Spotify's receiver, or an MPRIS player):
#   ./music.sh pause | resume | next | previous | shuffle_on | shuffle_off
#   ./music.sh play spotify:album:<ID>     play a Spotify URI on the speaker; queue <URI> adds a track after it
#   ./music.sh mute | unmute               the music goes on, unheard (Keryx's voice is not affected)
#   ./music.sh now                         what plays: the track, the position, paused or muted, as far as known
#   ./music.sh queue                       and every track queued after it (Spotify on the speaker)
set -euo pipefail
ROOT=$(cd "$(dirname "$0")" && pwd)
BRIDGE=${KERYX_VENV:-$ROOT/bridge/.venv}/bin/keryx-bridge
[ -x "$BRIDGE" ] || { echo "the bridge is not installed here (bridge/install.sh)" >&2; exit 1; }
case "$#:${1:-}" in
    0:) "$BRIDGE" music ;;
    2:duck|2:attack|2:release|2:gain|2:fade|2:play|2:queue) "$BRIDGE" music "$1" "$2" ;;
    1:pause|1:resume|1:next|1:previous|1:shuffle_on|1:shuffle_off|1:mute|1:unmute|1:now|1:queue) "$BRIDGE" music "$1" ;;
    *) sed -n '2,15p' "$0" >&2; exit 2 ;;
esac
