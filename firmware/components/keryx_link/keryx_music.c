#include "keryx_music.h"

#include <errno.h>
#include <fcntl.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "esp_heap_caps.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/idf_additions.h"
#include "freertos/stream_buffer.h"
#include "freertos/task.h"
#include "keryx_console.h"
#include "lwip/netdb.h"
#include "lwip/sockets.h"

#define MUSIC_RATE 48000
#define MS_BYTES (MUSIC_RATE / 1000 * 2)
#define MUSIC_BUFFER_MS 4000
// Wi-Fi stalls for up to a second now and then (a lost packet and TCP's retransmission), which 800 ms did not cover
#define MUSIC_PRIME_MS 1200         // queued before the music starts, and again after it ran dry
#define MUSIC_TARGET_MS 1200        // what the resampling ratio keeps queued
#define MUSIC_MAX_MS 2500           // more than this queued (a stalled connection caught up): skip down to the target
#define MUSIC_LEVEL_STEP 0.0005f    // per 5 ms block: the queue's average over ~10 s
#define MUSIC_STEER 5e-6f           // ratio per millisecond off the target: 100 ppm of drift settles 20 ms off
#define MUSIC_STEER_MAX 2000e-6f    // 0.2 %, 3.5 cents: not heard
#define MUSIC_SHORT_BLOCKS 60       // 300 ms of 5 ms blocks with nothing new: play what is queued, however little
#define FADE_MS 200.0f              // the music comes in and goes out over this long, unless the bridge says otherwise
#define FLUSH_WAIT_MS 3000          // the next channel waits this long at most for the last one's fade-out
#define TAIL_MAX_MS 600.0f          // the fade-out with the queue's end is this long at most: half of what is queued
#define MUSIC_LOW_BLOCKS 100        // 500 ms of 5 ms blocks inside that fade-out, with audio still coming: queue anew
#define ATTACK_MS 30.0f             // the music goes down in about this long when a conversation starts,
#define RELEASE_MS 400.0f           // and comes back in this long, unless the bridge says otherwise
#define GAIN_STEP (1.0f / 2400)     // per frame: a new level is reached in ~50 ms, without a click
#define CONNECT_TIMEOUT_S 3
#define TASK_STACK 8192
// Above the link task (5) and the clip task (4): at a wake those send the preroll and the wake clip, some hundred
// packets, and that keeps core 0 full for half a second and more (the Wi-Fi and lwIP tasks take two thirds of it,
// the sender the rest). Below them this task did not run for as long, and the queue lost that much. It needs a
// few per cent of the core, so being ahead of them costs the microphone's stream nothing
#define TASK_PRIORITY 6
#define URL_MAX 201
#define TOKEN_MAX 201

static StreamBufferHandle_t buffer;  // the music task writes, the playback task reads; in PSRAM
static TaskHandle_t task_handle;
static portMUX_TYPE lock = portMUX_INITIALIZER_UNLOCKED;  // around the request below

// the request: keryx_music_start / keryx_music_stop write, the task takes
static char *want_url, *want_token;  // URL_MAX and TOKEN_MAX, in PSRAM
static bool start_pending;
static volatile bool stop_req;       // end the channel that is open

static volatile bool channel_open;
static volatile bool flush_req;      // the channel ended: the playback task fades out and empties the buffer
// what the bridge sets (music_start, music_set), as the playback task uses it: the music's level, how far down it
// goes while ducked, and the per-frame steps of the way down and back up
static volatile float gain = 1.0f, duck_gain = 0.25f;
static volatile float duck_down = 1000.0f / (ATTACK_MS * MUSIC_RATE), duck_up = 1000.0f / (RELEASE_MS * MUSIC_RATE);
static volatile float fade_step = 1000.0f / (FADE_MS * MUSIC_RATE);  // per frame: the fade in and the fade out
static volatile uint32_t bytes_in, ran_dry, skipped_ms;
static const char *volatile ended = "never opened";
static volatile uint32_t ended_count;  // channels that have ended

// playback task only
static bool playing;
// the fade: 0 when the music starts, up by fade_step a frame, and down with the queue's last `fade` ms or once
// the channel has ended
static float fade_now;
static int low_blocks;  // blocks in a row inside the fade-out with the queue's end
static float duck_now = 1.0f, gain_now = 1.0f;
static float level_ms = MUSIC_TARGET_MS, ratio = 1.0f;
static float hist[4];   // the resampler's last four input samples
static float phase;     // between hist[1] and hist[2], 0..1
#define CHUNK_BYTES 512
static int16_t *chunk;  // CHUNK_BYTES in PSRAM: what next_sample reads the buffer through
static size_t chunk_len, chunk_pos;
static volatile int low_ms = -1;  // the least queued while playing since the last report to the bridge
static size_t idle_bytes;
static int idle_blocks;  // blocks in which nothing new was queued, while waiting to start
static volatile int ppm_now;

bool keryx_music_open(void)
{
    return channel_open;
}

void keryx_music_status(keryx_music_status_t *status)
{
    status->open = channel_open;
    status->playing = playing;
    status->buffered_ms = buffer == NULL ? 0 : (int)(xStreamBufferBytesAvailable(buffer) / MS_BYTES);
    status->low_ms = low_ms < 0 ? status->buffered_ms : low_ms;
    status->ppm = ppm_now;
    status->ran_dry = ran_dry;
    status->skipped_ms = skipped_ms;
    status->bytes = bytes_in;
    status->ended = channel_open ? NULL : ended;
    status->ended_count = ended_count;  // read after `open`, and written before it: see music_task
}

void keryx_music_reported(void)
{
    low_ms = -1;
}

// The per-frame step of a move that takes about `ms`; at once for 0.
static float step_of(float ms)
{
    const float frames = ms * MUSIC_RATE / 1000;
    return frames < 1.0f ? 1.0f : 1.0f / frames;
}

void keryx_music_set(float gain_db, float duck_db, float attack_ms, float release_ms, float fade_ms)
{
    if (!isnan(fade_ms) && fade_ms >= 0) {
        fade_step = step_of(fade_ms);
    }
    if (!isnan(gain_db)) {
        gain = powf(10.0f, (gain_db > 0 ? 0 : gain_db) / 20.0f);
    }
    if (!isnan(duck_db)) {
        duck_gain = powf(10.0f, -fabsf(duck_db) / 20.0f);
    }
    if (!isnan(attack_ms) && attack_ms >= 0) {
        duck_down = step_of(attack_ms);
    }
    if (!isnan(release_ms) && release_ms >= 0) {
        duck_up = step_of(release_ms);
    }
}

void keryx_music_start(const char *ws_url, const char *token, int rate)
{
    if (rate != MUSIC_RATE) {
        keryx_console_printf("bridge music_start: rate %d not supported (%d)\n", rate, MUSIC_RATE);
        return;
    }
    taskENTER_CRITICAL(&lock);
    strlcpy(want_url, ws_url, URL_MAX);
    strlcpy(want_token, token, TOKEN_MAX);
    start_pending = true;
    stop_req = true;
    taskEXIT_CRITICAL(&lock);
    xTaskNotifyGive(task_handle);
}

void keryx_music_stop(void)
{
    taskENTER_CRITICAL(&lock);
    start_pending = false;
    stop_req = true;
    taskEXIT_CRITICAL(&lock);
}

// ws://host[:port][/path] -> host, port and the path of the music: <path>/music
static bool parse_url(const char *url, char *host, size_t host_size, int *port, char *path, size_t path_size)
{
    if (strncmp(url, "ws://", 5) != 0) {
        return false;  // wss:// would need TLS here
    }
    const char *p = url + 5;
    size_t n = strcspn(p, ":/");
    if (n == 0 || n >= host_size) {
        return false;
    }
    memcpy(host, p, n);
    host[n] = '\0';
    p += n;
    *port = 80;
    if (*p == ':') {
        *port = atoi(p + 1);
        p += strcspn(p, "/");
    }
    return *port > 0 && *port < 65536 && snprintf(path, path_size, "%s/music", p) < (int)path_size;
}

static int connect_to(const char *host, int port)
{
    struct addrinfo hints = {.ai_family = AF_INET, .ai_socktype = SOCK_STREAM}, *res = NULL;
    char port_str[8];
    snprintf(port_str, sizeof(port_str), "%d", port);
    if (getaddrinfo(host, port_str, &hints, &res) != 0 || res == NULL) {
        return -1;
    }
    int sock = socket(AF_INET, SOCK_STREAM, 0);
    if (sock >= 0) {
        // non-blocking, so that a network that drops the SYN fails in CONNECT_TIMEOUT_S
        const int flags = fcntl(sock, F_GETFL, 0);
        fcntl(sock, F_SETFL, flags | O_NONBLOCK);
        bool ok = connect(sock, res->ai_addr, res->ai_addrlen) == 0;
        if (!ok && errno == EINPROGRESS) {
            fd_set writable;
            FD_ZERO(&writable);
            FD_SET(sock, &writable);
            struct timeval timeout = {.tv_sec = CONNECT_TIMEOUT_S};
            int err = 0;
            socklen_t len = sizeof(err);
            ok = select(sock + 1, NULL, &writable, NULL, &timeout) == 1 &&
                 getsockopt(sock, SOL_SOCKET, SO_ERROR, &err, &len) == 0 && err == 0;
        }
        if (ok) {
            fcntl(sock, F_SETFL, flags);
            struct timeval timeout = {.tv_sec = 1};
            setsockopt(sock, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));
        } else {
            close(sock);
            sock = -1;
        }
    }
    freeaddrinfo(res);
    return sock;
}

// Sends the request and reads the answer's headers; true on 200, with the socket at the first byte of the body.
static bool request(int sock, const char *host, const char *path, const char *token)
{
    char head[URL_MAX + TOKEN_MAX + 96];  // on the stack, in PSRAM
    // HTTP/1.0: the body then comes as it is, not in chunks
    int n = snprintf(head, sizeof(head), "GET %s HTTP/1.0\r\nHost: %s\r\nAuthorization: Bearer %s\r\n\r\n", path, host,
                     token);
    if (n >= (int)sizeof(head) || send(sock, head, n, 0) != n) {
        return false;
    }
    size_t got = 0;
    int waited = 0;
    while (got < sizeof(head) - 1 && !stop_req) {
        int r = recv(sock, head + got, 1, 0);
        if (r == 1) {
            head[++got] = '\0';
            if (got >= 4 && strcmp(head + got - 4, "\r\n\r\n") == 0) {
                return strncmp(head, "HTTP/1.", 7) == 0 && strncmp(head + 8, " 200", 4) == 0;
            }
        } else if (r == 0 || (errno != EAGAIN && errno != EWOULDBLOCK) || ++waited > 5) {
            return false;
        }
    }
    return false;
}

// One channel, from the connection to its end; returns why it ended.
static const char *run(const char *url, const char *token)
{
    char host[96], path[URL_MAX + 8];
    int port;
    if (!parse_url(url, host, sizeof(host), &port, path, sizeof(path))) {
        return "the bridge's URL is not ws://host[:port][/path]";
    }
    for (int i = 0; flush_req && i < FLUSH_WAIT_MS / 5; i++) {
        vTaskDelay(pdMS_TO_TICKS(5));  // the playback task is still fading out the last channel's audio
    }
    int sock = connect_to(host, port);
    if (sock < 0) {
        return "cannot connect";
    }
    const char *why = "stopped";
    if (!request(sock, host, path, token)) {
        why = stop_req ? "stopped" : "the bridge refused";
    } else {
        uint8_t buf[1460];  // on the stack, in PSRAM
        size_t have = 0;    // an odd byte left from the last read
        while (!stop_req) {
            int n = recv(sock, buf + have, sizeof(buf) - have, 0);
            if (n == 0) {
                why = "the bridge closed it";
                break;
            }
            if (n < 0) {
                if (errno == EAGAIN || errno == EWOULDBLOCK) {
                    continue;  // nothing for a second: the source is paused
                }
                why = "the connection broke";
                break;
            }
            bytes_in += n;
            have += n;
            const size_t whole = have & ~(size_t)1;
            size_t sent = 0;
            // a full buffer holds back the TCP stream; the bridge drops what it cannot send
            while (sent < whole && !stop_req) {
                size_t free_bytes = xStreamBufferSpacesAvailable(buffer) & ~(size_t)1;
                size_t part = whole - sent < free_bytes ? whole - sent : free_bytes;
                if (part == 0) {
                    vTaskDelay(pdMS_TO_TICKS(10));
                    continue;
                }
                sent += xStreamBufferSend(buffer, buf + sent, part, 0);
            }
            if (have > whole) {
                buf[0] = buf[whole];  // the odd byte waits for its other half; after a full read there is none
            }
            have -= whole;
        }
    }
    close(sock);
    return why;
}

static void music_task(void *arg)
{
    char url[URL_MAX], token[TOKEN_MAX];  // on the stack, in PSRAM
    for (;;) {
        taskENTER_CRITICAL(&lock);
        const bool start = start_pending;
        if (start) {
            start_pending = false;
            stop_req = false;
            strlcpy(url, want_url, sizeof(url));
            strlcpy(token, want_token, sizeof(token));
            bytes_in = ran_dry = skipped_ms = 0;
            channel_open = true;
        }
        taskEXIT_CRITICAL(&lock);
        if (!start) {
            ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
            continue;
        }
        keryx_console_printf("music: opening the channel\n");
        const char *why = run(url, token);
        ended = why;
        ended_count++;  // before channel_open: whoever sees the channel closed has the count that says so
        flush_req = true;
        channel_open = false;
        keryx_console_printf("music: channel closed (%s), %u bytes, ran dry %u times, skipped %u ms\n", why,
                             (unsigned)bytes_in, (unsigned)ran_dry, (unsigned)skipped_ms);
    }
}

esp_err_t keryx_music_init(void)
{
    chunk = heap_caps_malloc(CHUNK_BYTES, MALLOC_CAP_SPIRAM);
    want_url = heap_caps_calloc(1, URL_MAX, MALLOC_CAP_SPIRAM);
    want_token = heap_caps_calloc(1, TOKEN_MAX, MALLOC_CAP_SPIRAM);
    // last: the playback task, which is running already, takes the buffer as the sign that all of this is there
    buffer = xStreamBufferCreateWithCaps(MUSIC_BUFFER_MS * MS_BYTES, 1, MALLOC_CAP_SPIRAM);
    // The stack in PSRAM: this task never writes flash. Its control block must be internal, and goes to the RTC
    // fast memory, which the heap has as a region of its own: every byte taken from the main internal RAM comes
    // off the one piece of it that is still 8 KB long, and the update task's stack needs that (keryx_ota.c)
    StackType_t *stack = heap_caps_malloc(TASK_STACK, MALLOC_CAP_SPIRAM);
    StaticTask_t *tcb = heap_caps_malloc(sizeof(StaticTask_t), MALLOC_CAP_RTCRAM);
    if (tcb == NULL) {
        tcb = heap_caps_malloc(sizeof(StaticTask_t), MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    }
    if (buffer == NULL || chunk == NULL || want_url == NULL || want_token == NULL || stack == NULL || tcb == NULL) {
        return ESP_ERR_NO_MEM;
    }
    task_handle = xTaskCreateStaticPinnedToCore(music_task, "music", TASK_STACK, NULL, TASK_PRIORITY, stack, tcb, 0);
    return task_handle != NULL ? ESP_OK : ESP_ERR_NO_MEM;
}

// The next input sample into the resampler's history; false when the buffer is empty.
static bool next_sample(void)
{
    if (chunk_pos >= chunk_len) {
        size_t avail = xStreamBufferBytesAvailable(buffer) & ~(size_t)1;
        chunk_len = xStreamBufferReceive(buffer, chunk, avail < CHUNK_BYTES ? avail : CHUNK_BYTES, 0) / 2;
        chunk_pos = 0;
        if (chunk_len == 0) {
            return false;
        }
    }
    hist[0] = hist[1];
    hist[1] = hist[2];
    hist[2] = hist[3];
    hist[3] = chunk[chunk_pos++];
    return true;
}

static void drop_all(void)
{
    while (xStreamBufferReceive(buffer, chunk, CHUNK_BYTES, 0) > 0) {
    }
    chunk_len = chunk_pos = 0;
    memset(hist, 0, sizeof(hist));
    phase = 0;
    playing = false;
}

bool keryx_music_mix(int16_t *out, size_t frames, bool duck)
{
    if (buffer == NULL) {
        return false;  // the playback task runs before keryx_music_init
    }
    const bool ending = flush_req;
    if (ending && !playing) {
        drop_all();
        flush_req = false;
        return false;
    }
    const size_t queued_bytes = xStreamBufferBytesAvailable(buffer);
    size_t queued = queued_bytes / MS_BYTES;  // ms
    if (!playing) {
        // something short (a chime) never fills MUSIC_PRIME_MS: once nothing more comes, play what there is
        idle_blocks = queued_bytes > 0 && queued_bytes == idle_bytes ? idle_blocks + 1 : 0;
        idle_bytes = queued_bytes;
        if (queued < MUSIC_PRIME_MS && idle_blocks < MUSIC_SHORT_BLOCKS) {
            return false;
        }
        idle_blocks = 0;
        playing = true;
        fade_now = 0;
        low_blocks = 0;
        level_ms = MUSIC_TARGET_MS;
        ratio = 1.0f;
        gain_now = gain;
    }
    if (queued > MUSIC_MAX_MS) {
        // a stalled connection caught up: back to the target at once, rather than a second late for minutes
        size_t drop = (queued - MUSIC_TARGET_MS) * MS_BYTES;
        while (drop > 0) {
            size_t n = xStreamBufferReceive(buffer, chunk, drop < CHUNK_BYTES ? drop : CHUNK_BYTES, 0);
            if (n == 0) {
                break;
            }
            drop -= n;
        }
        skipped_ms += queued - MUSIC_TARGET_MS;
        queued = MUSIC_TARGET_MS;
        level_ms = MUSIC_TARGET_MS;
    }
    if (low_ms < 0 || (int)queued < low_ms) {
        low_ms = (int)queued;
    }
    // our clock against the bridge's: a little faster with more queued than the target, slower with less
    level_ms += MUSIC_LEVEL_STEP * ((float)queued - level_ms);
    float steer = MUSIC_STEER * (level_ms - MUSIC_TARGET_MS);
    steer = steer > MUSIC_STEER_MAX ? MUSIC_STEER_MAX : steer < -MUSIC_STEER_MAX ? -MUSIC_STEER_MAX : steer;
    ratio = 1.0f + steer;
    ppm_now = (int)(steer * 1e6f);

    const float duck_to = duck ? duck_gain : 1.0f, level = gain, down = duck_down, up = duck_up, fade = fade_step;
    // what is left to play, in frames: its last `fade` ms go out with it, so that the end (the player stopped, or the
    // audio comes late) is never a cut. What arrives during this block counts from the next one
    float left = (float)(xStreamBufferBytesAvailable(buffer) / 2 + (chunk_len - chunk_pos));
    const float tail = fade > 1000.0f / (TAIL_MAX_MS * MUSIC_RATE) ? fade : 1000.0f / (TAIL_MAX_MS * MUSIC_RATE);
    // Audio that goes on coming with the queue this short (the source paused for nearly as long as the queue) would
    // stay turned down, and one more stall from dry: go out and queue MUSIC_PRIME_MS again
    low_blocks = !ending && left * tail < 1.0f ? low_blocks + 1 : 0;
    const bool refill = low_blocks > MUSIC_LOW_BLOCKS;
    size_t made = 0;
    for (; made < frames; made++) {
        bool dry = false;
        while (phase >= 1.0f) {
            if (!next_sample()) {
                dry = true;
                break;
            }
            phase -= 1.0f;
            left -= 1.0f;
        }
        if (dry) {
            break;
        }
        // four-point Hermite between hist[1] and hist[2]
        const float t = phase, a = hist[0], b = hist[1], c = hist[2], d = hist[3];
        const float c1 = 0.5f * (c - a), c2 = a - 2.5f * b + 2.0f * c - 0.5f * d, c3 = 0.5f * (d - a) + 1.5f * (b - c);
        float v = ((c3 * t + c2) * t + c1) * t + b;
        phase += ratio;
        duck_now += (duck_to - duck_now) * (duck_to < duck_now ? down : up);
        gain_now += (level - gain_now) * GAIN_STEP;
        // the fade: up to full, but never above what the queue's end allows, and down to nothing once the channel
        // has ended; above the end's line (a new, longer fade) it comes down faster, to be at 0 with it
        float top = left < 0 ? 0 : left * tail;
        top = top > 1.0f ? 1.0f : top;
        if (ending || refill) {
            fade_now = fade_now > fade ? fade_now - fade : 0;
        } else if (fade_now < top) {
            fade_now = fade_now + fade < top ? fade_now + fade : top;
        }
        if (fade_now > top) {
            fade_now = fade_now - tail > top ? fade_now - tail : top;
        }
        v *= gain_now * duck_now * fade_now;
        v += out[made];  // on top of what the block holds already
        out[made] = v > 32767.0f ? 32767 : v < -32768.0f ? -32768 : (int16_t)v;
    }
    if (ending) {
        if (fade_now <= 0 || made < frames) {
            drop_all();  // faded out: the rest is dropped
            flush_req = false;
        }
    } else if (made < frames || (refill && fade_now <= 0)) {
        // ran dry, or as good as: the source paused, or its audio comes late; queue MUSIC_PRIME_MS again
        ran_dry++;
        playing = false;
        memset(hist, 0, sizeof(hist));
        phase = 0;
    }
    return made > 0;
}
