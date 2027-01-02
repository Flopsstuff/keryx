#!/usr/bin/env bash
# How the Keryx board mixes music with Keryx's voice, through the bridge running on this machine:
#   ./music.sh               print the five settings
#   ./music.sh duck 4        the music gets 4 times quieter during a conversation (1: not at all)
#   ./music.sh attack 30     it goes down in about 30 ms
#   ./music.sh release 400   and comes back in about 400 ms
#   ./music.sh gain -6       the music's level against Keryx's voice, dB (0 or lower)
#   ./music.sh fade 200      it fades in over 200 ms when it starts, and out when it ends (0: a cut)
# A change acts at once, also on music that is playing, and is kept across restarts of the bridge.
# What there is to play, from the music providers that are on (bridge/README.md, "Music"):
#   ./music.sh search get lucky daft punk          tracks by name, each with its id; more with
#                                                  --kinds track,album,artist,playlist and --limit N
#   ./music.sh library playlists | saved           the user's own playlists, their saved tracks
#   ./music.sh library items <ID>                  the tracks of one playlist, by the playlist's id
#   ./music.sh library recent                      the tracks the user played last
#   ./music.sh library top_tracks | top_artists    what they play most; --period month|half_year|year
#   ./music.sh play <ID>                           play what an id names on the speaker, in place of what plays
#   ./music.sh queue <ID>                          add a track after what plays
# And what plays itself:
#   ./music.sh pause | resume | next | previous | shuffle_on | shuffle_off
#   ./music.sh stop                        done with the music: stopped, and no longer told of as paused
#   ./music.sh repeat_one | repeat_all | repeat_off    repeat the track, or the album or playlist
#   ./music.sh seek 90                     move to a position in the track, in seconds (or 1:30)
#   ./music.sh mute | unmute               the music goes on, unheard (Keryx's voice is not affected)
#   ./music.sh now                         what plays: the track, the position, paused or muted, as far as known
#   ./music.sh queue                       and every track queued after it (where the player has a queue)
set -euo pipefail
ROOT=$(cd "$(dirname "$0")" && pwd)
BRIDGE=${KERYX_VENV:-$ROOT/bridge/.venv}/bin/keryx-bridge
[ -x "$BRIDGE" ] || { echo "the bridge is not installed here (bridge/install.sh)" >&2; exit 1; }
case "$#:${1:-}" in
    0:) "$BRIDGE" music ;;
    *:search|*:library) "$BRIDGE" music "$@" ;;
    2:duck|2:attack|2:release|2:gain|2:fade|2:play|2:queue|2:seek) "$BRIDGE" music "$1" "$2" ;;
    1:pause|1:resume|1:next|1:previous|1:shuffle_on|1:shuffle_off|1:repeat_off|1:repeat_all|1:repeat_one|\
    1:mute|1:unmute|1:now|1:queue) "$BRIDGE" music "$1" ;;
    *) sed -n '2,23p' "$0" >&2; exit 2 ;;
esac
