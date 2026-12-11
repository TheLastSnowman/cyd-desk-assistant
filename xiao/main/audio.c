// The microphone, "Hey Volt", and end-of-speech detection.
//
//   PDM mic --I2S--> feed task --> ESP-SR audio front end (VADNet) --> detect task
//
// The detect task runs MultiNet7 (English) on the front end's output, listening for the
// typed phrase "hey volt". MultiNet needs no trained model for a phrase: it spells it
// out itself. When it hears it, the task streams audio to the PC, starting PREROLL_MS
// before the phrase was recognised (so a prompt said in one breath isn't clipped),
// until VADNet reports silence after you've spoken, or a time limit.
#include <string.h>
#include <stdlib.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_heap_caps.h"
#include "driver/i2s_pdm.h"
#include "esp_afe_sr_models.h"
#include "esp_mn_models.h"
#include "esp_mn_speech_commands.h"
#include "esp_vadn_models.h"
#include "model_path.h"
#include "volt.h"

static const char *TAG = "audio";

// The Sense board's PDM microphone
#define MIC_CLK_GPIO  42
#define MIC_DATA_GPIO 41
#define RATE          16000

#define WAKE_PHRASE   "hey volt"
#define WAKE_THRESHOLD 0.20f   // lower = triggers more easily (and falsely); MultiNet's 0..1
#define MIC_GAIN      4        // the PDM mic is quiet; digital gain before everything else

#define PREROLL_MS    1500     // audio sent from before the phrase was recognised
#define MIN_SPEECH_MS 400      // speech needed after the phrase before silence can end it
#define WAKE_ONLY_MS  1200     // less than this before a pause: that was just "Hey Volt"
                               // (VADNet holds "speech" ~0.8 s past the phrase), so keep
                               // listening for the question instead of ending
#define LIMIT_MS      15000    // longest prompt
#define NOTHING_MS    5000     // woke, but nobody spoke this long: give up
// Listen mode (the PC's 'L' frame, for dictation): no wake phrase, longer, and a longer
// pause before it counts as finished, since people pause mid-message to think.
#define LISTEN_LIMIT_MAX_MS 120000
#define LISTEN_NOTHING_MS   8000   // nobody started talking this long: give up

// Set by the link task (audio_listen), taken by the detect task. 32-bit stores are
// atomic on the ESP32-S3; quiet is written before limit, and limit > 0 is the request.
static volatile int s_listen_quiet = 0, s_listen_limit = 0;
static volatile bool s_streaming = false;   // a prompt is being sent to the PC

static i2s_chan_handle_t s_rx;
static const esp_afe_sr_iface_t *s_afe;
static esp_afe_sr_data_t *s_afe_data;
static esp_mn_iface_t *s_mn;
static model_iface_data_t *s_mn_data;

static void mic_start(void) {
    i2s_chan_config_t chan = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_0, I2S_ROLE_MASTER);
    ESP_ERROR_CHECK(i2s_new_channel(&chan, NULL, &s_rx));
    i2s_pdm_rx_config_t cfg = {
        .clk_cfg = I2S_PDM_RX_CLK_DEFAULT_CONFIG(RATE),
        .slot_cfg = I2S_PDM_RX_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_MONO),
        .gpio_cfg = {.clk = MIC_CLK_GPIO, .din = MIC_DATA_GPIO},
    };
    ESP_ERROR_CHECK(i2s_channel_init_pdm_rx_mode(s_rx, &cfg));
    ESP_ERROR_CHECK(i2s_channel_enable(s_rx));
}

static void speech_start(void) {
    srmodel_list_t *models = esp_srmodel_init("model");
    if (!models || models->num <= 0) {
        ESP_LOGE(TAG, "no speech models in the 'model' partition: flash with idf.py flash");
        abort();
    }
    afe_config_t *cfg = afe_config_init("M", models, AFE_TYPE_SR, AFE_MODE_LOW_COST);
    cfg->wakenet_init = false;   // the wake phrase is MultiNet's job, below
    cfg->aec_init = false;       // no speaker (yet)
    cfg->se_init = false;
    cfg->agc_init = false;
    cfg->vad_init = true;
    cfg->vad_model_name = esp_srmodel_filter(models, ESP_VADN_PREFIX, NULL);
    cfg->vad_min_speech_ms = 128;
    cfg->vad_min_noise_ms = 800;  // this much quiet counts as "you've stopped talking"
    cfg->afe_perferred_core = 1;
    cfg->memory_alloc_mode = AFE_MEMORY_ALLOC_MORE_PSRAM;
    s_afe = esp_afe_handle_from_config(cfg);
    s_afe_data = s_afe->create_from_config(cfg);
    afe_config_free(cfg);
    s_afe->print_pipeline(s_afe_data);

    char *mn_name = esp_srmodel_filter(models, ESP_MN_PREFIX, ESP_MN_ENGLISH);
    if (!mn_name) {
        ESP_LOGE(TAG, "no English MultiNet model; check sdkconfig.defaults");
        abort();
    }
    s_mn = esp_mn_handle_from_name(mn_name);
    s_mn_data = s_mn->create(mn_name, 6000);
    s_mn->set_det_threshold(s_mn_data, WAKE_THRESHOLD);
    esp_mn_commands_alloc(s_mn, s_mn_data);
    esp_mn_commands_clear();
    esp_mn_commands_add(1, WAKE_PHRASE);
    esp_mn_error_t *err = esp_mn_commands_update();
    if (err && err->num > 0) ESP_LOGE(TAG, "MultiNet rejected \"%s\"", WAKE_PHRASE);
    s_mn->print_active_speech_commands(s_mn_data);
    ESP_LOGI(TAG, "%s ready; listening for \"%s\"", mn_name, WAKE_PHRASE);
}

static void feed_task(void *arg) {
    int n = s_afe->get_feed_chunksize(s_afe_data) * s_afe->get_feed_channel_num(s_afe_data);
    int16_t *buf = heap_caps_malloc(n * sizeof(int16_t), MALLOC_CAP_INTERNAL);
    int64_t next_report = esp_timer_get_time() + 10000000;
    int peak = 0;
    while (true) {
        size_t got = 0;
        i2s_channel_read(s_rx, buf, n * sizeof(int16_t), &got, portMAX_DELAY);
        for (int i = 0; i < n; i++) {
            int v = buf[i] * MIC_GAIN;
            if (v > 32767) v = 32767;
            if (v < -32768) v = -32768;
            buf[i] = v;
            if (abs(v) > peak) peak = abs(v);
        }
        s_afe->feed(s_afe_data, buf);
        if (esp_timer_get_time() > next_report) {   // to tune MIC_GAIN: speech should peak ~8000-25000
            ESP_LOGI(TAG, "mic peak over the last 10 s: %d", peak);
            peak = 0;
            next_report = esp_timer_get_time() + 10000000;
        }
    }
}

// Audio from before the phrase was recognised: a ring of the front end's output.
static int16_t *s_ring;
static int s_ring_len, s_ring_pos;

static void ring_add(const int16_t *d, int n) {
    for (int i = 0; i < n; i++) {
        s_ring[s_ring_pos] = d[i];
        s_ring_pos = (s_ring_pos + 1) % s_ring_len;
    }
}

static void ring_send(void) {   // oldest first, in 1 KB frames
    int16_t chunk[512];
    int pos = s_ring_pos, left = s_ring_len;
    while (left > 0) {
        int n = left < 512 ? left : 512;
        for (int i = 0; i < n; i++) chunk[i] = s_ring[(pos + i) % s_ring_len];
        link_send('A', chunk, n * sizeof(int16_t));
        pos = (pos + n) % s_ring_len;
        left -= n;
    }
}

void audio_listen(int limit_ms, int quiet_ms) {
    if (s_streaming) {
        ESP_LOGI(TAG, "listen request ignored: already streaming");
        return;
    }
    if (limit_ms <= 0 || limit_ms > LISTEN_LIMIT_MAX_MS) limit_ms = LISTEN_LIMIT_MAX_MS;
    if (quiet_ms < 500) quiet_ms = 500;
    if (quiet_ms > 10000) quiet_ms = 10000;
    s_listen_quiet = quiet_ms;
    s_listen_limit = limit_ms;
}

static void detect_task(void *arg) {
    int mn_chunk = s_mn->get_samp_chunksize(s_mn_data);
    int16_t *mn_buf = heap_caps_malloc(mn_chunk * sizeof(int16_t), MALLOC_CAP_INTERNAL);
    int mn_fill = 0;
    s_ring_len = RATE * PREROLL_MS / 1000;
    s_ring = heap_caps_calloc(s_ring_len, sizeof(int16_t), MALLOC_CAP_SPIRAM);

    bool listening = false, waited = false, listen_mode = false;
    int64_t started = 0, wait_from = 0, last_speech = 0;
    int speech_ms = 0, limit_ms = LIMIT_MS, quiet_ms = 0;
    while (true) {
        afe_fetch_result_t *r = s_afe->fetch(s_afe_data);
        if (!r || r->ret_value == ESP_FAIL) continue;
        int n = r->data_size / sizeof(int16_t);
        int chunk_ms = n * 1000 / RATE;

        if (!listening && s_listen_limit > 0) {
            // Listen mode: start streaming now, without the wake phrase.
            quiet_ms = s_listen_quiet;
            limit_ms = s_listen_limit;
            s_listen_limit = 0;
            s_mn->clean(s_mn_data);
            mn_fill = 0;
            if (!link_send_json('S', "{\"wake\":\"\",\"rate\":16000,\"listen\":true}")) {
                ESP_LOGW(TAG, "not connected to the PC; listen request dropped");
                continue;
            }
            ESP_LOGI(TAG, "listen mode: up to %d ms, ends after %d ms quiet", limit_ms, quiet_ms);
            listening = s_streaming = listen_mode = true;
            started = last_speech = esp_timer_get_time();
            speech_ms = 0;
            waited = true;          // no "Hey Volt" pause to wait through
            wait_from = started;
        }

        if (!listening) {
            ring_add(r->data, n);
            for (int i = 0; i < n; i++) {     // MultiNet takes its own chunk size
                mn_buf[mn_fill++] = r->data[i];
                if (mn_fill < mn_chunk) continue;
                mn_fill = 0;
                esp_mn_state_t st = s_mn->detect(s_mn_data, mn_buf);
                if (st == ESP_MN_STATE_DETECTED) {
                    esp_mn_results_t *res = s_mn->get_results(s_mn_data);
                    ESP_LOGI(TAG, "heard \"%s\" (%.2f)", WAKE_PHRASE, res->num ? res->prob[0] : 0);
                    listening = true;
                } else if (st == ESP_MN_STATE_TIMEOUT) {
                    s_mn->clean(s_mn_data);
                }
                if (listening) break;
            }
            if (listening) {
                s_mn->clean(s_mn_data);
                mn_fill = 0;
                started = esp_timer_get_time();
                speech_ms = 0;
                waited = false;
                listen_mode = false;
                limit_ms = LIMIT_MS;
                s_listen_limit = 0;   // a stale listen request doesn't outlive a new prompt
                if (!link_send_json('S', "{\"wake\":\"" WAKE_PHRASE "\",\"rate\":16000}")) {
                    ESP_LOGW(TAG, "not connected to the PC; prompt dropped");
                    listening = false;
                    continue;
                }
                s_streaming = true;
                ring_send();
            }
            continue;
        }

        // Listening: stream until you've stopped talking.
        link_send('A', r->data, r->data_size);
        bool speech = r->vad_state == VAD_SPEECH;
        if (speech) speech_ms += chunk_ms;
        int64_t t = esp_timer_get_time();
        if (speech) last_speech = t;
        int elapsed = (t - started) / 1000;        // since "Hey Volt"
        int quiet = (t - wait_from) / 1000;        // since the pause after it, once waited
        if (!waited && !speech && speech_ms < WAKE_ONLY_MS) {
            // A pause straight after "Hey Volt": wait for the question. The audio keeps
            // streaming, so the PC still gets "Hey Volt ... <question>" in one piece.
            waited = true;
            speech_ms = 0;
            wait_from = t;
            ESP_LOGI(TAG, "pause after the phrase; waiting for the question");
            continue;
        }
        const char *end = NULL;
        if (listen_mode) {
            // VADNet already calls 800 ms of quiet "noise"; dictation waits quiet_ms.
            int since_speech = (t - last_speech) / 1000;
            if (speech_ms >= MIN_SPEECH_MS && !speech && since_speech >= quiet_ms) end = "silence";
            else if (elapsed >= limit_ms) end = "limit";
            else if (speech_ms < MIN_SPEECH_MS && elapsed >= LISTEN_NOTHING_MS) end = "nothing";
        } else if (speech_ms >= MIN_SPEECH_MS && !speech) end = "silence";
        else if (elapsed >= LIMIT_MS) end = "limit";
        else if (speech_ms < MIN_SPEECH_MS && (waited ? quiet : elapsed) >= NOTHING_MS) end = "nothing";
        if (end) {
            char msg[40];
            snprintf(msg, sizeof msg, "{\"reason\":\"%s\"}", end);
            link_send_json('E', msg);
            ESP_LOGI(TAG, "prompt ended (%s) after %d ms, %d ms of speech", end, elapsed, speech_ms);
            listening = s_streaming = listen_mode = false;
            memset(s_ring, 0, s_ring_len * sizeof(int16_t));
        }
    }
}

void audio_start(void) {
    mic_start();
    speech_start();
    xTaskCreatePinnedToCore(feed_task, "mic_feed", 4096, NULL, 6, NULL, 0);
    xTaskCreatePinnedToCore(detect_task, "detect", 8192, NULL, 5, NULL, 1);
}
