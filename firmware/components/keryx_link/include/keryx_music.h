/*
 * Music from the bridge: a channel of its own beside the WebSocket, open only while something plays.
 *
 * On {"type":"music_start"} the board opens a second TCP connection to the bridge, `GET <bridge path>/music` with the
 * token, and plays the body as it comes: 48 kHz mono PCM16 LE, sent in real time. {"type":"music_stop"}, or the
 * bridge going away, closes it. The answers' channel (play_start … play_end) is untouched, and the two are mixed: the
 * music is turned down while a conversation is on or the bridge is speaking. Its level, how far down it goes and
 * how fast come with music_start and, at any time, with {"type":"music_set"}. It never starts or ends with a cut:
 * it fades in, and fades out with the last of what is queued (the player stopped or paused, or the audio came late)
 * and when the channel is closed.
 *
 * The bridge's clock is not ours (the XVF3800's): the music is resampled by a ratio within ±0.2 % that keeps
 * MUSIC_TARGET_MS queued, so the buffer neither runs dry nor grows over hours. That buffer is long (Wi-Fi delivers
 * in bursts and stalls for up to a second now and then), so music is a good second late.
 */
#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"

typedef struct {
    bool open;         // a channel is wanted: from music_start until it is closed
    bool playing;      // primed and playing
    int buffered_ms;
    int low_ms;        // the least that was queued while playing since keryx_music_reported: how close to dry
    int ppm;           // the resampling ratio's offset from 1
    uint32_t ran_dry;  // times the buffer emptied while playing: the source paused, or its audio came late
    uint32_t skipped_ms;  // dropped because more than MUSIC_MAX_MS were queued
    uint32_t bytes;    // received on this channel
    const char *ended;    // why the last channel closed, or NULL while it is open
    uint32_t ended_count; // channels that have ended: it tells of one that came and went between two looks
} keryx_music_status_t;

// The buffer (PSRAM) and the task; from keryx_link_start.
esp_err_t keryx_music_init(void);

// Opens the channel to the bridge at `ws_url` (ws://host[:port][/path]), closing one that is open.
void keryx_music_start(const char *ws_url, const char *token, int rate);

// The music's level against full scale (`gain_db`, up to 0), how far down it goes while keryx_music_mix is told to
// duck (`duck_db`), about how long the way down and the way back take (`attack_ms`, `release_ms`; 0: at once), and
// how long the music takes to fade in when it starts and to fade out when it ends (`fade_ms`; 0: a cut; the fade
// out with the end of the queue is 600 ms at most, as only 1.2 s are queued).
// NAN leaves one as it is. They act at once, also on music that is playing, without a click, and stay until the
// next change or a restart (then: 0 dB, 12 dB, 30 ms, 400 ms, 200 ms).
void keryx_music_set(float gain_db, float duck_db, float attack_ms, float release_ms, float fade_ms);

// Closes the channel: what is queued fades out over the fade time, and the rest of it is dropped.
void keryx_music_stop(void);

// From music_start until the channel is closed: Wi-Fi power save stays off.
bool keryx_music_open(void);

// Playback task, every block: adds `frames` of music at 48 kHz mono to what out holds (nothing when there is none),
// saturating; `duck` while a conversation is on or the bridge speaks. Returns false when it added nothing.
bool keryx_music_mix(int16_t *out, size_t frames, bool duck);

void keryx_music_status(keryx_music_status_t *status);
// The status just taken went to the bridge: low_ms starts anew.
void keryx_music_reported(void);
