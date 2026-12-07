// The Sense board's camera: one photo when the PC asks for one, never otherwise.
//
// The PC sends a 'P' frame ({"id": n}); this replies with an 'I' frame: the 4-byte
// big-endian id, then a JPEG (or nothing, if there is no camera or the shot failed).
// The camera sits idle between requests, and each request throws away the frame it
// had waiting, so the photo is taken after the question, not whenever the last one was.
#include <string.h>
#include <stdlib.h>
#include "esp_heap_caps.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_camera.h"
#include "volt.h"

static const char *TAG = "camera";

// XIAO ESP32-S3 Sense camera connector (Seeed's CAMERA_MODEL_XIAO_ESP32S3)
#define CAM_XCLK  10
#define CAM_SIOD  40
#define CAM_SIOC  39
#define CAM_Y9    48
#define CAM_Y8    11
#define CAM_Y7    12
#define CAM_Y6    14
#define CAM_Y5    16
#define CAM_Y4    18
#define CAM_Y3    17
#define CAM_Y2    15
#define CAM_VSYNC 38
#define CAM_HREF  47
#define CAM_PCLK  13

#define FRAME_SIZE   FRAMESIZE_VGA   // 640x480: plenty for the model, ~30-60 KB as JPEG
#define JPEG_QUALITY 12              // 0-63, lower is better and bigger
#define HMIRROR      1               // the Sense's OV5640 comes out mirrored; this turns it back
#define PRESENCE_EVERY_MS 2000    // how often to look for a face between photos
#define SEND_TRIES   50              // x 20 ms: wait for room in the link's buffer

static bool s_ok;
static TaskHandle_t s_task;
static volatile uint32_t s_want_id;
static volatile bool s_want_face;   // send what the face detector saw, not the photo

static void send_photo(uint32_t id, const void *jpeg, size_t len) {
    static unsigned char *buf;
    static size_t cap;
    if (len + 4 > cap) {
        free(buf);
        cap = len + 4;
        buf = heap_caps_malloc(cap, MALLOC_CAP_SPIRAM);
        if (!buf) { cap = 0; len = 0; jpeg = NULL; }
    }
    unsigned char hdr[4] = {id >> 24, id >> 16, id >> 8, id};
    if (buf) {
        memcpy(buf, hdr, 4);
        if (len) memcpy(buf + 4, jpeg, len);
    }
    for (int i = 0; i < SEND_TRIES; i++) {   // the buffer may still hold the prompt's audio
        if (link_send('I', buf ? buf : hdr, 4 + len)) return;
        if (!link_up()) break;
        vTaskDelay(pdMS_TO_TICKS(20));
    }
    ESP_LOGW(TAG, "couldn't send photo %lu (%u bytes)", (unsigned long)id, (unsigned)len);
}

// Between photos: is anyone there? (face.cpp) Only the count goes to the PC, as an 'F'
// frame {"faces": n, "score": best, "ms": time taken}; the PC decides what it means.
static void presence_check(void) {
    if (!s_ok || !link_up()) return;
    int64_t t = esp_timer_get_time();
    camera_fb_t *fb = esp_camera_fb_get();   // stale since the last check: drop it
    if (fb) esp_camera_fb_return(fb);
    fb = esp_camera_fb_get();
    if (!fb) return;
    float best, pbest;
    int people;
    int n = face_count(fb->buf, fb->len, &best, &people, &pbest);
    esp_camera_fb_return(fb);
    if (n < 0) return;
    char msg[96];
    snprintf(msg, sizeof msg, "{\"faces\":%d,\"score\":%.2f,\"people\":%d,\"pscore\":%.2f,\"ms\":%d}",
             n, best, people, pbest, (int)((esp_timer_get_time() - t) / 1000));
    link_send_json('F', msg);
}

static void camera_task(void *arg) {
    while (true) {
        if (!ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(PRESENCE_EVERY_MS))) {
            presence_check();
            continue;
        }
        uint32_t id = s_want_id;
        if (!s_ok) {
            send_photo(id, NULL, 0);
            continue;
        }
        int64_t t = esp_timer_get_time();
        camera_fb_t *fb = esp_camera_fb_get();   // whatever was waiting: stale, drop it
        if (fb) esp_camera_fb_return(fb);
        fb = esp_camera_fb_get();
        if (!fb) {
            ESP_LOGW(TAG, "capture failed");
            send_photo(id, NULL, 0);
            continue;
        }
        if (s_want_face) {                       // debugging presence: the detector's view
            float best, pbest;
            int people;
            int n = face_count(fb->buf, fb->len, &best, &people, &pbest);
            esp_camera_fb_return(fb);
            uint8_t *jpeg = NULL;
            size_t len = face_view_jpeg(&jpeg);
            ESP_LOGI(TAG, "face view %lu: %d faces (%.2f), %d people (%.2f), %u bytes",
                     (unsigned long)id, n, best, people, pbest, (unsigned)len);
            send_photo(id, jpeg, len);
            heap_caps_free(jpeg);
            continue;
        }
        ESP_LOGI(TAG, "photo %lu: %ux%u, %u bytes in %lld ms", (unsigned long)id, fb->width,
                 fb->height, (unsigned)fb->len, (esp_timer_get_time() - t) / 1000);
        send_photo(id, fb->buf, fb->len);
        esp_camera_fb_return(fb);
    }
}

void camera_request(uint32_t id, bool face_view) {
    s_want_id = id;
    s_want_face = face_view;
    if (s_task) xTaskNotifyGive(s_task);
}

void camera_start(void) {
    camera_config_t cfg = {
        .pin_pwdn = -1, .pin_reset = -1, .pin_xclk = CAM_XCLK,
        .pin_sccb_sda = CAM_SIOD, .pin_sccb_scl = CAM_SIOC,
        .pin_d7 = CAM_Y9, .pin_d6 = CAM_Y8, .pin_d5 = CAM_Y7, .pin_d4 = CAM_Y6,
        .pin_d3 = CAM_Y5, .pin_d2 = CAM_Y4, .pin_d1 = CAM_Y3, .pin_d0 = CAM_Y2,
        .pin_vsync = CAM_VSYNC, .pin_href = CAM_HREF, .pin_pclk = CAM_PCLK,
        .xclk_freq_hz = 20000000,
        .ledc_timer = LEDC_TIMER_0, .ledc_channel = LEDC_CHANNEL_0,
        .pixel_format = PIXFORMAT_JPEG, .frame_size = FRAME_SIZE, .jpeg_quality = JPEG_QUALITY,
        .fb_count = 1, .fb_location = CAMERA_FB_IN_PSRAM, .grab_mode = CAMERA_GRAB_WHEN_EMPTY,
    };
    esp_err_t err = esp_camera_init(&cfg);
    s_ok = err == ESP_OK;
    if (s_ok) {
        sensor_t *s = esp_camera_sensor_get();
        if (s && s->set_hmirror) s->set_hmirror(s, HMIRROR);
        // Simple white balance: the default "advanced" one is tuned for OmniVision's own lens
        // and tints this module's photos magenta (R-G +27, B-G +14 under room light; ~0 with this).
        if (s && s->set_reg) s->set_reg(s, 0x5183, 0xff, 0x94);
        ESP_LOGI(TAG, "camera ready (sensor PID 0x%x)", s ? s->id.PID : 0);
    } else {
        ESP_LOGW(TAG, "no camera (%s); photo requests will come back empty", esp_err_to_name(err));
    }
    xTaskCreatePinnedToCore(camera_task, "camera", 4096, NULL, 4, &s_task, 0);
}
