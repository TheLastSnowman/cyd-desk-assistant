// The voice link: find the desk listener, open an authenticated TCP connection, and
// stream frames to it. The protocol is described in pc/voice.py.
//
// The audio task only ever writes into an in-memory buffer (link_send); this task owns
// the socket, so a slow network can't stall the microphone.
#include <string.h>
#include <errno.h>
#include <stdio.h>
#include <sys/socket.h>
#include <netdb.h>
#include <arpa/inet.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/stream_buffer.h"
#include "freertos/semphr.h"
#include "esp_log.h"
#include "esp_random.h"
#include "esp_timer.h"
#include "esp_http_client.h"
#include "esp_heap_caps.h"
#include "mbedtls/md.h"
#include "cJSON.h"
#include "secrets.h"
#include "volt.h"

#ifndef PC_HOST
#define PC_HOST ""
#endif
#ifndef PC_PORT
#define PC_PORT 8765
#endif

static const char *TAG = "link";

#define DISCOVERY_PORT 8766
#define KEEPALIVE_US   (15 * 1000000LL)
#define DEAD_US        (50 * 1000000LL)   // nothing from the PC this long: reconnect
#define OUT_BUF        (96 * 1024)        // ~3 s of audio, in PSRAM

static StreamBufferHandle_t s_out;
static SemaphoreHandle_t s_out_lock;
static volatile bool s_up;

// ---- small helpers ------------------------------------------------------------

static void hmac_hex(const char *msg, char out[65]) {
    unsigned char mac[32];
    mbedtls_md_hmac(mbedtls_md_info_from_type(MBEDTLS_MD_SHA256),
                    (const unsigned char *)PC_TOKEN, strlen(PC_TOKEN),
                    (const unsigned char *)msg, strlen(msg), mac);
    for (int i = 0; i < 32; i++) sprintf(out + 2 * i, "%02x", mac[i]);
}

static bool same_hex(const char *a, const char *b, size_t n) {   // constant time
    unsigned char d = 0;
    for (size_t i = 0; i < n; i++) d |= (unsigned char)(a[i] ^ b[i]);
    return d == 0;
}

static void new_nonce(char out[33]) {
    for (int i = 0; i < 16; i++) sprintf(out + 2 * i, "%02x", (unsigned)(esp_random() & 0xff));
}

static bool send_all(int sock, const void *data, size_t len) {
    const char *p = data;
    while (len) {
        int n = send(sock, p, len, 0);
        if (n <= 0) return false;
        p += n;
        len -= n;
    }
    return true;
}

// ---- finding the PC -------------------------------------------------------------

// Broadcast "DESKQ1 <nonce>" and wait for "DESKA1 <port> <hmac>" from the listener.
// Only an answer whose HMAC checks out is believed (see desk_listener.py).
static bool discover(char ip[16], int *http_port) {
    int sock = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    if (sock < 0) return false;
    int yes = 1;
    setsockopt(sock, SOL_SOCKET, SO_BROADCAST, &yes, sizeof yes);
    struct timeval tv = {.tv_sec = 0, .tv_usec = 300000};
    setsockopt(sock, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);

    char nonce[33], query[48];
    new_nonce(nonce);
    snprintf(query, sizeof query, "DESKQ1 %s", nonce);
    struct sockaddr_in to = {.sin_family = AF_INET, .sin_port = htons(DISCOVERY_PORT),
                             .sin_addr.s_addr = htonl(INADDR_BROADCAST)};
    bool found = false;
    for (int attempt = 0; attempt < 5 && !found; attempt++) {
        sendto(sock, query, strlen(query), 0, (struct sockaddr *)&to, sizeof to);
        int64_t until = esp_timer_get_time() + 600000;
        while (!found && esp_timer_get_time() < until) {
            char buf[128];
            struct sockaddr_in from;
            socklen_t flen = sizeof from;
            int n = recvfrom(sock, buf, sizeof buf - 1, 0, (struct sockaddr *)&from, &flen);
            if (n <= 0) continue;
            buf[n] = 0;
            int port;
            char mac[65];
            if (sscanf(buf, "DESKA1 %d %64s", &port, mac) != 2 || strlen(mac) != 64) continue;
            char msg[96], want[65];
            snprintf(msg, sizeof msg, "DESKA1|%s|%d", nonce, port);
            hmac_hex(msg, want);
            if (!same_hex(mac, want, 64)) {
                ESP_LOGW(TAG, "discovery answer with a bad signature, ignored");
                continue;
            }
            inet_ntoa_r(from.sin_addr, ip, 16);
            *http_port = port;
            found = true;
        }
    }
    close(sock);
    return found;
}

// GET /api/voice on the listener: the voice link's TCP port.
static int voice_port(const char *ip, int http_port) {
    char url[64];
    snprintf(url, sizeof url, "http://%s:%d/api/voice", ip, http_port);
    esp_http_client_config_t cfg = {.url = url, .timeout_ms = 5000};
    esp_http_client_handle_t c = esp_http_client_init(&cfg);
    esp_http_client_set_header(c, "X-Token", PC_TOKEN);
    int port = -1;
    char body[512];
    if (esp_http_client_open(c, 0) == ESP_OK) {
        esp_http_client_fetch_headers(c);
        int status = esp_http_client_get_status_code(c);
        int n = esp_http_client_read_response(c, body, sizeof body - 1);
        if (status == 200 && n > 0) {
            body[n] = 0;
            cJSON *j = cJSON_Parse(body);
            cJSON *ok = cJSON_GetObjectItem(j, "ok"), *p = cJSON_GetObjectItem(j, "port");
            if (cJSON_IsTrue(ok) && cJSON_IsNumber(p)) port = p->valueint;
            else ESP_LOGW(TAG, "listener says: %s", body);
            cJSON_Delete(j);
        } else {
            ESP_LOGW(TAG, "/api/voice answered %d", status);
        }
    }
    esp_http_client_cleanup(c);
    return port;
}

// ---- the connection --------------------------------------------------------------

static int read_line(int sock, char *buf, size_t size) {
    size_t n = 0;
    while (n + 1 < size) {
        char c;
        if (recv(sock, &c, 1, 0) != 1) return -1;
        if (c == '\n') break;
        buf[n++] = c;
    }
    buf[n] = 0;
    if (n && buf[n - 1] == '\r') buf[--n] = 0;
    return n;
}

static int connect_and_auth(const char *ip, int port) {
    int sock = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (sock < 0) return -1;
    struct sockaddr_in to = {.sin_family = AF_INET, .sin_port = htons(port)};
    inet_pton(AF_INET, ip, &to.sin_addr);
    struct timeval tv = {.tv_sec = 5};
    setsockopt(sock, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
    setsockopt(sock, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof tv);
    int one = 1;
    setsockopt(sock, IPPROTO_TCP, TCP_NODELAY, &one, sizeof one);
    if (connect(sock, (struct sockaddr *)&to, sizeof to) != 0) goto fail;

    char line[80], nonce[40], msg[64], mac[65], auth[80];
    if (read_line(sock, line, sizeof line) < 0 || sscanf(line, "VOLT1 %39s", nonce) != 1) goto fail;
    snprintf(msg, sizeof msg, "VOLTAUTH|%s", nonce);
    hmac_hex(msg, mac);
    snprintf(auth, sizeof auth, "AUTH %s\n", mac);
    if (!send_all(sock, auth, strlen(auth))) goto fail;
    if (read_line(sock, line, sizeof line) < 0 || strcmp(line, "OK") != 0) {
        ESP_LOGE(TAG, "the listener refused the token: check PC_TOKEN");
        goto fail;
    }
    return sock;
fail:
    close(sock);
    return -1;
}

static bool send_frame(int sock, char type, const void *data, size_t len) {
    unsigned char h[5] = {(unsigned char)type, len >> 24, len >> 16, len >> 8, len};
    return send_all(sock, h, 5) && (len == 0 || send_all(sock, data, len));
}

// Frames from the PC, assembled from whatever recv() returns.
static unsigned char s_in[4096];
static size_t s_in_len;

static void on_frame(char type, const unsigned char *p, size_t len) {
    if (type == 'P') {          // the PC wants a photo
        cJSON *j = cJSON_ParseWithLength((const char *)p, len);
        cJSON *id = cJSON_GetObjectItem(j, "id");
        cJSON *view = cJSON_GetObjectItem(j, "view");
        bool face = cJSON_IsString(view) && !strcmp(view->valuestring, "face");
        camera_request(cJSON_IsNumber(id) ? (uint32_t)id->valuedouble : 0, face);
        cJSON_Delete(j);
        return;
    }
    if (type == 'L') {          // listen mode: record the next thing said (dictation)
        cJSON *j = cJSON_ParseWithLength((const char *)p, len);
        cJSON *lim = cJSON_GetObjectItem(j, "limit_ms"), *q = cJSON_GetObjectItem(j, "quiet_ms");
        audio_listen(cJSON_IsNumber(lim) ? (int)lim->valuedouble : 60000,
                     cJSON_IsNumber(q) ? (int)q->valuedouble : 2000);
        cJSON_Delete(j);
        return;
    }
    if (type != 'T') return;   // 'K' keepalives just count as life
    cJSON *j = cJSON_ParseWithLength((const char *)p, len);
    cJSON *kind = cJSON_GetObjectItem(j, "kind"), *text = cJSON_GetObjectItem(j, "text");
    if (cJSON_IsString(kind) && cJSON_IsString(text))
        ESP_LOGI(TAG, "PC %s: %s", kind->valuestring, text->valuestring);
    cJSON_Delete(j);
}

static bool take_frames(void) {
    while (s_in_len >= 5) {
        size_t len = ((size_t)s_in[1] << 24) | (s_in[2] << 16) | (s_in[3] << 8) | s_in[4];
        if (len > sizeof s_in - 5) return false;   // more than we take: protocol error
        if (s_in_len < 5 + len) break;
        on_frame((char)s_in[0], s_in + 5, len);
        memmove(s_in, s_in + 5 + len, s_in_len - 5 - len);
        s_in_len -= 5 + len;
    }
    return true;
}

static void run_link(int sock) {
    char hello[64];
    snprintf(hello, sizeof hello, "{\"fw\":\"%s\"}", VOLT_FW_VERSION);
    if (!send_frame(sock, 'H', hello, strlen(hello))) return;
    xStreamBufferReset(s_out);
    s_in_len = 0;
    s_up = true;
    int64_t last_rx = esp_timer_get_time(), last_tx = last_rx, next_status = last_rx;
    static unsigned char chunk[4096];
    while (true) {
        // Out: whatever the audio task queued, already framed.
        size_t n = xStreamBufferReceive(s_out, chunk, sizeof chunk, pdMS_TO_TICKS(20));
        if (n) {
            if (!send_all(sock, chunk, n)) break;
            last_tx = esp_timer_get_time();
        }
        int64_t now = esp_timer_get_time();
        if (now - last_tx > KEEPALIVE_US) {
            if (!send_frame(sock, 'K', NULL, 0)) break;
            last_tx = now;
        }
        // In: non-blocking peek at what the PC sent.
        int got = recv(sock, s_in + s_in_len, sizeof s_in - s_in_len, MSG_DONTWAIT);
        if (got == 0) {
            ESP_LOGW(TAG, "the PC closed the link");
            break;
        }
        if (got < 0 && errno != EAGAIN && errno != EWOULDBLOCK) {
            ESP_LOGW(TAG, "link error %d", errno);
            break;
        }
        if (now > next_status) {
            ESP_LOGI(TAG, "link up: %lld s since the PC was last heard", (now - last_rx) / 1000000);
            next_status = now + 10000000;
        }
        if (got > 0) {
            s_in_len += got;
            last_rx = now;
            if (!take_frames()) break;
        }
        if (now - last_rx > DEAD_US) {
            ESP_LOGW(TAG, "nothing from the PC for a while, reconnecting");
            break;
        }
    }
    s_up = false;
}

static void link_task(void *arg) {
    int backoff = 1;
    while (true) {
        wifi_wait_connected();
        char ip[16] = PC_HOST;
        int http_port = PC_PORT;
        if (!ip[0] && !discover(ip, &http_port)) {
            ESP_LOGW(TAG, "no desk listener answered discovery; is it running?");
        } else {
            int port = voice_port(ip, http_port);
            int sock = port > 0 ? connect_and_auth(ip, port) : -1;
            if (sock >= 0) {
                ESP_LOGI(TAG, "connected to the desk listener at %s:%d", ip, port);
                backoff = 1;
                run_link(sock);
                close(sock);
                ESP_LOGW(TAG, "voice link closed");
            }
        }
        vTaskDelay(pdMS_TO_TICKS(backoff * 1000));
        if (backoff < 30) backoff *= 2;
    }
}

// ---- for the audio task ------------------------------------------------------------

bool link_up(void) { return s_up; }

bool link_send(char type, const void *data, size_t len) {
    if (!s_up) return false;
    unsigned char h[5] = {(unsigned char)type, len >> 24, len >> 16, len >> 8, len};
    bool ok = false;
    xSemaphoreTake(s_out_lock, portMAX_DELAY);
    if (xStreamBufferSpacesAvailable(s_out) >= 5 + len) {
        xStreamBufferSend(s_out, h, 5, 0);
        if (len) xStreamBufferSend(s_out, data, len, 0);
        ok = true;
    }
    xSemaphoreGive(s_out_lock);
    return ok;
}

bool link_send_json(char type, const char *json) { return link_send(type, json, strlen(json)); }

void link_start(void) {
    s_out = xStreamBufferCreateWithCaps(OUT_BUF, 1, MALLOC_CAP_SPIRAM);
    s_out_lock = xSemaphoreCreateMutex();
    xTaskCreatePinnedToCore(link_task, "link", 6144, NULL, 5, NULL, 0);
}
